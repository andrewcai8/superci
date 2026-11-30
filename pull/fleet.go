package main

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	"github.com/aws/smithy-go"
)

// A Region is where machines start: its client, the image jobs boot and the default subnet of each zone.
type Region struct {
	Name    string
	Weight  int
	ec2     *ec2.Client
	fleets  fleetAPI
	power   powerAPI // StartInstances and StopInstances, for a hibernated pool (hib.go)
	image   string
	root    string
	refused string            // why the pinned image cannot be used here, when it cannot: the region launches nothing
	subnets map[string]string // zone -> default subnet
}

// fleetAPI is the call a launch makes, so a test can stand in for EC2's capacity.
type fleetAPI interface {
	CreateFleet(ctx context.Context, in *ec2.CreateFleetInput, opts ...func(*ec2.Options)) (*ec2.CreateFleetOutput, error)
}

// Fleet is the machines of every scale set. Every instance carries the tags purpose=superci-pull,
// superci-pull-deployment=<deployment> and superci-pull-set=<set>, which are all the reconciler needs to find them
// again; a listener sees and ends only the machines of its own deployment. A machine issued its runner also carries
// superci-pull-issued, and a machine of a dispatch set superci-pull-mode=dispatch, so a size moving between the two
// never gives one set's machines to the other.
type Fleet struct {
	regions    []*Region
	deployment string
	powerWait  time.Duration // the first wait after a throttled start or hibernation (powerCall, startQueue); 0 is 250 ms
	startEvery time.Duration // the pace of a region's StartInstances calls (startQueue); 0 is startEvery
	startMu    sync.Mutex
	starts     map[string]*startQueue // each region's resumes (Fleet.Start), made at its first
	// mu guards what the config reload changes while launches read it: the regions' Weight, odWeights, and each set's carry.
	mu        sync.Mutex
	odWeights bool // on_demand_weights: on-demand asks split across the regions by weight (SetFleet.onDemand)
}

const (
	tagDeployment = "superci-pull-deployment"
	tagIssued     = "superci-pull-issued"
	tagNoticed    = "superci-pull-noticed" // <owner>/<repo>/<run id> of the job a spot notice found running
	tagMode       = "superci-pull-mode"    // "dispatch" on a machine of a dispatch set
	tagRole       = "superci-pull-role"    // "identity" on an identity host
	tagHib        = "superci-pull-hib"     // the root's GiB on a machine launched for a hibernated pool (hib.go)
)

// On a dispatch machine whose job a spot reclaim took, beside tagNoticed (TagLost): the identity's runner and the job's
// name (clipTag), which find the job in its run, since an identity takes many jobs.
const (
	tagNoticedRunner = "superci-pull-noticed-runner"
	tagNoticedJob    = "superci-pull-noticed-job"
)

// imageAPI is the call findImage makes, so a test can stand in for EC2's images.
type imageAPI interface {
	DescribeImages(ctx context.Context, in *ec2.DescribeImagesInput, opts ...func(*ec2.Options)) (*ec2.DescribeImagesOutput, error)
}

// An imageRefusal is the reason a region's pinned image cannot be booted: the image is gone, not available or not ours.
// The listener then launches nothing in that region and pages (the ImageRefused metric); it never boots another build.
type imageRefusal struct{ ID, Why string }

func (e *imageRefusal) Error() string { return fmt.Sprintf("pinned image %q refused: %s", e.ID, e.Why) }

// NewFleet makes the regions. images is the AMI id each region boots (Config.Image), account the one that must own it.
// A region whose pinned image is refused (findImage) stays in the fleet, so its machines are still listed and ended, but
// launches nothing.
func NewFleet(ctx context.Context, deployment, account string, weights map[string]int, images map[string]string) (*Fleet, error) {
	names := make([]string, 0, len(weights))
	for name := range weights {
		names = append(names, name)
	}
	sort.Strings(names)
	f := &Fleet{deployment: deployment}
	for _, name := range names {
		cfg, err := config.LoadDefaultConfig(ctx, config.WithRegion(name))
		if err != nil {
			return nil, err
		}
		client := ec2.NewFromConfig(cfg)
		r := &Region{Name: name, Weight: weights[name], ec2: client, fleets: client, power: client, subnets: map[string]string{}}
		r.image, r.root, err = findImage(ctx, client, account, images[name])
		var refusal *imageRefusal
		switch {
		case errors.As(err, &refusal):
			r.refused = refusal.Error()
			slog.Error("image refused: this region launches nothing until a release pins an image it can boot", "region", name, "image", images[name], "why", refusal.Why)
		case err != nil:
			return nil, fmt.Errorf("%s: %w", name, err)
		}
		subnets, err := r.ec2.DescribeSubnets(ctx, &ec2.DescribeSubnetsInput{Filters: []ec2types.Filter{{Name: aws.String("default-for-az"), Values: []string{"true"}}}})
		if err != nil {
			return nil, err
		}
		for _, s := range subnets.Subnets {
			r.subnets[aws.ToString(s.AvailabilityZone)] = aws.ToString(s.SubnetId)
		}
		f.regions = append(f.regions, r)
	}
	return f, nil
}

// Refused is how many regions launch nothing because their pinned image was refused: the ImageRefused metric, which
// deploy/alarms.sh pages on.
func (f *Fleet) Refused() int {
	if f == nil {
		return 0
	}
	n := 0
	for _, r := range f.regions {
		if r.refused != "" {
			n++
		}
	}
	return n
}

