package main

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// On-demand cold launches of superci-4cpu and superci-8cpu always asked us-east-1 first, so a region weight moved only
// spot and the hibernated pool's refills (Nov 28: no on-demand cold launch in us-east-2 for 24 h, while its machines stalled
// against GitHub at a sixth of us-east-1's rate). on_demand_weights makes them follow the weights, and is off by default.

// odSet is launchSet's two regions weighted w1 (us-east-1) and w2 (us-east-2), with room for east and west, and the switch on or off.
// The size's spot is off (spotOff): these are the on_demand path's asks.
func odSet(t *testing.T, label string, w1, w2 int, on bool, east, west map[string]int) *SetFleet {
	t.Helper()
	sf := launchMix(t, label, spotOff, east, west)
	sf.fleet.regions[0].Weight, sf.fleet.regions[1].Weight = w1, w2
	sf.fleet.SetOnDemandWeights(on)
	return sf
}

// odRoomy is room for a hundred thousand machines of each type, on demand.
func odRoomy(label string) map[string]int {
	out := map[string]int{}
	for _, typ := range []string{"m8azn.xlarge", "m8a.xlarge", "r8a.xlarge", "m8azn.3xlarge", "m8a.2xlarge"} {
		out[typ+"/on-demand"] = 100000
		out[typ+"/spot"] = 100000
	}
	return out
}

func inRegion(ms []*Machine) map[string]int {
	out := map[string]int{}
	for _, m := range ms {
		out[m.Region]++
	}
	return out
}

// launchStream makes launches of the sizes in turn, rounds times over (each its own round, so its own ClientTokens), and
// returns every machine started.
func launchStream(t *testing.T, sf *SetFleet, sizes []int, rounds int) []*Machine {
	t.Helper()
	var all []*Machine
	for i := range rounds {
		for j, n := range sizes {
			got := sf.Launch(context.Background(), fmt.Sprintf("r%d-%d", i, j), n, n)
			if len(got) != n {
				t.Fatalf("launch %d.%d asked %d and got %d", i, j, n, len(got))
			}
			all = append(all, got...)
		}
	}
	return all
}

// Off, the default, on-demand launches ask us-east-1 first whatever the weights: today's order, and the weights reach only
// spot and the refills.
func TestOnDemandAsksUsEast1FirstWhileTheSwitchIsOff(t *testing.T) {
	for _, label := range []string{"superci-4cpu", "superci-8cpu"} {
		for _, w := range [][2]int{{2, 1}, {1, 1}, {3, 7}, {0, 1}} {
			sf := odSet(t, label, w[0], w[1], false, odRoomy(label), odRoomy(label))
			if (&Fleet{}).onDemandWeighted() {
				t.Fatal("a fleet that was told nothing follows the weights on demand")
			}
			got := inRegion(launchStream(t, sf, []int{1, 3, 2, 5}, 20))
			if got["us-east-1"] != 220 || got["us-east-2"] != 0 {
				t.Fatalf("%s at weights %d:%d with the switch off: %v, want all 220 in us-east-1", label, w[0], w[1], got)
			}
			if calls := sf.fleet.regions[1].fleets.(*capacity).asked; len(calls) != 0 {
				t.Fatalf("%s at weights %d:%d: us-east-2 was asked %q with us-east-1 able to start every machine", label, w[0], w[1], calls)
			}
		}
	}
}

// On, the machines of a stream of launches, big and small, split by the weights: within one machine of the exact share over
// the stream (the carry), the same on every run, and a weight of 0 sends none to its region while the other has room.
func TestOnDemandFollowsTheWeightsWhenOn(t *testing.T) {
	sizes := []int{1, 3, 2, 1, 5} // 12 machines a round: launches of 1 are the common ones, and a floor split sends each to the last region
	for _, label := range []string{"superci-4cpu", "superci-8cpu"} {
		for _, c := range []struct{ w1, w2, east int }{{1, 1, 600}, {7, 3, 840}, {3, 7, 360}, {2, 1, 800}, {0, 1, 0}, {1, 0, 1200}} {
			var runs [2]string // each launch's machines by region, in order: the regions are asked at once, so not the machines' order
			for run := range runs {
				sf := odSet(t, label, c.w1, c.w2, true, odRoomy(label), odRoomy(label))
				var perLaunch []string
				east, west := 0, 0
				for i := range 100 {
					for j, n := range sizes {
						got := inRegion(sf.Launch(context.Background(), fmt.Sprintf("r%d-%d", i, j), n, n))
						if got["us-east-1"]+got["us-east-2"] != n {
							t.Fatalf("%s at weights %d:%d: launch %d.%d asked %d and got %v", label, c.w1, c.w2, i, j, n, got)
						}
						east, west = east+got["us-east-1"], west+got["us-east-2"]
						perLaunch = append(perLaunch, fmt.Sprintf("%d/%d", got["us-east-1"], got["us-east-2"]))
					}
				}
				runs[run] = strings.Join(perLaunch, " ")
				if d := east - c.east; d < -1 || d > 1 || east+west != 1200 {
					t.Fatalf("%s at weights %d:%d: %d in us-east-1 and %d in us-east-2 of 1200, want us-east-1 %d (+-1)", label, c.w1, c.w2, east, west, c.east)
				}
				if c.w1 == 0 && sf.fleet.regions[0].fleets.(*capacity).n != 0 || c.w2 == 0 && sf.fleet.regions[1].fleets.(*capacity).n != 0 {
					t.Fatalf("%s at weights %d:%d: the region of weight 0 started machines while the other had room", label, c.w1, c.w2)
				}
			}
			if runs[0] != runs[1] {
				t.Fatalf("%s at weights %d:%d: two runs of the same launches split differently", label, c.w1, c.w2)
			}
		}
	}
}

