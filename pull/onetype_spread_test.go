package main

import (
	"context"
	"slices"
	"testing"
)

// #108: superci-4cpu's reserve keeps one hibernated type, spread over the zones. When that type has no capacity in a zone
// (Nov 28: m8azn.xlarge in us-east-1a), the refill must still reach its target from the other zones of the same type, and
// cool only the zone EC2 refused, so the reserve does not stall below need for want of a second type.
func TestASingleHibernatedTypeRefillsFromTheOtherZonesWhenOneHasNoCapacity(t *testing.T) {
	z := &zones{left: plenty(), ice: map[string]bool{"subnet-us-east-1a": true}}
	sf := hibFleet(t, z)
	sf.spec.HibernatedTypes = []string{"m8azn.3xlarge"} // the fleet's first type alone, as 4cpu's m8azn.xlarge
	got, cooled := sf.LaunchBackSpread(context.Background(), "r-hib-one", 12, nil, nil)
	if len(got) != 12 {
		t.Fatalf("started %d of 12 with us-east-1a out of capacity, want all 12 from us-east-1b and us-east-1c", len(got))
	}
	for _, m := range got {
		if m.Type != "m8azn.3xlarge" || m.AZ == "us-east-1a" {
			t.Fatalf("machine %s in %s: want the one hibernated type, and none from the zone with no capacity", m.Type, m.AZ)
		}
	}
	byAZ := map[string]int{}
	for _, m := range got {
		byAZ[m.AZ]++
	}
	if byAZ["us-east-1b"] != 6 || byAZ["us-east-1c"] != 6 {
		t.Fatalf("by zone %v, want the 12 spread 6/6 over the two zones with capacity", byAZ)
	}
	if !slices.Equal(cooled, []string{iceKey("us-east-1", "us-east-1a", "m8azn.3xlarge")}) {
		t.Fatalf("cooled %v, want only us-east-1a's pool of the type", cooled)
	}
	// The next refill skips the cooled pool and still fills from the others.
	got, _ = hibFleet(t, &zones{left: plenty()}).withTypes("m8azn.3xlarge").LaunchBackSpread(context.Background(), "r-hib-one-2", 6, nil,
		map[string]bool{iceKey("us-east-1", "us-east-1a", "m8azn.3xlarge"): true})
	if len(got) != 6 || slices.ContainsFunc(got, func(m *Machine) bool { return m.AZ == "us-east-1a" }) {
		t.Fatalf("next refill got %d, %v: want 6, none in the cooled zone", len(got), azList(got))
	}
}

func (sf *SetFleet) withTypes(types ...string) *SetFleet {
	sf.spec.HibernatedTypes = types
	return sf
}