// findImage is the image jobs boot: exactly the pinned id, and nothing else. A pin that EC2 does not know, that is not
// available, or that another account owns is an imageRefusal: no fallback to another build, so the machines never move to an
// image no release's parity check (deploy/parity.sh) passed. The pin is a copy in our account of a RunsOn build, so RunsOn
// deleting its own cannot take it away. Any other error from EC2 is returned as it is, and the listener does not start.
func findImage(ctx context.Context, api imageAPI, account, pin string) (id, root string, err error) {
	if pin == "" {
		return "", "", &imageRefusal{ID: pin, Why: "no image is pinned for this region"}
	}
	out, err := api.DescribeImages(ctx, &ec2.DescribeImagesInput{ImageIds: []string{pin}})
	if err != nil {
		var api smithy.APIError
		if errors.As(err, &api) {
			switch api.ErrorCode() {
			case "InvalidAMIID.NotFound", "InvalidAMIID.Malformed", "InvalidAMIID.Unavailable":
				return "", "", &imageRefusal{ID: pin, Why: api.ErrorCode() + ": " + api.ErrorMessage()}
			}
		}
		return "", "", err
	}
	if len(out.Images) != 1 || aws.ToString(out.Images[0].ImageId) != pin {
		return "", "", &imageRefusal{ID: pin, Why: "EC2 lists no such image"}
	}
	img := out.Images[0]
	if owner := aws.ToString(img.OwnerId); owner != account {
		return "", "", &imageRefusal{ID: pin, Why: fmt.Sprintf("owned by %s, not by %s: only our own copy is pinned", owner, account)}
	}
	if img.State != ec2types.ImageStateAvailable {
		return "", "", &imageRefusal{ID: pin, Why: fmt.Sprintf("its state is %q, not available", img.State)}
	}
	return pin, aws.ToString(img.RootDeviceName), nil
}

// SetFleet launches one scale set's machines: its launch template and its (type, subnet) pools in each region.
type SetFleet struct {
	fleet   *Fleet
	spec    SetSpec
	tags    []ec2types.Tag
	regions map[string]*setRegion
	carry   map[string]int // by region: what the on-demand split owes it (splitCarry); guarded by fleet.mu
}

type setRegion struct {
	template, version string
	hash              string            // what the data of version boots (bootHash)
	versions          map[string]string // the template's newest versions by number, and what each boots (bootdata.go)
	pools             []ec2types.FleetLaunchTemplateOverridesRequest
	hib               map[string]hibTemplate // by type: the template a hibernated pool's machines of it launch from (hib.go)
}

func (f *Fleet) AddSet(ctx context.Context, spec SetSpec, userData string, groups map[string]string) (*SetFleet, error) {
	sf := &SetFleet{fleet: f, spec: spec, regions: map[string]*setRegion{},
		tags: []ec2types.Tag{{Key: aws.String("purpose"), Value: aws.String("superci-pull")}, {Key: aws.String(tagDeployment), Value: aws.String(f.deployment)},
			{Key: aws.String("superci-pull-set"), Value: aws.String(spec.Name)}}}
	if spec.Dispatch {
		sf.tags = append(sf.tags, ec2types.Tag{Key: aws.String(tagMode), Value: aws.String("dispatch")})
	}
	for _, r := range f.regions {
		if r.refused != "" {
			slog.Error("set region skipped: its image was refused", "set", spec.Name, "region", r.Name, "why", r.refused)
			continue
		}
		sr := &setRegion{}
		if err := sr.ensureTemplate(ctx, r.ec2, r, templateName(f.deployment, spec.Name), userData, groups[r.Name], spec.DiskGB, spec, sf.tags); err != nil {
			return nil, fmt.Errorf("%s %s template: %w", spec.Name, r.Name, err)
		}
		if err := sr.findPools(ctx, r, spec.Types); err != nil {
			return nil, fmt.Errorf("%s %s pools: %w", spec.Name, r.Name, err)
		}
		types := map[string]bool{}
		for _, p := range sr.pools {
			types[string(p.InstanceType)] = true
		}
		if spec.Hibernated > 0 {
			if err := sr.ensureHibTemplates(ctx, r.ec2, r.ec2, r.ec2, r, f.deployment, userData, groups[r.Name], spec, sf.tags); err != nil {
				return nil, fmt.Errorf("%s %s hibernated templates: %w", spec.Name, r.Name, err)
			}
		}
		slog.Info("set region ready", "set", spec.Name, "region", r.Name, "image", r.image, "template", sr.template,
			"version", sr.version, "pools", len(sr.pools), "types", len(types), "hibernated_types", len(sr.hib))
		sf.regions[r.Name] = sr
	}
	return sf, nil
}

// rootDevice is a machine's root volume: gp3 at the size's IOPS and throughput.
func rootDevice(name string, diskGB int, spec SetSpec) []ec2types.LaunchTemplateBlockDeviceMappingRequest {
	iops, mbps := spec.RootVolume()
	return []ec2types.LaunchTemplateBlockDeviceMappingRequest{{DeviceName: aws.String(name), Ebs: &ec2types.LaunchTemplateEbsBlockDeviceRequest{
		VolumeSize: aws.Int32(int32(diskGB)), VolumeType: ec2types.VolumeTypeGp3, Iops: aws.Int32(int32(iops)), Throughput: aws.Int32(int32(mbps)), DeleteOnTermination: aws.Bool(true)}}}
}

// templateData is what a set's launch template holds in a region.
func templateData(r *Region, userData, group string, diskGB int, spec SetSpec, tags []ec2types.Tag) *ec2types.RequestLaunchTemplateData {
	return &ec2types.RequestLaunchTemplateData{
		ImageId:                           aws.String(r.image),
		UserData:                          aws.String(encodeUserData(userData)),
		SecurityGroupIds:                  []string{group},
		IamInstanceProfile:                &ec2types.LaunchTemplateIamInstanceProfileSpecificationRequest{Name: aws.String("superci-pull-cache-machine")},
		InstanceInitiatedShutdownBehavior: ec2types.ShutdownBehaviorTerminate,
		MetadataOptions: &ec2types.LaunchTemplateInstanceMetadataOptionsRequest{HttpTokens: ec2types.LaunchTemplateHttpTokensStateRequired,
			HttpPutResponseHopLimit: aws.Int32(1), HttpEndpoint: ec2types.LaunchTemplateInstanceMetadataEndpointStateEnabled},
		BlockDeviceMappings: rootDevice(r.root, diskGB, spec),
		TagSpecifications:   []ec2types.LaunchTemplateTagSpecificationRequest{{ResourceType: ec2types.ResourceTypeInstance, Tags: tags}, {ResourceType: ec2types.ResourceTypeVolume, Tags: tags}},
	}
}

