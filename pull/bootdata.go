package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	"github.com/aws/smithy-go"
)

// What a launch template version boots, as one hash.
//
// A hibernated machine holds what it booted: the image, the user data (agent, boot.sh, the pins of that hour), the root
// volume. Whether a sleeper is stale is a question about that content, not about the number EC2 gave the template version
// it came from: every start that makes a version, for whatever reason, would otherwise end the whole reserve (Nov 28: #105,
// a config-only release, moved the hibernated templates from version 2 to 3 with the same data in both, and 88 sleepers of
// superci-8cpu and 166 of superci-4cpu went stale, about 300 hydrated machines thrown away for a release that changed
// nothing a sleeper would boot).
//
// So a sleeper is stale when the data of the version it booted from hashes differently from the data the set launches now
// (SetFleet.boots, read by staleRelease). Each version's hash is known as follows, and why:
//   - A version this listener makes carries its hash in its VersionDescription (bootDescription), written by the same call
//     that makes it. The description is EC2's own record of the version and is immutable with it, so it is not inside the
//     template data (no circularity: the hash is of the data, and the description is outside it), is not one more tag on
//     the machine that a launch path could omit, and does not depend on how EC2 reports the data back (the shapes
//     sameData has to tolerate: an ARN for a name, gzip bytes, defaults).
//   - A version made before this (no description) is the current data when sameData says so, and otherwise something else.
//   - A sleeper's version is the one EC2 itself tags it with (aws:ec2launchtemplate:version, read into Machine.Template), so
//     a listener that restarts and adopts the sleepers it lists classifies each by the same map it builds at its start,
//     from the template's newest versions (versionWindow). A version outside the map, or made by another process after the
//     start, is unknown: not stale. Age (hibLimit) still ends it within 8 hours.

// bootHashFields are the fields of the template data that make up a version's hash, by name in ec2types.RequestLaunchTemplateData.
// TagSpecifications is left out on purpose: the tags name the deployment, the set and its mode, which the template's own name
// and the user data (its @MODE@) already carry, and tags do not change what the machine boots. TestEveryFieldOfTheTemplateDataIsHashedOrLeftOutOnPurpose
// fails when templateData or hibTemplateData sets a field in neither list.
var (
	bootHashFields     = []string{"ImageId", "UserData", "SecurityGroupIds", "IamInstanceProfile", "InstanceInitiatedShutdownBehavior", "MetadataOptions", "BlockDeviceMappings", "HibernationOptions"}
	bootHashLeftOutFor = map[string]string{"TagSpecifications": "tags name the deployment, set and mode, which the template's name and user data already carry; they do not change the boot"}
)

const (
	// bootDescriptionPrefix starts the VersionDescription of a version this listener made; v1 is the field list above.
	bootDescriptionPrefix = "superci-boot/v1 sha256="
	// versionWindow is how many of a template's newest versions a start reads to find the one that holds its data, and to map
	// sleepers' versions to their data. A reserve turns over within 8 hours, so its sleepers are on the last few versions.
	versionWindow = 100
)

// bootHash is the hash of the data a machine launched from this template data boots.
func bootHash(d *ec2types.RequestLaunchTemplateData) string {
	var b strings.Builder
	line := func(k string, v any) { fmt.Fprintf(&b, "%s=%v\n", k, v) }
	line("image", aws.ToString(d.ImageId))
	// The script, not its gzip: another Go release that zips the same script differently is the same boot (userDataScript).
	if script, ok := userDataScript(aws.ToString(d.UserData)); ok {
		sum := sha256.Sum256([]byte(script))
		line("script", hex.EncodeToString(sum[:]))
	} else {
		line("script-raw", aws.ToString(d.UserData))
	}
	line("groups", strings.Join(d.SecurityGroupIds, ","))
	if p := d.IamInstanceProfile; p != nil {
		line("profile", cmpOr(aws.ToString(p.Name), profileName(aws.ToString(p.Arn))))
	}
	line("shutdown", d.InstanceInitiatedShutdownBehavior)
	if m := d.MetadataOptions; m != nil {
		line("imds", fmt.Sprint(m.HttpTokens, "/", aws.ToInt32(m.HttpPutResponseHopLimit), "/", cmpOr(string(m.HttpEndpoint), "enabled")))
	}
	for _, bd := range d.BlockDeviceMappings {
		e := bd.Ebs
		if e == nil {
			line("disk", aws.ToString(bd.DeviceName))
			continue
		}
		line("disk", fmt.Sprint(aws.ToString(bd.DeviceName), "/", aws.ToInt32(e.VolumeSize), "/", e.VolumeType, "/", aws.ToInt32(e.Iops), "/", aws.ToInt32(e.Throughput),
			"/", aws.ToBool(e.Encrypted), "/", aws.ToBool(e.DeleteOnTermination), "/", aws.ToString(e.KmsKeyId), "/", aws.ToString(e.SnapshotId)))
	}
	line("hibernate", d.HibernationOptions != nil && aws.ToBool(d.HibernationOptions.Configured))
	sum := sha256.Sum256([]byte(b.String()))
	return hex.EncodeToString(sum[:])
}