// One big launch splits as spot does (n*weight/total, the last region the rest), so a burst is not split differently from
// a stream.
func TestOnDemandBurstSplitsByTheWeightsWhenOn(t *testing.T) {
	sf := odSet(t, "superci-8cpu", 7, 3, true, odRoomy("superci-8cpu"), odRoomy("superci-8cpu"))
	if got := inRegion(sf.Launch(context.Background(), "burst", 100, 100)); got["us-east-1"] != 70 || got["us-east-2"] != 30 {
		t.Fatalf("100 machines at 7:3 started as %v, want 70 and 30", got)
	}
}

// A region that is short, has been refused its image, or has no capacity at all is made up for by the other, so the
// weights never strand a launch. The region that came up short is asked first (its own part), then the other for the rest.
func TestAnOnDemandLaunchFallsBackToTheOtherRegion(t *testing.T) {
	for _, label := range []string{"superci-4cpu", "superci-8cpu"} {
		typ := map[string]string{"superci-4cpu": "m8azn.xlarge", "superci-8cpu": "m8a.2xlarge"}[label]
		some := func(n int) map[string]int { return map[string]int{typ + "/on-demand": n} }
		for _, c := range []struct {
			name         string
			w1, w2       int
			east, west   map[string]int
			refuseWest   bool
			wantE, wantW int
		}{
			{name: "the lighter region is out of capacity", w1: 7, w2: 3, east: some(100), west: some(0), wantE: 10, wantW: 0},
			{name: "the heavier region is out of capacity", w1: 3, w2: 7, east: some(0), west: some(100), wantE: 0, wantW: 10},
			{name: "all to us-east-2 and it starts only part", w1: 0, w2: 1, east: some(100), west: some(4), wantE: 6, wantW: 4},
			{name: "all to us-east-2 and it has none", w1: 0, w2: 1, east: some(100), west: some(0), wantE: 10, wantW: 0},
			{name: "us-east-2's image is refused", w1: 1, w2: 1, east: some(100), west: some(100), refuseWest: true, wantE: 10, wantW: 0},
			{name: "all to us-east-1 and it has none", w1: 1, w2: 0, east: some(0), west: some(100), wantE: 0, wantW: 10},
		} {
			sf := odSet(t, label, c.w1, c.w2, true, c.east, c.west)
			if c.refuseWest {
				sf.fleet.regions[1].refused = "image gone"
			}
			got := inRegion(sf.Launch(context.Background(), "r1", 10, 10))
			if got["us-east-1"] != c.wantE || got["us-east-2"] != c.wantW {
				t.Fatalf("%s, %s: 10 machines started as %v, want %d in us-east-1 and %d in us-east-2", label, c.name, got, c.wantE, c.wantW)
			}
		}
	}
}

// The room still bounds an on-demand ask when it follows the weights: the split is of the room, so a room of 4 at 1:1 is
// 2 and 2, and what a region lacks is made up inside it.
func TestTheRoomBoundsAWeightedOnDemandAsk(t *testing.T) {
	roomy := map[string]int{"m8azn.xlarge/on-demand": 100}
	sf := odSet(t, "superci-4cpu", 1, 1, true, roomy, maps(roomy))
	if got := inRegion(sf.onDemand(context.Background(), "r1", "", 10, 4, []string{"m8azn.xlarge"})); got["us-east-1"] != 2 || got["us-east-2"] != 2 {
		t.Fatalf("an ask of 10 with room for 4 at 1:1 started %v, want 2 and 2", got)
	}
	if got := sf.onDemand(context.Background(), "r2", "", 10, 0, []string{"m8azn.xlarge"}); len(got) != 0 {
		t.Fatalf("an ask with no room started %d", len(got))
	}
	sf = odSet(t, "superci-4cpu", 1, 1, true, roomy, map[string]int{})
	if got := inRegion(sf.onDemand(context.Background(), "r3", "", 10, 4, []string{"m8azn.xlarge"})); got["us-east-1"] != 4 {
		t.Fatalf("an ask of 10 with room for 4 and us-east-2 out started %v, want all 4 in us-east-1", got)
	}
}