// encodeUserData is the script as a launch template takes it: gzip, then base64. EC2 takes 16 KiB of user data before
// the base64 and a boot script is near that as plain text; cloud-init unzips user data that starts with gzip's magic
// bytes and then reads the script as it always has. The gzip has no name and no time and the best level, so one script
// is always the same bytes.
func encodeUserData(script string) string {
	var buf bytes.Buffer
	zw, err := gzip.NewWriterLevel(&buf, gzip.BestCompression)
	if err == nil {
		zw.ModTime = time.Time{}
		_, err = zw.Write([]byte(script))
	}
	if err == nil {
		err = zw.Close()
	}
	if err != nil { // a write to memory does not fail
		panic(err)
	}
	return base64.StdEncoding.EncodeToString(buf.Bytes())
}

// userDataScript is the script a template's user data holds: the gzip's content, or the user data itself for a version
// made before the data was zipped.
func userDataScript(encoded string) (string, bool) {
	raw, err := base64.StdEncoding.DecodeString(encoded)
	if err != nil {
		return "", false
	}
	if len(raw) < 2 || raw[0] != 0x1f || raw[1] != 0x8b {
		return string(raw), true
	}
	zr, err := gzip.NewReader(bytes.NewReader(raw))
	if err != nil {
		return "", false
	}
	out, err := io.ReadAll(zr)
	if err != nil {
		return "", false
	}
	return string(out), true
}

// templateName is a set's launch template in a deployment: "<deployment>-<set>", so production's (deployment
// superci-pull) stay superci-pull-<set> and a dev listener's own deployment makes templates of its own. They were
// named superci-pull-<set> for every deployment, and a dev listener's start (Nov 28: superci-pull-timeline and
// superci-pull-v4d) wrote versions, and now the default, of the templates production launches from.
func templateName(deployment, set string) string { return deployment + "-" + set }

// templateAPI is the launch template calls ensureTemplate makes, so a test can stand in for EC2.
type templateAPI interface {
	DescribeLaunchTemplates(ctx context.Context, in *ec2.DescribeLaunchTemplatesInput, opts ...func(*ec2.Options)) (*ec2.DescribeLaunchTemplatesOutput, error)
	DescribeLaunchTemplateVersions(ctx context.Context, in *ec2.DescribeLaunchTemplateVersionsInput, opts ...func(*ec2.Options)) (*ec2.DescribeLaunchTemplateVersionsOutput, error)
	CreateLaunchTemplate(ctx context.Context, in *ec2.CreateLaunchTemplateInput, opts ...func(*ec2.Options)) (*ec2.CreateLaunchTemplateOutput, error)
	CreateLaunchTemplateVersion(ctx context.Context, in *ec2.CreateLaunchTemplateVersionInput, opts ...func(*ec2.Options)) (*ec2.CreateLaunchTemplateVersionOutput, error)
	ModifyLaunchTemplate(ctx context.Context, in *ec2.ModifyLaunchTemplateInput, opts ...func(*ec2.Options)) (*ec2.ModifyLaunchTemplateOutput, error)
}

// ensureTemplate leaves the set's template with a version that holds the machines' data, and sets sr.template and
// sr.version to it. That version is also the template's default: the fleet launches the exact version, but a machine
// made from $Default (an operator's run-instances, the checks of deploy/templates.sh) must be the machines' too, and a
// default left on version 1 named an image RunsOn deleted (Nov 28).
func (sr *setRegion) ensureTemplate(ctx context.Context, api templateAPI, r *Region, name, userData, group string, diskGB int, spec SetSpec, tags []ec2types.Tag) error {
	return sr.ensureData(ctx, api, name, templateData(r, userData, group, diskGB, spec, tags), tags)
}

// ensureData is ensureTemplate for the data given. A version is made only when no recent version boots what the data does:
//   - A version this listener made says what it boots in its VersionDescription (bootdata.go), so a start finds the version
//     that holds its data by hash, among the newest versionWindow, not only if the latest one compares equal field by field
//     with what EC2 reports back (sameData, for the versions made before the description).
//   - A read that fails is an error. A start made a version for data it may hold already when the read of $Latest failed
//     (the error was dropped into the branch that makes one), and one made for each failed read of a throttled start.
func (sr *setRegion) ensureData(ctx context.Context, api templateAPI, name string, data *ec2types.RequestLaunchTemplateData, tags []ec2types.Tag) error {
	want := bootHash(data)
	desc := aws.String(bootDescription(want))
	got, err := api.DescribeLaunchTemplates(ctx, &ec2.DescribeLaunchTemplatesInput{LaunchTemplateNames: []string{name}})
	if err != nil && !templateMissing(err) {
		return fmt.Errorf("describe launch template %s: %w", name, err)
	}
	if err == nil && len(got.LaunchTemplates) == 1 {
		sr.template = aws.ToString(got.LaunchTemplates[0].LaunchTemplateId)
		latest, hashes, err := templateVersions(ctx, api, sr.template, data, want)
		if err != nil {
			return fmt.Errorf("read the versions of launch template %s: %w", name, err)
		}
		n := newestHolding(hashes, want)
		if n == 0 {
			why := "it has no version"
			if latest != nil {
				why = fmt.Sprintf("version %d: %s", aws.ToInt64(latest.VersionNumber), latestWhy(latest, data))
			}
			v, err := api.CreateLaunchTemplateVersion(ctx, &ec2.CreateLaunchTemplateVersionInput{LaunchTemplateId: aws.String(sr.template), LaunchTemplateData: data, VersionDescription: desc})
			if err != nil {
				return err
			}
			n = aws.ToInt64(v.LaunchTemplateVersion.VersionNumber)
			hashes[n] = want
			slog.Info("launch template version made: no recent version boots this data", "template", name, "version", n, "hash", want[:12], "latest", why)
		}
		sr.version, sr.hash, sr.versions = strconv.FormatInt(n, 10), want, versionMap(hashes)
		return sr.makeDefault(ctx, api, name, aws.ToInt64(got.LaunchTemplates[0].DefaultVersionNumber))
	}
	made, err := api.CreateLaunchTemplate(ctx, &ec2.CreateLaunchTemplateInput{LaunchTemplateName: aws.String(name), LaunchTemplateData: data, VersionDescription: desc,
		TagSpecifications: []ec2types.TagSpecification{{ResourceType: ec2types.ResourceTypeLaunchTemplate, Tags: tags}}})
	if err != nil {
		return err
	}
	sr.template = aws.ToString(made.LaunchTemplate.LaunchTemplateId)
	n := aws.ToInt64(made.LaunchTemplate.LatestVersionNumber) // a new template's first version is its default
	sr.version, sr.hash, sr.versions = strconv.FormatInt(n, 10), want, map[string]string{strconv.FormatInt(n, 10): want}
	return nil
}