func cmpOr(a, b string) string {
	if a != "" {
		return a
	}
	return b
}

// profileName is the name in an instance profile's ARN.
func profileName(arn string) string { return arn[strings.LastIndex(arn, "/")+1:] }

// bootDescription is the VersionDescription of a version that holds data of the hash.
func bootDescription(hash string) string { return bootDescriptionPrefix + hash }

// descriptionHash is the hash a version's description carries, or "".
func descriptionHash(desc string) string {
	if h, ok := strings.CutPrefix(desc, bootDescriptionPrefix); ok && len(h) == sha256.Size*2 {
		return h
	}
	return ""
}

// versionHash is what one version of a template boots: its description's hash, or the current hash when a version without
// one holds the data now asked for (sameData), or a mark of its own when it holds something else.
func versionHash(v ec2types.LaunchTemplateVersion, data *ec2types.RequestLaunchTemplateData, want string) string {
	if h := descriptionHash(aws.ToString(v.VersionDescription)); h != "" {
		return h
	}
	if sameData(v.LaunchTemplateData, data) {
		return want
	}
	return "other-" + strconv.FormatInt(aws.ToInt64(v.VersionNumber), 10)
}

// templateVersions reads a template's newest versions (versionWindow) and says what each boots, by version number, and the
// latest version (nil when there is none). A failed read is an error, never "nothing found": the caller would make a version for data it
// may already hold.
func templateVersions(ctx context.Context, api templateAPI, id string, data *ec2types.RequestLaunchTemplateData, want string) (latest *ec2types.LaunchTemplateVersion, hashes map[int64]string, err error) {
	out, err := api.DescribeLaunchTemplateVersions(ctx, &ec2.DescribeLaunchTemplateVersionsInput{LaunchTemplateId: aws.String(id), Versions: []string{"$Latest"}})
	if err != nil {
		return nil, nil, err
	}
	hashes = map[int64]string{}
	if len(out.LaunchTemplateVersions) != 1 {
		return nil, hashes, nil
	}
	versions := out.LaunchTemplateVersions
	latest = &out.LaunchTemplateVersions[0]
	last := aws.ToInt64(latest.VersionNumber)
	if last > 1 {
		in := &ec2.DescribeLaunchTemplateVersionsInput{LaunchTemplateId: aws.String(id),
			MinVersion: aws.String(strconv.FormatInt(max(1, last-versionWindow+1), 10)), MaxVersion: aws.String(strconv.FormatInt(last, 10))}
		versions = nil
		for {
			page, err := api.DescribeLaunchTemplateVersions(ctx, in)
			if err != nil {
				return nil, nil, err
			}
			versions = append(versions, page.LaunchTemplateVersions...)
			if page.NextToken == nil || aws.ToString(page.NextToken) == "" {
				break
			}
			in.NextToken = page.NextToken
		}
	}
	for _, v := range versions {
		hashes[aws.ToInt64(v.VersionNumber)] = versionHash(v, data, want)
	}
	if _, ok := hashes[last]; !ok { // the range read missed the latest (a version made in between): read it as the first call did
		hashes[last] = versionHash(*latest, data, want)
	}
	return latest, hashes, nil
}

// newestHolding is the newest version of hashes that boots the hash, or 0.
func newestHolding(hashes map[int64]string, want string) int64 {
	var best int64
	for n, h := range hashes {
		if h == want && n > best {
			best = n
		}
	}
	return best
}

