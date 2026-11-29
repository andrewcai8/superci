package main

import (
	"math"
	"slices"
	"testing"
)

// Nov 28, the wave at 22:55-23:10Z. superci-4cpu's reserve of 180 went to 0 asleep (143 parking, 37 back-booting), 31 jobs
// waited, and the queue's p90 reached 16-17 s. A drawn sleeper is replaced at once, but the replacement is asleep only after
// it boots, EC2's not-ready-to-hibernate window (about +121 to +154 s after its launch) and the hibernation: 3.2 minutes at
// the median of the day's half hours, and in the wave 5 at the median and 7 at the p90 of the machines it launched (they
// were taken in bursts, each a retry of the not-ready ladder; v4/reserve4/PROOF.md). So the reserve keeps a sleeper asleep
// for the next job only while the draws of one refill fit in it. Draws are the hand-offs a minute (DispatchHandoffs), each
// out of the reserve until its replacement sleeps after that lag: the most out at once were 261 (22Z), against 180.
//   - The reserve is that peak and one sleeper more, with 14% for a wave two days of data did not see; 300 is its round number.
//   - A sleeper costs its root only (memory plus disk_gb at 1,000 MiB/s and 4,000 IOPS, spend.go): the reserve's own EBS bill
//     at the size's rates stays within 500 USD a day, so a mistyped count is caught here and not on the bill.
//   - #102's autoscale does not size it: it takes one minute's burst of hand-offs (105 at the wave's hour), not a refill's
//     several minutes, and it is capped by this key.
//
// It reads the routed config (deploy/override.routed.json): the shipped override keeps no reserve while nothing routes to superci
// (shipped_routing_test.go), and the size a re-route needs must stay pinned all the same.
func TestTheRoutedFourCPUReserveOutlastsARefillOfTheNov28Wave(t *testing.T) {
	const (
		peakOut      = 261 // the most sleepers out of the reserve at once, Nov 28 (hour 22Z), at the wave's measured refill lag
		margin       = 1.14
		memoryMiB    = 16 * 1024 // m8azn.xlarge and m8a.xlarge
		maxUSDPerDay = 500.0
	)
	c, err := LoadConfig("deploy/override.routed.json")
	if err != nil {
		t.Fatal(err)
	}
	i := slices.IndexFunc(c.Sets(), func(s SetSpec) bool { return s.Name == "superci-4cpu" })
	if i < 0 {
		t.Fatal("no superci-4cpu in deploy/override.routed.json")
	}
	spec := c.Sets()[i]
	want := int(math.Ceil((peakOut + 1) * margin))
	if spec.Hibernated < want {
		t.Errorf("superci-4cpu hibernated %d, want at least %d: the most sleepers out at once while their refills boot and hibernate (%d) and one more, with %.0f%% to spare", spec.Hibernated, want, peakOut, (margin-1)*100)
	}
	usd := float64(spec.Hibernated) * hibVolumePerHour(spec, hibRootGB(memoryMiB, spec.DiskGB)) * 24
	if usd > maxUSDPerDay {
		t.Errorf("superci-4cpu hibernated %d costs %.0f USD a day asleep, over %.0f: an extra sleeper is EBS only, but the reserve is sized to one wave, not more", spec.Hibernated, usd, maxUSDPerDay)
	}
}