// makeDefault makes sr.version the template's default version when it is not. A failure is logged, not returned: the
// fleet launches sr.version itself, so the set works, and deploy/templates.sh (verify-release.sh) names the template
// whose default is another version.
func (sr *setRegion) makeDefault(ctx context.Context, api templateAPI, name string, current int64) error {
	if fmt.Sprint(current) == sr.version {
		return nil
	}
	if _, err := api.ModifyLaunchTemplate(ctx, &ec2.ModifyLaunchTemplateInput{LaunchTemplateId: aws.String(sr.template), DefaultVersion: aws.String(sr.version)}); err != nil {
		slog.Error("template default version not moved", "template", name, "default", current, "version", sr.version, "err", err.Error())
	}
	return nil
}

// sameData says whether a template version holds what a new version would: image, user data, security group, the
// cache's instance profile, disk and metadata options. User data is compared as the script it holds, so a version made
// before the data was zipped, or by another gzip, is the same when the script is.
func sameData(have *ec2types.ResponseLaunchTemplateData, want *ec2types.RequestLaunchTemplateData) bool {
	return dataDiff(have, want) == ""
}

// hibernates says whether a template version's machines are launched able to hibernate.
func hibernates(o *ec2types.LaunchTemplateHibernationOptions) bool {
	return o != nil && aws.ToBool(o.Configured)
}

// findPools pairs each machine type with the default subnet of every zone that offers it.
func (sr *setRegion) findPools(ctx context.Context, r *Region, types []string) error {
	offers, err := r.ec2.DescribeInstanceTypeOfferings(ctx, &ec2.DescribeInstanceTypeOfferingsInput{LocationType: ec2types.LocationTypeAvailabilityZone,
		Filters: []ec2types.Filter{{Name: aws.String("instance-type"), Values: types}}, MaxResults: aws.Int32(1000)})
	if err != nil {
		return err
	}
	sr.pools = rankedPools(offers.InstanceTypeOfferings, r.subnets, types)
	if len(sr.pools) == 0 {
		return errors.New("no pools")
	}
	return nil
}

// rankedPools is each offered type in each zone with a default subnet, with the type's place in the size's list as
// its priority (0 first). A fleet takes the first types that have capacity, so a size lists its types fastest first:
// on Nov 25 a CPU-bound test step ran 62 s on c5a.xlarge, 50 s on c7i-flex.xlarge, 38 s on c7a.xlarge and c8i.xlarge,
// and Blacksmith's 31 s needed c8a or m8a, whose spot pools are the smallest.
func rankedPools(offers []ec2types.InstanceTypeOffering, subnets map[string]string, types []string) []ec2types.FleetLaunchTemplateOverridesRequest {
	rank := make(map[string]int, len(types))
	for i, t := range types {
		rank[t] = i
	}
	var pools []ec2types.FleetLaunchTemplateOverridesRequest
	for _, o := range offers {
		if subnet, ok := subnets[aws.ToString(o.Location)]; ok {
			pools = append(pools, ec2types.FleetLaunchTemplateOverridesRequest{InstanceType: o.InstanceType, SubnetId: aws.String(subnet),
				Priority: aws.Float64(float64(rank[string(o.InstanceType)]))})
		}
	}
	return pools
}

// Versions is the launch template version each region's new machines boot from.
func (sf *SetFleet) Versions() map[string]string {
	out := make(map[string]string, len(sf.regions))
	for name, sr := range sf.regions {
		out[name] = sr.version
	}
	return out
}

// poolsOf is the region's pools of the given types.
func (sr *setRegion) poolsOf(types []string) []ec2types.FleetLaunchTemplateOverridesRequest {
	var out []ec2types.FleetLaunchTemplateOverridesRequest
	for _, p := range sr.pools {
		if slices.Contains(types, string(p.InstanceType)) {
			out = append(out, p)
		}
	}
	return out
}

// chunk is the most capacity one CreateFleet asks for; a burst is a handful of these per region.
const chunk = 250

// Launch starts n machines. A Spot size asks every type's spot at once, across the regions by weight (each region's
// shortfall asked again of the others), and then each type on demand in turn, in its order, for what spot did not start,
// whatever the on-demand share. An OnDemand size asks each of its types on demand in turn, in its order and across the
// regions in theirs, whatever the on-demand share, and then every type's spot for what is left. Otherwise the size's
// leading OnDemandFirst or SpotFirst types go first: spot across every region, then, for OnDemandFirst only, on demand
// whatever the on-demand share. Then the other types' spot across every region, and only then their on-demand, at most
// odRoom of them. A region's spot shortfall is asked again of the others. It returns what started.
func (sf *SetFleet) Launch(ctx context.Context, round string, n, odRoom int) []*Machine {
	if sf.spec.Spot {
		// One spot ask over every type: capacity-optimized-prioritized takes the deepest pools of the list, in its order as
		// far as capacity allows. The on-demand fallback is the on_demand path's, one type an ask, so its order holds; the
		// steps are fast-*, which on_demand_share does not bound.
		got := sf.spot(ctx, round, "fast-", n, sf.spec.Types)
		for _, t := range sf.spec.Types {
			got = append(got, sf.onDemand(ctx, round, "fast-"+t+"-", n-len(got), n-len(got), []string{t})...)
		}
		if left := n - len(got); left > 0 {
			slog.Warn("launch short", "set", sf.spec.Name, "round", round, "asked", n, "short", left)
		}
		return got
	}
	if sf.spec.OnDemand {
		// One type an ask: an on-demand fleet over several types would weigh price, not the order. Each type's step names
		// it, so each ask has its own ClientToken: one token sent again with other overrides is IdempotentParameterMismatch
		// at EC2, and the next type's on demand would never be asked. The steps are fast-*, which on_demand_share does not
		// bound.
		var got []*Machine
		for _, t := range sf.spec.Types {
			got = append(got, sf.onDemand(ctx, round, "fast-"+t+"-", n-len(got), n-len(got), []string{t})...)
		}
		got = append(got, sf.spot(ctx, round, "fast-", n-len(got), sf.spec.Types)...)
		if left := n - len(got); left > 0 {
			slog.Warn("launch short", "set", sf.spec.Name, "round", round, "asked", n, "short", left)
		}
		return got
	}
	lead := max(sf.spec.OnDemandFirst, sf.spec.SpotFirst)
	fast, rest := sf.spec.Types[:lead], sf.spec.Types[lead:]
	var got []*Machine
	if len(fast) > 0 {
		got = append(got, sf.spot(ctx, round, "fast-", n, fast)...)
		if sf.spec.OnDemandFirst > 0 {
			got = append(got, sf.onDemand(ctx, round, "fast-", n-len(got), n, fast)...)
		}
	}
	if len(rest) > 0 {
		got = append(got, sf.spot(ctx, round, "", n-len(got), rest)...)
	}
	got = append(got, sf.onDemand(ctx, round, "", n-len(got), odRoom, rest)...)
	if left := n - len(got); left > 0 {
		slog.Warn("launch short", "set", sf.spec.Name, "round", round, "asked", n, "short", left)
	}
	return got
}

