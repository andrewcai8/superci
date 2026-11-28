package main

import (
	"slices"
	"testing"
)

// Nov 28, the burst after #104's release. EC2 refused superci-8cpu resumes for capacity in every zone its m8azn.3xlarge
// sleepers were in: 38 in the 10 minutes to 20:30Z, with the cooled pools in us-east-1b, us-east-1c and us-east-2b. The
// queue's p90 reached 33 s. superci-4cpu's m8azn.xlarge reserve did the same at 21:00Z (10 refused, 29 legs on cold
// launches, p90 34 s). The shortage was each type's, not a zone's, so the shipped reserves keep their sizes' two lead
// types:
//   - Draw takes the first type's sleepers first, and the second's only when the first's pools are cooled or empty.
//   - The refill places each machine in the (type, zone) pool holding the fewest.
//   - superci-4cpu's r8a.xlarge, the memory-optimized last resort, stays out of the reserve and in the cold-launch order.
func TestTheShippedReservesSpreadOverTheirSizesLeadTypes(t *testing.T) {
	c, err := LoadConfig("deploy/override.json")
	if err != nil {
		t.Fatal(err)
	}
	for set, want := range map[string][]string{
		"superci-8cpu": {"m8azn.3xlarge", "m8a.2xlarge"},
		"superci-4cpu": {"m8azn.xlarge", "m8a.xlarge"},
	} {
		i := slices.IndexFunc(c.Sets(), func(s SetSpec) bool { return s.Name == set })
		if i < 0 {
			t.Fatalf("no %s in deploy/override.json", set)
		}
		spec := c.Sets()[i]
		if !slices.Equal(spec.HibernatedTypes, want) {
			t.Errorf("%s hibernated_types %v, want %v: the reserve on the size's lead types, in its order", set, spec.HibernatedTypes, want)
		}
		if len(spec.Types) < len(want) || !slices.Equal(spec.Types[:len(want)], want) || spec.Hibernated == 0 {
			t.Errorf("%s types %v hibernated %d: hibernated_types must be the size's own lead types in its order, with a pool kept", set, spec.Types, spec.Hibernated)
		}
	}
}