// A weight change reaches the next launches without a restart: Fleet.SetWeights is what the config reload calls.
func TestAWeightChangeAppliesToTheNextLaunches(t *testing.T) {
	sf := odSet(t, "superci-8cpu", 1, 1, true, odRoomy("superci-8cpu"), odRoomy("superci-8cpu"))
	if got := inRegion(sf.Launch(context.Background(), "a", 10, 10)); got["us-east-1"] != 5 {
		t.Fatalf("at 1:1, 10 machines started as %v", got)
	}
	sf.fleet.SetWeights(map[string]int{"us-east-1": 0, "us-east-2": 1, "us-west-2": 5})
	if got := inRegion(sf.Launch(context.Background(), "b", 10, 10)); got["us-east-2"] != 10 {
		t.Fatalf("after us-east-1 went to 0, 10 machines started as %v, want all in us-east-2", got)
	}
	sf.fleet.SetWeights(map[string]int{"us-east-1": 1})
	if r := sf.fleet.regions; r[0].Weight != 1 || r[1].Weight != 1 {
		t.Fatalf("weights %d and %d after naming only us-east-1", r[0].Weight, r[1].Weight)
	}
}

// Spot and the hibernated pool's refills are what the weights moved before, and they still split as they did: floors, the
// last region the rest, and a region's shortfall asked of the other.
func TestSpotStillSplitsByTheWeightsWithOrWithoutTheSwitch(t *testing.T) {
	for _, on := range []bool{false, true} {
		spot := map[string]int{"c8a.4xlarge/spot": 1000}
		sf := odSet(t, "superci-16cpu", 2, 1, on, spot, maps(spot))
		got := inRegion(sf.Launch(context.Background(), "s1", 9, 0))
		if got["us-east-1"] != 6 || got["us-east-2"] != 3 {
			t.Fatalf("switch %v: 9 spot machines at 2:1 started as %v, want 6 and 3", on, got)
		}
		// floors: one machine goes to the last region, which is what splitCarry exists to avoid on demand
		if got := inRegion(sf.Launch(context.Background(), "s2", 1, 0)); got["us-east-2"] != 1 {
			t.Fatalf("switch %v: 1 spot machine at 2:1 started as %v, want it in us-east-2 as the floors leave it", on, got)
		}
		sf = odSet(t, "superci-16cpu", 2, 1, on, spot, map[string]int{})
		if got := inRegion(sf.Launch(context.Background(), "s3", 9, 0)); got["us-east-2"] != 0 || got["us-east-1"] != 9 {
			t.Fatalf("switch %v: with us-east-2 out of spot, 9 started as %v, want all 9 in us-east-1", on, got)
		}
	}
}

// refillFleet is superci-8cpu's two regions, each with a hibernated template for its type, every zone offering both.
func refillFleet(t *testing.T, w1, w2 int, on bool, east, west map[string]int) *SetFleet {
	t.Helper()
	sf := odSet(t, "superci-8cpu", w1, w2, on, east, west)
	for name, sr := range sf.regions {
		sr.hib = map[string]hibTemplate{"m8azn.3xlarge": {template: "lt-hib-" + name, version: "1", rootGB: 100}, "m8a.2xlarge": {template: "lt-hib-" + name, version: "1", rootGB: 100}}
	}
	for _, r := range sf.fleet.regions {
		r.subnets = map[string]string{r.Name + "a": "subnet-" + r.Name}
	}
	return sf
}