// spot asks each region for its weighted part of n machines of types, then the other regions for a region's shortfall.
func (sf *SetFleet) spot(ctx context.Context, round, step string, n int, types []string) []*Machine {
	if n <= 0 {
		return nil
	}
	return sf.across(ctx, round, step, sf.fleet.split(n), ec2types.DefaultTargetCapacityTypeSpot, "spot", types)
}

// across asks each region for its part of the machines (want, by region) of types, all regions at once, then the other
// regions for a region's shortfall: a region that is short, has no pool of the types, or was refused its image is made up
// for by the others. kind is the capacity type asked and label its step's name ("spot", "on-demand").
func (sf *SetFleet) across(ctx context.Context, round, step string, want map[string]int, kind ec2types.DefaultTargetCapacityType, label string, types []string) []*Machine {
	var got []*Machine
	short := map[string]int{}
	var mu sync.Mutex
	var wg sync.WaitGroup
	for _, r := range sf.fleet.regions {
		wg.Add(1)
		go func() {
			defer wg.Done()
			m := sf.ask(ctx, r, want[r.Name], kind, round, step+label, types)
			mu.Lock()
			got = append(got, m...)
			short[r.Name] = want[r.Name] - len(m)
			mu.Unlock()
		}()
	}
	wg.Wait()
	for _, r := range sf.fleet.regions {
		for _, other := range sf.fleet.regions {
			if other != r && short[r.Name] > 0 {
				m := sf.ask(ctx, other, short[r.Name], kind, round, step+label+"-for-"+r.Name, types)
				got = append(got, m...)
				short[r.Name] -= len(m)
			}
		}
	}
	return got
}

// onDemand asks for n on-demand machines of types, at most room of them. By default it asks the regions in turn, each for
// all that is left, so the first region takes every launch it can. With on_demand_weights it splits across the regions by
// their weights as spot does (across), each region's part and the others' make-up for its shortfall.
func (sf *SetFleet) onDemand(ctx context.Context, round, step string, n, room int, types []string) []*Machine {
	if sf.fleet.onDemandWeighted() {
		n = min(n, room)
		if n <= 0 {
			return nil
		}
		return sf.across(ctx, round, step, sf.splitCarry(n), ec2types.DefaultTargetCapacityTypeOnDemand, "on-demand", types)
	}
	var got []*Machine
	for _, r := range sf.fleet.regions {
		if n <= 0 || room <= 0 {
			break
		}
		m := sf.ask(ctx, r, min(n, room), ec2types.DefaultTargetCapacityTypeOnDemand, round, step+"on-demand", types)
		got = append(got, m...)
		n -= len(m)
		room -= len(m)
	}
	return got
}

// split divides n across regions by weight: each region n*weight/total, the last region that has a weight the remainder. A
// region of weight 0 takes none: it is asked only for another's shortfall. The floors send a launch of 1 to the last region
// whatever the weights; splitCarry is for streams of small launches.
func (f *Fleet) split(n int) map[string]int {
	f.mu.Lock()
	defer f.mu.Unlock()
	total, last := 0, 0
	for i, r := range f.regions {
		total += r.Weight
		if r.Weight > 0 {
			last = i
		}
	}
	out := map[string]int{}
	left := n
	for i, r := range f.regions {
		k := n * r.Weight / total
		if i == last {
			k = left
		}
		out[r.Name] = k
		left -= k
	}
	return out
}

// splitCarry divides n across regions by the same weights as split, but carries what the rounding leaves from one launch
// to the next, per set: each region's weight times n is added to what it is owed, and each machine goes to the region owed
// the most (ties to the earlier region; a region of weight 0 takes none), which then owes a whole share less. A stream of
// launches of 1, 2 or 3 machines then follows the weights as closely as a single big launch, which split's floors would
// not: they give a launch of 1 to the last region always. Every call is deterministic given the calls before it.
func (sf *SetFleet) splitCarry(n int) map[string]int {
	f := sf.fleet
	f.mu.Lock()
	defer f.mu.Unlock()
	if sf.carry == nil {
		sf.carry = map[string]int{}
	}
	total := 0
	for _, r := range f.regions {
		total += r.Weight
		sf.carry[r.Name] += n * r.Weight
	}
	out := map[string]int{}
	for range n {
		var best *Region
		for _, r := range f.regions {
			if r.Weight > 0 && (best == nil || sf.carry[r.Name] > sf.carry[best.Name]) {
				best = r
			}
		}
		if best == nil { // every weight is 0, which the config refuses: ask the first region, as without weights
			best = f.regions[0]
		}
		out[best.Name]++
		sf.carry[best.Name] -= total
	}
	return out
}

// SetWeights changes the regions' weights at run time (a config reload): the launches after it split by them. A region
// the map does not name keeps its weight, and a name that is no region of the fleet is ignored (a new region needs a restart).
func (f *Fleet) SetWeights(weights map[string]int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, r := range f.regions {
		if w, ok := weights[r.Name]; ok {
			r.Weight = w
		}
	}
}

// SetOnDemandWeights turns on_demand_weights on or off at run time: on, on-demand asks split across the regions by weight.
func (f *Fleet) SetOnDemandWeights(on bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.odWeights = on
}

func (f *Fleet) onDemandWeighted() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.odWeights
}

