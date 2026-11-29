package main

import (
	"context"
	"testing"
)

// quotaClass groups types by the quota bucket their family counts against; the codes are the quota's own, not capacity's.
func TestQuotaClassesAndCodes(t *testing.T) {
	for typ, want := range map[string]string{"m8azn.3xlarge": "standard", "m8a.2xlarge": "standard", "r8a.2xlarge": "standard", "c7i.xlarge": "standard",
		"im4gn.large": "standard", "inf2.xlarge": "inf", "g5.xlarge": "g", "vt1.3xlarge": "g", "p5.48xlarge": "p", "u-6tb1.56xlarge": "u", "hpc7g.4xlarge": "hpc"} {
		if got := quotaClass(typ); got != want {
			t.Errorf("quotaClass(%s) = %q, want %q", typ, got, want)
		}
	}
	for _, code := range []string{"VcpuLimitExceeded", "InstanceLimitExceeded", "MaxSpotInstanceCountExceeded"} {
		if !quotaCode(code) || capacityCode(code) {
			t.Errorf("%s: quota %v capacity %v, want a quota code and not a capacity one", code, quotaCode(code), capacityCode(code))
		}
	}
	if quotaCode("InsufficientInstanceCapacity") || quotaCode("RequestLimitExceeded") || quotaShort(context.DeadlineExceeded) {
		t.Error("a capacity code, a throttle or a deadline read as the quota")
	}
}
