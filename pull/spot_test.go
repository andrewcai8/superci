package main

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
)

// superci-4cpu and superci-8cpu on spot (Nov 29). One spot ask over a diverse list where one type alone was thin: spot
// placement scores (1 to 10, Nov 29 03:40-04:00Z) of 1 for today's 4cpu list and for m8a.2xlarge alone at 300 to 400
// machines, 1 to 3 for each type alone at 150 to 200, and 8 to 9 in both regions for the shipped lists at 300 to 800. What
// spot does not start goes on demand, type by type, whatever on_demand_share; one field (spot) turns it off.

// recording keeps each CreateFleet input a region was asked, in front of its capacity.
type recording struct {
	*capacity
	inputs []*ec2.CreateFleetInput
}

func (r *recording) CreateFleet(ctx context.Context, in *ec2.CreateFleetInput, opts ...func(*ec2.Options)) (*ec2.CreateFleetOutput, error) {
	r.inputs = append(r.inputs, in)
	return r.capacity.CreateFleet(ctx, in, opts...)
}

// spotRefused answers every spot ask as EC2 does at the account's spot vCPU quota: no machine, and the quota's error.
type spotRefused struct{ *capacity }

func (r spotRefused) CreateFleet(ctx context.Context, in *ec2.CreateFleetInput, opts ...func(*ec2.Options)) (*ec2.CreateFleetOutput, error) {
	if in.TargetCapacitySpecification.DefaultTargetCapacityType == ec2types.DefaultTargetCapacityTypeSpot {
		r.capacity.mu.Lock()
		r.capacity.asked = append(r.capacity.asked, "spot refused")
		r.capacity.mu.Unlock()
		return &ec2.CreateFleetOutput{Errors: []ec2types.CreateFleetError{{ErrorCode: aws.String("MaxSpotInstanceCountExceeded")}}}, nil
	}
	return r.capacity.CreateFleet(ctx, in, opts...)
}

// shippedSpec is a set of the shipped config (deploy/override.json over config.json), as the listener runs it.
func shippedSpec(t *testing.T, label string) SetSpec {
	t.Helper()
	sets := shippedConfig(t).Sets()
	i := slices.IndexFunc(sets, func(s SetSpec) bool { return s.Name == label })
	if i < 0 {
		t.Fatalf("no %s in the shipped config", label)
	}
	return sets[i]
}

// shippedLaunch is launchSet over the shipped spec of label: each region's fleet is fleets(region index, its capacity).
func shippedLaunch(t *testing.T, label string, fleets func(int, *capacity) fleetAPI, regions ...map[string]int) (*SetFleet, []*capacity) {
	t.Helper()
	spec := shippedSpec(t, label)
	sf := &SetFleet{fleet: &Fleet{}, spec: spec, regions: map[string]*setRegion{}}
	var caps []*capacity
	for k, left := range regions {
		name := []string{"us-east-1", "us-east-2"}[k]
		c := &capacity{left: left}
		caps = append(caps, c)
		sf.fleet.regions = append(sf.fleet.regions, &Region{Name: name, Weight: 2 - k, fleets: fleets(k, c)})
		var offers []ec2types.InstanceTypeOffering
		for _, typ := range spec.Types {
			offers = append(offers, ec2types.InstanceTypeOffering{InstanceType: ec2types.InstanceType(typ), Location: aws.String(name + "a")})
		}
		sf.regions[name] = &setRegion{template: "lt", version: "1", pools: rankedPools(offers, map[string]string{name + "a": "subnet-" + name}, spec.Types)}
	}
	return sf, caps
}