// ask makes the CreateFleet calls for n machines in one region, at most chunk each, all at once. Each call carries a
// ClientToken unique to this process, round and part, so a call retried after a lost answer starts nothing twice.
func (sf *SetFleet) ask(ctx context.Context, r *Region, n int, kind ec2types.DefaultTargetCapacityType, round, step string, types []string) []*Machine {
	if r.refused != "" { // its image was refused: nothing is launched here, and what it was to start the other regions are asked for
		return nil
	}
	pools := sf.regions[r.Name].poolsOf(types)
	if n <= 0 || len(pools) == 0 {
		return nil
	}
	var mu sync.Mutex
	var wg sync.WaitGroup
	var got []*Machine
	for part := 0; n > 0; part++ {
		k := min(n, chunk)
		n -= k
		wg.Add(1)
		go func(part, k int) {
			defer wg.Done()
			token := clientToken(sf.spec.Name, round, step, r.Name, part)
			started := time.Now()
			ms, errs, _, err := sf.createFleet(ctx, r, k, kind, token, round, pools, nil)
			slog.Info("fleet", "set", sf.spec.Name, "region", r.Name, "step", step, "round", round, "part", part, "asked", k, "got", len(ms),
				"ms", time.Since(started).Milliseconds(), "errors", errs, "err", errString(err), "token", token)
			tlLaunched(sf.spec.Name, round, step, started, ms)
			mu.Lock()
			got = append(got, ms...)
			mu.Unlock()
		}(part, k)
	}
	wg.Wait()
	return got
}

// createFleet makes one instant fleet of n machines from the set's template, or from a hibernated pool's (hib). It
// returns what started, EC2's error codes, and the subnets of the pools EC2 named in its errors.
func (sf *SetFleet) createFleet(ctx context.Context, r *Region, n int, kind ec2types.DefaultTargetCapacityType, token, round string,
	pools []ec2types.FleetLaunchTemplateOverridesRequest, hib *hibTemplate) ([]*Machine, map[string]int, []string, error) {
	sr := sf.regions[r.Name]
	template, version := sr.template, sr.version
	if hib != nil {
		template, version = hib.template, hib.version
	}
	tags := append(append([]ec2types.Tag{{Key: aws.String("superci-pull-round"), Value: aws.String(round)}}, sf.tags...), hibTags(hib)...)
	in := &ec2.CreateFleetInput{
		Type:                        ec2types.FleetTypeInstant,
		ClientToken:                 aws.String(token),
		TargetCapacitySpecification: &ec2types.TargetCapacitySpecificationRequest{TotalTargetCapacity: aws.Int32(int32(n)), DefaultTargetCapacityType: kind},
		SpotOptions:                 &ec2types.SpotOptionsRequest{AllocationStrategy: ec2types.SpotAllocationStrategyCapacityOptimizedPrioritized},
		OnDemandOptions:             &ec2types.OnDemandOptionsRequest{AllocationStrategy: ec2types.FleetOnDemandAllocationStrategyPrioritized},
		LaunchTemplateConfigs: []ec2types.FleetLaunchTemplateConfigRequest{{
			LaunchTemplateSpecification: &ec2types.FleetLaunchTemplateSpecificationRequest{LaunchTemplateId: aws.String(template), Version: aws.String(version)},
			Overrides:                   pools,
		}},
		TagSpecifications: []ec2types.TagSpecification{{ResourceType: ec2types.ResourceTypeInstance, Tags: tags}, {ResourceType: ec2types.ResourceTypeFleet, Tags: sf.tags}},
	}
	var out *ec2.CreateFleetOutput
	var err error
	for try := 0; try < 4; try++ {
		out, err = r.fleets.CreateFleet(ctx, in)
		if err == nil || !retryable(err) {
			break
		}
		time.Sleep(time.Duration(500*(try+1)) * time.Millisecond)
	}
	if err != nil {
		logQuota(sf.spec.Name, r.Name, round, nil, err)
		return nil, nil, nil, err
	}
	now := time.Now()
	lifecycle := "spot"
	if kind == ec2types.DefaultTargetCapacityTypeOnDemand {
		lifecycle = "on-demand"
	}
	var ms []*Machine
	for _, i := range out.Instances {
		az := ""
		if i.LaunchTemplateAndOverrides != nil && i.LaunchTemplateAndOverrides.Overrides != nil {
			az = aws.ToString(i.LaunchTemplateAndOverrides.Overrides.AvailabilityZone)
		}
		for _, id := range i.InstanceIds {
			ms = append(ms, &Machine{ID: id, Set: sf.spec.Name, Region: r.Name, Type: string(i.InstanceType), AZ: az, Lifecycle: lifecycle,
				Launched: now, Asked: now, Round: round, Template: version})
		}
	}
	errs := map[string]int{}
	var failed []string
	for _, e := range out.Errors {
		errs[aws.ToString(e.ErrorCode)]++
		if o := e.LaunchTemplateAndOverrides; o != nil && o.Overrides != nil && o.Overrides.SubnetId != nil {
			failed = append(failed, aws.ToString(o.Overrides.SubnetId))
		}
	}
	logQuota(sf.spec.Name, r.Name, round, errs, nil)
	return ms, errs, failed, nil
}

// tokenOf is a ClientToken for a call named key: the first 16 bytes of its SHA-256, in hex.
func tokenOf(key string) string {
	sum := sha256.Sum256([]byte(key))
	return hex.EncodeToString(sum[:16])
}

func retryable(err error) bool {
	var ae smithy.APIError
	if errors.As(err, &ae) {
		switch ae.ErrorCode() {
		case "RequestLimitExceeded", "InternalError", "ServiceUnavailable", "Unavailable":
			return true
		}
	}
	return false
}

func errString(err error) string {
	if err == nil {
		return ""
	}
	return err.Error()
}

// listedStates are the states a listing asks EC2 for: starting and running, and leaving running, which lasts seconds
// and is how a dispatch set learns of a spot reclaim its machine's notice did not bring (DispatchSet.Leaving). The
// leaving ones add no call: they are a few more instances on the same pages.
//
// Stopped is listed too, whether or not a set keeps a hibernated pool: a pool machine asleep when its set's pool is turned
// off, or of a set past the hard stop, is seen and ended rather than left on its volume (DispatchSet.backSurplus). A
// stopped machine without the pool's tag is no pool's and is left alone (untaggedStopped).
var listedStates = []string{"pending", "running", "shutting-down", "stopping", "stopped"}

