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

// Nov 27, 18:42-18:48Z, the busiest ten minutes of runs found that week (1,594 runs created from 18:40). No 2 vCPU job runs on
// superci yet, so its hand-offs are Blacksmith's: the start minute of every 2 vCPU job of the 537 runs created in those six
// minutes (GitHub's job listing, skipped jobs left out; v4/dispatch2cpu/wave). They started 73, 221, 317, 202, 275, 115 and 132
// a minute from 18:42, against at most 70 running at once: the jobs are seconds long, but each takes one machine. At the 4cpu
// wave's measured refill lag (ready.py's WAVE_LAG) the most draws out of the reserve at once were 987 (18:46Z). That is a floor:
// the jobs of runs created before 18:42 that started in the window are not in it.
//   - The reserve is that peak and one sleeper more, with 14% to spare as superci-4cpu's is; 1,130 is its round number.
//   - A sleeper is an m8a.large's 8 GiB and the size's 40 GB at 250 MiB/s and 3,000 IOPS (its jobs' own disk, so a resumed job runs
//     on the root it would have had): about 0.012 USD an hour, and the reserve stays within 400 USD a day asleep.
func TestTheRoutedTwoCPUReserveOutlastsARefillOfTheNov27Wave(t *testing.T) {
	const (
		peakOut      = 987 // the most sleepers out of the reserve at once, Nov 27 18:46Z, at the refill lag of the Nov 28 wave
		margin       = 1.14
		memoryMiB    = 8 * 1024 // m8a.large
		maxUSDPerDay = 400.0
	)
	c, err := LoadConfig("deploy/override.routed.json")
	if err != nil {
		t.Fatal(err)
	}
	i := slices.IndexFunc(c.Sets(), func(s SetSpec) bool { return s.Name == "superci-2cpu" })
	if i < 0 {
		t.Fatal("no superci-2cpu in deploy/override.routed.json")
	}
	spec := c.Sets()[i]
	if !spec.Dispatch {
		t.Fatal("superci-2cpu is not a dispatch set in deploy/override.routed.json: only a dispatch set keeps a reserve")
	}
	want := int(math.Ceil((peakOut + 1) * margin))
	if spec.Hibernated < want {
		t.Errorf("superci-2cpu hibernated %d, want at least %d: the most sleepers out at once while their refills boot and hibernate (%d) and one more, with %.0f%% to spare", spec.Hibernated, want, peakOut, (margin-1)*100)
	}
	if spec.HibMBps != 250 {
		t.Errorf("superci-2cpu hibernated_mbps %d, want 250: its jobs run on 250 MiB/s, and a resumed job runs on the reserve's root", spec.HibMBps)
	}
	usd := float64(spec.Hibernated) * hibVolumePerHour(spec, hibRootGB(memoryMiB, spec.DiskGB)) * 24
	if usd > maxUSDPerDay {
		t.Errorf("superci-2cpu hibernated %d costs %.0f USD a day asleep, over %.0f: an extra sleeper is EBS only, but the reserve is sized to one wave, not more", spec.Hibernated, usd, maxUSDPerDay)
	}
	t.Logf("superci-2cpu: %d sleepers, %.0f USD a day asleep", spec.Hibernated, usd)
}
