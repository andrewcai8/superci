package main

import (
	"slices"
	"testing"
)

// Nov 28, the burst after #104's release. EC2 refused superci-8cpu resumes for capacity in every zone its m8azn.3xlarge
// sleepers were in: 38 in the 10 minutes to 20:30Z, with the cooled pools in us-east-1b, us-east-1c and us-east-2b. The
// queue's p90 reached 33 s. superci-4cpu's m8azn.xlarge reserve did the same at 21:00Z (10 refused, 29 legs on cold
// launches, p90 34 s). The shortage was each type's, not a zone's, so superci-8cpu's shipped reserve keeps its size's two
// lead types:
//   - Draw takes the first type's sleepers first, and the second's only when the first's pools are cooled or empty.
//   - The refill places each machine in the (type, zone) pool holding the fewest.
//
// superci-4cpu's reserve keeps m8azn.xlarge alone, spread over the zones (#108). Resumed m8a.xlarge ran 1.19x Blacksmith
// 4vcpu's wall on Nov 28 against pool m8azn.xlarge's 0.96x, so m8a.xlarge, and r8a.xlarge after it, stay in its types as the
// cold-launch fallback only.
//
// superci-2cpu's reserve keeps m8a.large alone, spread over the zones: r8a.large (the same CPU, 16 GiB, 31% dearer, a 56 GB root
// asleep) stays in its types as the cold-launch fallback only.
//
// superci-8cpu is the exception while its instance-type trial runs (TestTheShippedSuperci8cpuIsTheInstanceTypeTrial): its types are
// m8a.2xlarge alone, so it has no second type to spread over, and hibernated_types (which may name only the size's own types) is unset,
// which is the size's types in order: the reserve is m8a.2xlarge's. The trial's verdict brings the spread back or keeps the type.
// It reads the routed config (deploy/override.routed.json), the reserve a re-route restores (shipped_routing_test.go).
func TestTheRoutedReservesSpreadOverTheirSizesLeadTypes(t *testing.T) {
	c, err := LoadConfig("deploy/override.routed.json")
	if err != nil {
		t.Fatal(err)
	}
	for set, want := range map[string][]string{
		"superci-8cpu": nil, // the trial: m8a.2xlarge alone, no hibernated_types
		"superci-4cpu": {"m8azn.xlarge"},
		"superci-2cpu": {"m8a.large"},
	} {
		i := slices.IndexFunc(c.Sets(), func(s SetSpec) bool { return s.Name == set })
		if i < 0 {
			t.Fatalf("no %s in deploy/override.routed.json", set)
		}
		spec := c.Sets()[i]
		if !slices.Equal(spec.HibernatedTypes, want) {
			t.Errorf("%s hibernated_types %v, want %v: the reserve on the size's lead types, in its order", set, spec.HibernatedTypes, want)
		}
		if want == nil {
			if !slices.Equal(spec.Types, []string{"m8a.2xlarge"}) || spec.Hibernated == 0 {
				t.Errorf("%s types %v hibernated %d: the trial's reserve is m8a.2xlarge alone, with a pool kept", set, spec.Types, spec.Hibernated)
			}
			continue
		}
		if len(spec.Types) < len(want) || !slices.Equal(spec.Types[:len(want)], want) || spec.Hibernated == 0 {
			t.Errorf("%s types %v hibernated %d: hibernated_types must be the size's own lead types in its order, with a pool kept", set, spec.Types, spec.Hibernated)
		}
	}
}