// The shipped sizes ask spot first, in one capacity-optimized-prioritized fleet over every type of their list in its order,
// and with spot to spare start every machine on spot, whatever the on-demand share.
func TestTheShippedSpotSizesAskTheirWholeListOnSpotInOneCapacityOptimizedFleet(t *testing.T) {
	for label, want := range map[string][]string{
		"superci-4cpu": {"m8azn.xlarge", "m8a.xlarge", "r8a.xlarge", "m7a.xlarge", "r7a.xlarge"},
		"superci-8cpu": {"m8a.2xlarge", "r8a.2xlarge", "m7a.2xlarge", "r7a.2xlarge", "m8i.2xlarge", "r8i.2xlarge"},
	} {
		if spec := shippedSpec(t, label); !spec.Spot || !slices.Equal(spec.Types, want) {
			t.Fatalf("%s ships spot %v over %v, want spot over %v", label, spec.Spot, spec.Types, want)
		}
		plenty := map[string]int{}
		for _, typ := range want {
			plenty[typ+"/spot"], plenty[typ+"/on-demand"] = 100, 100
		}
		var recs []*recording
		sf, _ := shippedLaunch(t, label, func(_ int, c *capacity) fleetAPI { r := &recording{capacity: c}; recs = append(recs, r); return r }, plenty, maps(plenty))
		got := sf.Launch(context.Background(), "r1", 9, 0) // the on-demand share is spent: spot needs none of it
		for _, m := range got {
			if m.Lifecycle != "spot" {
				t.Fatalf("%s started %s %s with spot to spare", label, m.Lifecycle, m.Type)
			}
		}
		if len(got) != 9 {
			t.Fatalf("%s started %d of 9", label, len(got))
		}
		for k, r := range recs {
			if len(r.inputs) != 1 {
				t.Fatalf("%s: region %d was asked %d times with spot to spare, want one spot fleet", label, k, len(r.inputs))
			}
			in := r.inputs[0]
			if in.TargetCapacitySpecification.DefaultTargetCapacityType != ec2types.DefaultTargetCapacityTypeSpot ||
				in.SpotOptions.AllocationStrategy != ec2types.SpotAllocationStrategyCapacityOptimizedPrioritized {
				t.Fatalf("%s: asked %v with %v, want spot, capacity-optimized-prioritized", label, in.TargetCapacitySpecification.DefaultTargetCapacityType, in.SpotOptions.AllocationStrategy)
			}
			var types []string
			for _, o := range in.LaunchTemplateConfigs[0].Overrides {
				if p := int(aws.ToFloat64(o.Priority)); want[p] != string(o.InstanceType) {
					t.Fatalf("%s: %s has priority %d, want its place in the list", label, o.InstanceType, p)
				}
				types = append(types, string(o.InstanceType))
			}
			if !slices.Equal(types, want) {
				t.Fatalf("%s: one spot fleet over %v, want every type of the list %v", label, types, want)
			}
		}
	}
}

// Spot refused (no capacity in any pool, or the account's spot quota), the machines start on demand, type by type in the
// list's order, whatever the on-demand share, and the regions' spot shortfall is asked of the other region first.
func TestASpotSizeRefusedSpotStartsOnDemandTypeByTypeWhateverTheShare(t *testing.T) {
	for name, fleets := range map[string]func(int, *capacity) fleetAPI{
		"no spot capacity": func(_ int, c *capacity) fleetAPI { return c },
		"spot quota":       func(_ int, c *capacity) fleetAPI { return spotRefused{c} },
	} {
		// m8azn.xlarge's on demand is short too: the next type's comes next.
		east := map[string]int{"m8azn.xlarge/on-demand": 2, "m8a.xlarge/on-demand": 100}
		sf, caps := shippedLaunch(t, "superci-4cpu", fleets, east, map[string]int{})
		got := shapes(sf.Launch(context.Background(), "r1", 6, 0))
		if want := map[string]int{"m8azn.xlarge/on-demand": 2, "m8a.xlarge/on-demand": 4}; !sameShapes(got, want) {
			t.Fatalf("%s: 6 machines started as %v, want %v", name, got, want)
		}
		calls := caps[0].asked
		if len(calls) < 3 || !strings.HasPrefix(calls[0], "spot") {
			t.Fatalf("%s: us-east-1 was asked %q, want spot first", name, calls)
		}
		var od []string
		for _, call := range calls {
			if f := strings.Fields(call); f[0] == "on-demand" {
				if len(f) != 2 {
					t.Fatalf("%s: one on-demand fleet over several types: %q", name, call)
				}
				od = append(od, f[1])
			}
		}
		if len(od) < 2 || od[0] != "m8azn.xlarge" || od[1] != "m8a.xlarge" {
			t.Fatalf("%s: on demand asked %v, want the list's order (m8azn.xlarge, then m8a.xlarge)", name, od)
		}
	}
}

