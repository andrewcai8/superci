package main

import (
	"context"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	"github.com/aws/smithy-go"
)

// refusing is CreateFleet that refuses every ask of one type with code, either as the call's error or as the fleet's own
// error for what it did not start; every other type is z's.
type refusing struct {
	z         *zones
	typ, code string
	asError   bool
}

func (f *refusing) CreateFleet(ctx context.Context, in *ec2.CreateFleetInput, opts ...func(*ec2.Options)) (*ec2.CreateFleetOutput, error) {
	if string(in.LaunchTemplateConfigs[0].Overrides[0].InstanceType) == f.typ {
		if f.asError {
			return nil, &smithy.GenericAPIError{Code: f.code, Message: "refused"}
		}
		return &ec2.CreateFleetOutput{Errors: []ec2types.CreateFleetError{{ErrorCode: aws.String(f.code)}}}, nil
	}
	return f.z.CreateFleet(ctx, in, opts...)
}

// Review round 1 of #104: the spread refill cooled every pool of a type on any shortfall, so a permission, template or
// throttle error kept Draw off that type's sleepers for 10 minutes, and its jobs took cold launches. Only a capacity code
// in an answered CreateFleet cools a pool; either way the other type takes the refill.
func TestOnlyACapacityShortfallCoolsASpreadPool(t *testing.T) {
	for _, tc := range []struct {
		code           string
		asError, cools bool
	}{
		{"UnauthorizedOperation", true, false},
		{"InvalidLaunchTemplateId.NotFound", false, false},
		{"InsufficientInstanceCapacity", false, true},
	} {
		sf := spreadFleet(t, &zones{left: plenty()})
		sf.fleet.regions[0].fleets = &refusing{z: &zones{left: plenty()}, typ: "m8azn.3xlarge", code: tc.code, asError: tc.asError}
		got, cooled := sf.LaunchBackSpread(context.Background(), "r-hib-fix", 12, nil, nil)
		if slices.ContainsFunc(got, func(m *Machine) bool { return m.Type == "m8azn.3xlarge" }) || len(got) == 0 {
			t.Fatalf("%s: got %v, want only m8a.2xlarge machines", tc.code, azList(got))
		}
		m8azn := 0
		for _, k := range cooled {
			if strings.HasSuffix(k, "/m8azn.3xlarge") {
				m8azn++
			}
		}
		if tc.cools && m8azn != 3 || !tc.cools && len(cooled) != 0 {
			t.Fatalf("%s (as the call's error %v): cooled %v, want %s", tc.code, tc.asError, cooled, map[bool]string{true: "m8azn.3xlarge's three pools", false: "none"}[tc.cools])
		}
	}
}

// Review round 1 of #104: POST /override?set=X&draw=off named no pool, and the override deleted X's pin. The revert is
// "keep the pins, turn draws off", so a draw-only call must leave the pin; a pool with it still sets one, and a call that
// names neither still clears it, as before.
func TestADrawOnlyOverrideKeepsTheSetsPin(t *testing.T) {
	st := drawSet(time.Now())
	l := &Listener{pins: map[string]int{"superci-4cpu": 60}, dsets: []*DispatchSet{st}}
	l.cfg, _ = LoadConfig("")
	off, on := false, true
	l.override("superci-4cpu", -1, -1, &off)
	if p, ok := l.pins["superci-4cpu"]; !ok || p != 60 {
		t.Fatalf("draw=off left pins %v, want superci-4cpu still pinned at 60", l.pins)
	}
	l.override("", -1, -1, &on)
	if l.pins["superci-4cpu"] != 60 {
		t.Fatalf("draw=on for every set left pins %v, want 60 kept", l.pins)
	}
	l.override("superci-4cpu", 40, -1, &off)
	if l.pins["superci-4cpu"] != 40 {
		t.Fatalf("pool=40 with draw=off left pins %v, want 40", l.pins)
	}
	l.override("superci-4cpu", -1, -1, nil)
	if _, ok := l.pins["superci-4cpu"]; ok {
		t.Fatalf("a bare override left pins %v, want the pin cleared as before", l.pins)
	}
}