// versionMap is hashes by the version's number as EC2 tags a machine with it.
func versionMap(hashes map[int64]string) map[string]string {
	out := make(map[string]string, len(hashes))
	for n, h := range hashes {
		out[strconv.FormatInt(n, 10)] = h
	}
	return out
}

// templateMissing says whether EC2 answered that no template has the name asked for.
func templateMissing(err error) bool {
	var api smithy.APIError
	return errors.As(err, &api) && strings.HasPrefix(api.ErrorCode(), "InvalidLaunchTemplateName.NotFound")
}

// dataDiff names the first field in which a stored template version differs from the data a start would make, or "": what
// sameData decides, with the reason. A start that makes a version logs it, so a version made for data that looks the same
// says which field EC2 reported differently.
func dataDiff(have *ec2types.ResponseLaunchTemplateData, want *ec2types.RequestLaunchTemplateData) string {
	if have == nil || have.MetadataOptions == nil || len(have.BlockDeviceMappings) != 1 || have.BlockDeviceMappings[0].Ebs == nil {
		return "data shape (no metadata options, or not one root volume)"
	}
	h, w := have.BlockDeviceMappings[0], want.BlockDeviceMappings[0]
	haveScript, ok := userDataScript(aws.ToString(have.UserData))
	if wantScript, wok := userDataScript(aws.ToString(want.UserData)); !ok || !wok || haveScript != wantScript {
		return "user data"
	}
	for _, c := range []struct {
		field string
		same  bool
	}{
		{"ImageId", aws.ToString(have.ImageId) == aws.ToString(want.ImageId)},
		{"SecurityGroupIds", slices.Equal(have.SecurityGroupIds, want.SecurityGroupIds)},
		// EC2 may report the profile by name or by ARN (templateData sets it by name, fleet.go): the hash treats the two alike,
		// and so must this, or every version made before descriptions differs on the first start and the reserve turns over.
		{"IamInstanceProfile", have.IamInstanceProfile != nil && cmpOr(aws.ToString(have.IamInstanceProfile.Name), profileName(aws.ToString(have.IamInstanceProfile.Arn))) == "superci-pull-cache-machine"},
		{"root device name", aws.ToString(h.DeviceName) == aws.ToString(w.DeviceName)},
		{"root size", aws.ToInt32(h.Ebs.VolumeSize) == aws.ToInt32(w.Ebs.VolumeSize)},
		{"root throughput", aws.ToInt32(h.Ebs.Throughput) == aws.ToInt32(w.Ebs.Throughput)},
		{"root iops", aws.ToInt32(h.Ebs.Iops) == aws.ToInt32(w.Ebs.Iops)},
		{"root encryption", aws.ToBool(h.Ebs.Encrypted) == aws.ToBool(w.Ebs.Encrypted)},
		{"HibernationOptions", hibernates(have.HibernationOptions) == (want.HibernationOptions != nil && aws.ToBool(want.HibernationOptions.Configured))},
		{"metadata hop limit", aws.ToInt32(have.MetadataOptions.HttpPutResponseHopLimit) == aws.ToInt32(want.MetadataOptions.HttpPutResponseHopLimit)},
		{"metadata tokens", string(have.MetadataOptions.HttpTokens) == string(want.MetadataOptions.HttpTokens)},
	} {
		if !c.same {
			return c.field
		}
	}
	return ""
}

// boots says whether a machine that booted from a version of the type's hibernated template boots what the set launches
// now (same), and whether the version is known at all (known). A region, type or version the start did not read is unknown.
func (sf *SetFleet) boots(region, typ, version string) (same, known bool) {
	sr := sf.regions[region]
	if sr == nil {
		return false, false
	}
	ht, ok := sr.hib[typ]
	if !ok || ht.hash == "" {
		return false, false
	}
	h, ok := ht.versions[version]
	return h == ht.hash, ok
}

// latestWhy says why the latest version of a template is not the data a start asks for: the field a version without a
// description differs in, or that the data it was made for hashes differently.
func latestWhy(latest *ec2types.LaunchTemplateVersion, data *ec2types.RequestLaunchTemplateData) string {
	if descriptionHash(aws.ToString(latest.VersionDescription)) != "" {
		return "made for data that hashes differently"
	}
	return "no description, and it differs in " + cmpOr(dataDiff(latest.LaunchTemplateData, data), "nothing sameData reads")
}