// spot false (one field in the override) puts a shipped size back on the on_demand path it shipped on before: each type on
// demand first, in its order, then spot. The switch is read from the override as the listener reads it.
func TestTheSpotSwitchOffRestoresOnDemandFirst(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("deploy", "override.json"))
	if err != nil {
		t.Fatal(err)
	}
	off := strings.ReplaceAll(string(raw), `"spot": true`, `"spot": false`)
	if strings.Count(string(raw), `"spot": true`) != 2 || off == string(raw) {
		t.Fatalf("the shipped override turns spot on for %d sizes, want superci-4cpu and superci-8cpu", strings.Count(string(raw), `"spot": true`))
	}
	path := filepath.Join(t.TempDir(), "override.json")
	if err := os.WriteFile(path, []byte(off), 0o600); err != nil {
		t.Fatal(err)
	}
	c, err := LoadConfig(path)
	if err != nil {
		t.Fatalf("the override with spot off: %v", err)
	}
	for _, label := range []string{"superci-4cpu", "superci-8cpu"} {
		i := slices.IndexFunc(c.Sets(), func(s SetSpec) bool { return s.Name == label })
		spec := c.Sets()[i]
		if spec.Spot || !spec.OnDemand {
			t.Fatalf("%s with spot off: spot %v on_demand %v, want on_demand", label, spec.Spot, spec.OnDemand)
		}
		both := map[string]int{}
		for _, typ := range spec.Types {
			both[typ+"/spot"], both[typ+"/on-demand"] = 100, 100
		}
		sf := launchMix(t, label, func(s *SetSpec) { *s = spec }, both, maps(both))
		got := shapes(sf.Launch(context.Background(), "r1", 4, 0))
		if want := map[string]int{spec.Types[0] + "/on-demand": 4}; !sameShapes(got, want) {
			t.Fatalf("%s with spot off: started %v, want %v (its first type on demand)", label, got, want)
		}
	}
}

// A size sets spot, or on_demand_first or spot_first, not both: spot already decides every type's order.
func TestSpotBesideOnDemandFirstOrSpotFirstIsRefused(t *testing.T) {
	for name, mix := range map[string]func(*SizeConfig){
		"with on_demand_first": func(s *SizeConfig) { s.OnDemand, s.OnDemandFirst = false, 1 },
		"with spot_first":      func(s *SizeConfig) { s.OnDemand, s.SpotFirst = false, 1 },
	} {
		c, err := LoadConfig("")
		if err != nil {
			t.Fatal(err)
		}
		s := c.Sizes["superci-4cpu"]
		mix(&s)
		c.Sizes["superci-4cpu"] = s
		if err := c.validate(); err == nil || !strings.Contains(err.Error(), "spot") {
			t.Fatalf("spot %s: %v, want refused", name, err)
		}
	}
}

// The hibernated reserve of a spot size is on demand: EC2 may hibernate or take a spot machine only on its own terms, a
// stopped spot machine starts only where its pool has spot, and a sleeper costs its volume alone either way. So a reclaim
// never takes a sleeper.
func TestASpotSizesHibernatedReserveIsOnDemand(t *testing.T) {
	sf := hibFleet(t, &zones{})
	sf.spec.Spot = true
	var recs []*recording
	for _, r := range sf.fleet.regions {
		rec := &recording{capacity: &capacity{left: map[string]int{"m8azn.3xlarge/on-demand": 100, "m8a.2xlarge/on-demand": 100}}}
		r.fleets = rec
		recs = append(recs, rec)
	}
	got := sf.LaunchBack(context.Background(), "r1", 3)
	if len(got) != 3 {
		t.Fatalf("the reserve started %d of 3", len(got))
	}
	for _, rec := range recs {
		for _, in := range rec.inputs {
			if in.TargetCapacitySpecification.DefaultTargetCapacityType != ec2types.DefaultTargetCapacityTypeOnDemand {
				t.Fatalf("a refill of the reserve asked %v, want on demand", in.TargetCapacitySpecification.DefaultTargetCapacityType)
			}
		}
	}
}

// Every type a spot size launches is priced, and the shipped spot sizes at their max fit the account's spot vCPU quota of
// both regions together (us-east-1 15,000, us-east-2 10,000, read Nov 29 18:00Z), with the scale sets that run on spot beside them.
func TestTheSpotSizesFitTheAccountsSpotQuota(t *testing.T) {
	const spotQuotaVCPU = 15000 + 10000
	c := shippedConfig(t)
	total := 0
	for label, s := range c.Sizes {
		if s.OnDemand && !s.Spot {
			continue
		}
		biggest := s.CPU
		for _, typ := range s.Types {
			if _, ok := onDemandListPrice[typ]; !ok {
				t.Errorf("%s launches %s, which has no list price", label, typ)
			}
			biggest = max(biggest, vcpus[typ])
		}
		total += s.Max * biggest
	}
	if total > spotQuotaVCPU {
		t.Fatalf("the spot sizes at their max ask %d vCPU, over the account's %d", total, spotQuotaVCPU)
	}
}