// Describe lists every scale set's machines of this deployment that are starting, running or leaving running in a
// region (listedStates); live splits off the leaving ones.
func (f *Fleet) Describe(ctx context.Context, r *Region) ([]*Machine, error) {
	var out []*Machine
	p := ec2.NewDescribeInstancesPaginator(r.ec2, &ec2.DescribeInstancesInput{MaxResults: aws.Int32(1000), Filters: []ec2types.Filter{
		{Name: aws.String("tag:purpose"), Values: []string{"superci-pull"}},
		{Name: aws.String("tag:" + tagDeployment), Values: []string{f.deployment}},
		{Name: aws.String("tag-key"), Values: []string{"superci-pull-set"}},
		{Name: aws.String("instance-state-name"), Values: listedStates},
	}})
	for p.HasMorePages() {
		page, err := p.NextPage(ctx)
		if err != nil {
			return nil, err
		}
		for _, res := range page.Reservations {
			for _, i := range res.Instances {
				out = append(out, listedMachine(i, r.Name))
			}
		}
	}
	return out, nil
}

// listedMachine is what a listing says of one of our instances in a region.
func listedMachine(i ec2types.Instance, region string) *Machine {
	m := &Machine{ID: aws.ToString(i.InstanceId), Region: region, IP: aws.ToString(i.PublicIpAddress), Type: string(i.InstanceType),
		Lifecycle: "on-demand", Launched: aws.ToTime(i.LaunchTime), Born: rootAttached(i), Image: aws.ToString(i.ImageId)}
	if i.InstanceLifecycle == ec2types.InstanceLifecycleTypeSpot {
		m.Lifecycle = "spot"
	}
	if i.Placement != nil {
		m.AZ = aws.ToString(i.Placement.AvailabilityZone)
	}
	if i.State != nil {
		m.State = string(i.State.Name)
	}
	m.Reclaimed = i.StateReason != nil && strings.HasPrefix(aws.ToString(i.StateReason.Code), "Server.SpotInstance")
	for _, t := range i.Tags {
		switch aws.ToString(t.Key) {
		case "superci-pull-round":
			m.Round = aws.ToString(t.Value)
		case "superci-pull-set":
			m.Set = aws.ToString(t.Value)
		case tagIssued:
			m.Issued, m.Tagged = true, true
		case tagNoticed:
			m.Notice = true
		case tagMode:
			m.Dispatch = aws.ToString(t.Value) == "dispatch"
		case "aws:ec2launchtemplate:version":
			m.Template = aws.ToString(t.Value)
		case tagHib:
			m.Hib = true
			m.RootGB, _ = strconv.Atoi(aws.ToString(t.Value))
		}
	}
	return m
}

// live splits a listing into the machines starting or running, which every set reads as its own, and those leaving
// running, which only a dispatch set reads (DispatchSet.Leaving).
func live(ms []*Machine) (running, leaving []*Machine) {
	for _, m := range ms {
		if m.State == "" || m.State == string(ec2types.InstanceStateNamePending) || m.State == string(ec2types.InstanceStateNameRunning) {
			running = append(running, m)
		} else {
			leaving = append(leaving, m)
		}
	}
	return running, leaving
}

// TagIssued records on EC2 that machines of a region were issued their runner. Every machine of one call gets the
// same value (when), so a burst of issues is one call; EC2 allows only a few mutating calls a second.
func (f *Fleet) TagIssued(ctx context.Context, r *Region, ids []string, when time.Time) error {
	in := &ec2.CreateTagsInput{Resources: ids, Tags: []ec2types.Tag{{Key: aws.String(tagIssued), Value: aws.String(when.UTC().Format(time.RFC3339))}}}
	var err error
	for try := 0; try < 4; try++ {
		if _, err = r.ec2.CreateTags(ctx, in); err == nil || !retryable(err) {
			return err
		}
		time.Sleep(time.Duration(250*(try+1)) * time.Millisecond)
	}
	return err
}

// TagNoticed records on a machine the job a spot notice found running on it.
func (f *Fleet) TagNoticed(ctx context.Context, m *Machine, j JobRef) error {
	r := f.Region(m.Region)
	if r == nil {
		return fmt.Errorf("no region %q", m.Region)
	}
	_, err := r.ec2.CreateTags(ctx, &ec2.CreateTagsInput{Resources: []string{m.ID},
		Tags: []ec2types.Tag{{Key: aws.String(tagNoticed), Value: aws.String(fmt.Sprintf("%s/%s/%d", j.Owner, j.Repo, j.RunID))}}})
	return err
}

// TagLost records on a dispatch machine the job a spot reclaim took from it, so a restart within the hour EC2 still lists
// the machine re-runs the job (NoticedJobs). The job names its machine, not its region: each region is asked in turn.
func (f *Fleet) TagLost(ctx context.Context, j JobRef) error {
	err := fmt.Errorf("no region has %s", j.Instance)
	for _, r := range f.regions {
		if _, err = r.ec2.CreateTags(ctx, &ec2.CreateTagsInput{Resources: []string{j.Instance}, Tags: lostTags(j)}); err == nil {
			return nil
		}
	}
	return err
}

// lostTags are TagLost's tags of a job.
func lostTags(j JobRef) []ec2types.Tag {
	return []ec2types.Tag{
		{Key: aws.String(tagNoticed), Value: aws.String(fmt.Sprintf("%s/%s/%d", j.Owner, j.Repo, j.RunID))},
		{Key: aws.String(tagNoticedRunner), Value: aws.String(clipTag(j.Runner))},
		{Key: aws.String(tagNoticedJob), Value: aws.String(clipTag(j.Name))},
	}
}

// tagValueMax is the most characters EC2 keeps in a tag's value.
const tagValueMax = 256

// clipTag is s within tagValueMax characters: a longer one keeps its first 255 and ends in "…", which sameJobName
// reads as a prefix.
func clipTag(s string) string {
	if r := []rune(s); len(r) > tagValueMax {
		return string(r[:tagValueMax-1]) + "…"
	}
	return s
}