func TestRefillsStillSplitByTheWeightsWithOrWithoutTheSwitch(t *testing.T) {
	for _, on := range []bool{false, true} {
		room := map[string]int{"m8azn.3xlarge/on-demand": 1000, "m8a.2xlarge/on-demand": 1000}
		sf := refillFleet(t, 2, 1, on, room, maps(room))
		got := inRegion(sf.LaunchBack(context.Background(), "b1", 9))
		if got["us-east-1"] != 6 || got["us-east-2"] != 3 {
			t.Fatalf("switch %v: a refill of 9 at 2:1 started as %v, want 6 and 3", on, got)
		}
		// a region with no capacity: its part is asked of the other
		sf = refillFleet(t, 2, 1, on, room, map[string]int{})
		if got := inRegion(sf.LaunchBack(context.Background(), "b2", 9)); got["us-east-1"] != 9 {
			t.Fatalf("switch %v: a refill with us-east-2 out of capacity started as %v, want all 9 in us-east-1", on, got)
		}
		// the spread refill: a cooled pool takes none, and its region's part goes to the other
		sf = refillFleet(t, 1, 1, on, room, maps(room))
		sf.spec.Hibernated, sf.spec.HibernatedTypes = 120, []string{"m8azn.3xlarge", "m8a.2xlarge"}
		cooled := map[string]bool{iceKey("us-east-1", "us-east-1a", "m8azn.3xlarge"): true, iceKey("us-east-1", "us-east-1a", "m8a.2xlarge"): true}
		spread, _ := sf.LaunchBackSpread(context.Background(), "b3", 10, nil, cooled)
		if r := inRegion(spread); r["us-east-1"] != 0 || r["us-east-2"] != 10 {
			t.Fatalf("switch %v: a spread refill of 10 at 1:1 with every us-east-1 pool cooled started as %v, want all 10 in us-east-2", on, r)
		}
	}
}

// The config: on_demand_weights is off unless the override says so, and a region may have a weight of 0 as long as another
// has more: it is then kept, and asked only for a shortfall.
func overrideConfig(t *testing.T, body string) (Config, error) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "config.json")
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return LoadConfig(path)
}

func TestTheConfigTakesOnDemandWeightsAndAWeightOfZero(t *testing.T) {
	for _, body := range []string{`{"on_demand_weights": true}`, `{"on_demand_weights": false}`, `{"regions": {"us-east-1": 0}}`, `{"regions": {"us-east-1": 0, "us-east-2": 5}, "on_demand_weights": true}`} {
		if _, err := overrideConfig(t, body); err != nil {
			t.Fatalf("%s: %v", body, err)
		}
	}
	// A weight in the override replaces that region's alone: the other keeps the built-in one.
	c, err := overrideConfig(t, `{"regions": {"us-east-1": 0}}`)
	if err != nil || c.Regions["us-east-1"] != 0 || c.Regions["us-east-2"] != 1 || len(c.Regions) != 2 {
		t.Fatalf("regions %v, err %v, want us-east-1 at 0 and us-east-2 at its built-in 1", c.Regions, err)
	}
	for body, want := range map[string]string{
		`{"regions": {"us-east-1": 0, "us-east-2": 0}}`: "weight above 0",
		`{"regions": {"us-east-1": -1}}`:                "0 or more",
	} {
		if _, err := overrideConfig(t, body); err == nil || !strings.Contains(err.Error(), want) {
			t.Fatalf("%s: err %v, want one naming %q", body, err, want)
		}
	}
}

// The listener's config reload sets the weights and the switch on the fleet, so neither needs a restart, and a reload that
// names neither leaves what ran.
func TestTheConfigReloadAppliesWeightsAndTheSwitch(t *testing.T) {
	base, err := LoadConfig("")
	if err != nil {
		t.Fatal(err)
	}
	sf := odSet(t, "superci-8cpu", 2, 1, false, odRoomy("superci-8cpu"), odRoomy("superci-8cpu"))
	path := filepath.Join(t.TempDir(), "config.json")
	now := time.Now()
	l := &Listener{path: path, cfg: base, pins: map[string]int{}, fleet: sf.fleet, budget: NewBudget(base.Registration, now), spend: NewSpend(base.DailyUSD, base.MonthlyUSD, base.Sets(), now)}
	reloads := 0
	reload := func(body string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		reloads++
		mod := now.Add(time.Duration(reloads) * time.Hour) // each write a distinct mtime, as watchConfig sees a change
		if err := os.Chtimes(path, mod, mod); err != nil {
			t.Fatal(err)
		}
		l.watchConfig()
	}
	reload(`{"on_demand_weights": true, "regions": {"us-east-1": 0}}`)
	if got := inRegion(launchStream(t, sf, []int{1, 2, 3}, 10)); got["us-east-2"] != 60 {
		t.Fatalf("after the reload set us-east-1 to 0 with the switch on: %v, want all 60 in us-east-2", got)
	}
	reload(`{}`)
	if got := inRegion(launchStream(t, sf, []int{1, 2, 3}, 10)); got["us-east-1"] != 60 {
		t.Fatalf("after a reload that names neither, back at the built-in 2:1 with the switch off: %v, want all 60 in us-east-1", got)
	}
}