// Autopool's cold top-up (#137) is the launcher's Plan and then Launch, as main.go's dispatch loop calls them: on a shipped
// spot size every machine of a burst's pool starts on spot while spot has room, and on demand, whatever the share, when
// spot is refused.
func TestAnAutopoolTopUpOfAShippedSpotSizeStartsOnSpotAndFallsToOnDemand(t *testing.T) {
	t0 := time.Now().Add(-time.Hour)
	l, sets := shippedListener(t, t0)
	for _, d := range sets {
		arriveAt(d, 20, t0)
	}
	l.setPools(t0)
	for _, label := range []string{"superci-4cpu", "superci-8cpu"} {
		d := sets[label]
		_, round, n := d.Plan(t0) // its size is autopool's tuning (deploy/override.json), not this test's
		if n <= 0 {
			t.Fatalf("%s: the burst's top-up is %d cold, want a cold top-up", label, n)
		}
		spec := shippedSpec(t, label)
		both := map[string]int{} // on demand has room too: a size off the spot branch would take it first
		for _, typ := range spec.Types {
			both[typ+"/spot"], both[typ+"/on-demand"] = 100, 100
		}
		for name, room := range map[string]map[string]int{"spot has room": both, "spot refused": both} {
			sf, _ := shippedLaunch(t, label, func(_ int, c *capacity) fleetAPI { return spotRefusedIf(name == "spot refused", c) }, room, maps(room))
			got := sf.Launch(context.Background(), round, n, d.OnDemandRoom(l.config().OnDemand, n, t0))
			want := "spot"
			if name == "spot refused" {
				want = "on-demand"
			}
			if len(got) != n {
				t.Fatalf("%s, %s: the top-up started %d of %d", label, name, len(got), n)
			}
			for _, m := range got {
				if m.Lifecycle != want {
					t.Fatalf("%s, %s: a top-up machine started %s %s, want %s", label, name, m.Lifecycle, m.Type, want)
				}
			}
			if name == "spot has room" { // /state shows the mix the top-up started, by type and lifecycle
				for i, m := range got { // each fake region numbers its own machines from i-0001: one id each, as EC2 gives
					m.ID = fmt.Sprintf("i-0top%03d", i)
				}
				d.Launched(round, got, t0)
				shown := 0
				for k, v := range d.Snapshot(t0).Types {
					if !strings.HasSuffix(k, "/spot") {
						t.Fatalf("%s: /state's types hold %s", label, k)
					}
					shown += v
				}
				if shown != n {
					t.Fatalf("%s: /state's types count %d machines, want the top-up's %d", label, shown, n)
				}
			}
		}
	}
}

// Each dispatch set publishes the running pool by type and lifecycle, its on-demand share and its noticed machines: how a
// spot size's capacity-optimized ask split across its list, how dry its spot ran, and how many jobs run on after a notice.
// No alarm reads them.
func TestADispatchSetPublishesItsLaunchedTypesOnDemandShareAndNoticedMachines(t *testing.T) {
	m := Metrics{Dispatch: []DispatchSnapshot{{Set: "superci-4cpu", Machines: 4, OnDemand: 1, Noticed: 1,
		Types: map[string]int{"m8a.xlarge/spot": 2, "r8a.xlarge/spot": 1, "m8azn.xlarge/on-demand": 1}}}}
	byType := map[string]float64{}
	got := map[string]float64{}
	for _, d := range metricData(m, time.Now()) {
		dims := map[string]string{}
		for _, x := range d.Dimensions {
			dims[aws.ToString(x.Name)] = aws.ToString(x.Value)
		}
		if dims["Set"] != "superci-4cpu" {
			continue
		}
		if aws.ToString(d.MetricName) == "DispatchMachinesByType" {
			byType[dims["Type"]+"/"+dims["Lifecycle"]] = aws.ToFloat64(d.Value)
		} else if len(dims) == 1 {
			got[aws.ToString(d.MetricName)] = aws.ToFloat64(d.Value)
		}
	}
	if want := map[string]float64{"m8a.xlarge/spot": 2, "r8a.xlarge/spot": 1, "m8azn.xlarge/on-demand": 1}; len(byType) != 3 ||
		byType["m8a.xlarge/spot"] != 2 || byType["r8a.xlarge/spot"] != 1 || byType["m8azn.xlarge/on-demand"] != 1 {
		t.Fatalf("DispatchMachinesByType %v, want %v", byType, want)
	}
	if got["DispatchOnDemandShare"] != 0.25 || got["DispatchNoticed"] != 1 {
		t.Fatalf("DispatchOnDemandShare %v and DispatchNoticed %v, want 0.25 and 1", got["DispatchOnDemandShare"], got["DispatchNoticed"])
	}
}

// spotRefusedIf is EC2 refusing every spot ask (spotRefused) when on, else the capacity as it is.
func spotRefusedIf(on bool, c *capacity) fleetAPI {
	if on {
		return spotRefused{c}
	}
	return c
}