// NoticedJobs is the job of every machine of this deployment EC2 lists with a notice tag, running or ended (EC2
// lists an ended machine for about an hour).
func (f *Fleet) NoticedJobs(ctx context.Context) ([]JobRef, error) {
	var out []JobRef
	for _, r := range f.regions {
		p := ec2.NewDescribeInstancesPaginator(r.ec2, &ec2.DescribeInstancesInput{MaxResults: aws.Int32(1000), Filters: []ec2types.Filter{
			{Name: aws.String("tag:purpose"), Values: []string{"superci-pull"}},
			{Name: aws.String("tag:" + tagDeployment), Values: []string{f.deployment}},
			{Name: aws.String("tag-key"), Values: []string{tagNoticed}},
		}})
		for p.HasMorePages() {
			page, err := p.NextPage(ctx)
			if err != nil {
				return out, err
			}
			for _, res := range page.Reservations {
				for _, in := range res.Instances {
					tags := map[string]string{}
					for _, t := range in.Tags {
						tags[aws.ToString(t.Key)] = aws.ToString(t.Value)
					}
					if j, ok := noticedTags(aws.ToString(in.InstanceId), tags); ok {
						out = append(out, j)
					}
				}
			}
		}
	}
	return out, nil
}

// noticedTags reads a machine's notice tags as its lost job: a dispatch machine's (TagLost) names the identity's runner
// and the job, and the job carries its reclaim as proof; a scale set's machine's runner is the machine's own.
func noticedTags(id string, tags map[string]string) (JobRef, bool) {
	j, ok := noticedJob(tags["superci-pull-set"], id, tags[tagNoticed])
	if ok && tags[tagNoticedRunner] != "" {
		j.Runner, j.Instance, j.Name, j.Reclaimed = tags[tagNoticedRunner], id, tags[tagNoticedJob], true
	}
	return j, ok
}

// noticedJob reads a notice tag (<owner>/<repo>/<run id>) as the job of the machine's runner.
func noticedJob(set, id, tag string) (JobRef, bool) {
	parts := strings.Split(tag, "/")
	if len(parts) != 3 || set == "" {
		return JobRef{}, false
	}
	run, err := strconv.ParseInt(parts[2], 10, 64)
	if err != nil || parts[0] == "" || parts[1] == "" {
		return JobRef{}, false
	}
	return JobRef{Owner: parts[0], Repo: parts[1], RunID: run, Runner: runnerName(set, id)}, true
}

// SpotReclaimed says which of the given machines EC2 reports terminated by a spot interruption. EC2 lists a
// terminated instance for about an hour, so the proof must be read soon after the loss.
func (f *Fleet) SpotReclaimed(ctx context.Context, ids []string) (map[string]bool, error) {
	out := map[string]bool{}
	for _, r := range f.regions {
		for i := 0; i < len(ids); i += 200 {
			p := ec2.NewDescribeInstancesPaginator(r.ec2, &ec2.DescribeInstancesInput{Filters: []ec2types.Filter{
				{Name: aws.String("instance-id"), Values: ids[i:min(len(ids), i+200)]}}})
			for p.HasMorePages() {
				page, err := p.NextPage(ctx)
				if err != nil {
					return nil, err
				}
				for _, res := range page.Reservations {
					for _, in := range res.Instances {
						if in.StateReason != nil && strings.HasPrefix(aws.ToString(in.StateReason.Code), "Server.SpotInstance") {
							out[aws.ToString(in.InstanceId)] = true
						}
					}
				}
			}
		}
	}
	return out, nil
}

// Terminate ends machines, grouped by region.
func (f *Fleet) Terminate(ctx context.Context, ms []*Machine, why string) {
	by := map[string][]string{}
	for _, m := range ms {
		by[m.Region] = append(by[m.Region], m.ID)
	}
	for _, r := range f.regions {
		ids := by[r.Name]
		for len(ids) > 0 {
			k := min(len(ids), 500)
			_, err := r.ec2.TerminateInstances(ctx, &ec2.TerminateInstancesInput{InstanceIds: ids[:k]})
			slog.Info("terminate", "region", r.Name, "why", why, "count", k, "err", errString(err))
			tlEnded(r.Name, why, ids[:k], time.Now())
			ids = ids[k:]
		}
	}
}

// SpotPrices is the latest spot price of each (zone, type) of the given types in a region, in dollars an hour.
func (f *Fleet) SpotPrices(ctx context.Context, r *Region, types []string) (map[string]float64, error) {
	out := map[string]float64{}
	now := time.Now()
	for i := 0; i < len(types); i += 100 {
		batch := types[i:min(len(types), i+100)]
		p := ec2.NewDescribeSpotPriceHistoryPaginator(r.ec2, &ec2.DescribeSpotPriceHistoryInput{StartTime: aws.Time(now), EndTime: aws.Time(now),
			ProductDescriptions: []string{"Linux/UNIX"}, InstanceTypes: toTypes(batch)})
		for p.HasMorePages() {
			page, err := p.NextPage(ctx)
			if err != nil {
				return nil, err
			}
			for _, sp := range page.SpotPriceHistory {
				var v float64
				fmt.Sscan(aws.ToString(sp.SpotPrice), &v)
				out[aws.ToString(sp.AvailabilityZone)+"/"+string(sp.InstanceType)] = v
			}
		}
	}
	return out, nil
}

func toTypes(names []string) []ec2types.InstanceType {
	out := make([]ec2types.InstanceType, len(names))
	for i, n := range names {
		out[i] = ec2types.InstanceType(n)
	}
	return out
}

// Tags is an instance's tags, read from EC2 in its region.
func (f *Fleet) Tags(ctx context.Context, region, id string) (map[string]string, error) {
	r := f.Region(region)
	if r == nil {
		return nil, fmt.Errorf("no region %q", region)
	}
	out, err := r.ec2.DescribeInstances(ctx, &ec2.DescribeInstancesInput{InstanceIds: []string{id}})
	if err != nil {
		return nil, err
	}
	tags := map[string]string{}
	for _, res := range out.Reservations {
		for _, in := range res.Instances {
			for _, t := range in.Tags {
				tags[aws.ToString(t.Key)] = aws.ToString(t.Value)
			}
		}
	}
	return tags, nil
}

func (f *Fleet) Region(name string) *Region {
	for _, r := range f.regions {
		if r.Name == name {
			return r
		}
	}
	return nil
}
