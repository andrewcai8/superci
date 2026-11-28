package main

import (
	"math"
	"testing"
	"time"

	"github.com/actions/scaleset"
)

// What a machine of superci-8cpu costs an hour besides its instance: its 80 GiB root at the default 250 MiB/s and 3,000 IOPS, and its address.
const od8cpuExtras = 80*gp3PerGBHour + 125*gp3PerMBpsHour + ipv4PerHour

func sameUSD(a, b float64) bool { return math.Abs(a-b) < 1e-9 }

func spec8cpu() SetSpec { return SetSpec{Name: "superci-8cpu", CPU: 8, DiskGB: 80} }

// A machine is priced at its own type's on-demand list price, not at one rate for every type (under the flat $0.155 a vCPU
// an m8a.2xlarge, $0.48688, was priced as an m8azn.3xlarge, $1.23876).
func TestAnOnDemandMachineAccruesItsTypesListPriceAndItsVolume(t *testing.T) {
	sp := NewSpend(0, 0, []SetSpec{spec8cpu()}, t0)
	ms := []Machine{{Set: "superci-8cpu", Type: "m8a.2xlarge", Lifecycle: "on-demand"}}
	for i := 1; i <= 12; i++ { // an hour in five-minute steps
		sp.Accrue(t0.Add(time.Duration(i)*5*time.Minute), ms)
	}
	want := 0.48688 + od8cpuExtras
	if !sameUSD(sp.PerHour, want) || !sameUSD(sp.DayUSD, want) {
		t.Fatalf("m8a.2xlarge: %.5f an hour and %.5f after an hour, want %.5f for both", sp.PerHour, sp.DayUSD, want)
	}
}

func TestAnM8aznThreeXLargeStillCostsWhatItDid(t *testing.T) {
	sp := NewSpend(0, 0, []SetSpec{spec8cpu()}, t0)
	got := sp.Price(Machine{Set: "superci-8cpu", Type: "m8azn.3xlarge", Lifecycle: "on-demand"})
	if want := 1.23876 + od8cpuExtras; !sameUSD(got, want) {
		t.Fatalf("m8azn.3xlarge costs %.5f an hour, want %.5f", got, want)
	}
	if flat := onDemandPerVCPUHour*8 + od8cpuExtras; math.Abs(got-flat) > 0.01 {
		t.Fatalf("m8azn.3xlarge costs %.5f an hour, the flat rate's %.5f within a cent", got, flat)
	}
}

// A hibernated pool's machine awake costs its instance too, at its type's price; asleep it costs its root alone.
func TestAnAwakeHibernatedMachineCostsItsTypesPrice(t *testing.T) {
	sp := NewSpend(0, 0, []SetSpec{spec8cpu()}, t0)
	vol := hibVolumePerHour(spec8cpu(), 128)
	awake := sp.Price(Machine{Set: "superci-8cpu", Type: "m8a.2xlarge", Hib: true, RootGB: 128, Lifecycle: "on-demand"})
	if want := 0.48688 + vol + ipv4PerHour; !sameUSD(awake, want) {
		t.Fatalf("awake %.5f an hour, want %.5f", awake, want)
	}
	if asleep := sp.Price(Machine{Set: "superci-8cpu", Type: "m8a.2xlarge", Hib: true, RootGB: 128, Parked: true, Lifecycle: "on-demand"}); !sameUSD(asleep, vol) {
		t.Fatalf("asleep %.5f an hour, want its root's %.5f", asleep, vol)
	}
}

// A type the table lacks costs the per-vCPU rate for its vCPUs, and the listener says so once for the type, however many machines of it run.
func TestAnUnlistedTypeFallsBackToThePerVCPURateAndLogsOnce(t *testing.T) {
	sp := NewSpend(0, 0, []SetSpec{spec8cpu(), {Name: "superci-4cpu", CPU: 4, DiskGB: 60}}, t0)
	var prices []float64
	lines := capture(t, func() {
		for range 5 {
			prices = append(prices, sp.Price(Machine{Set: "superci-8cpu", Type: "z9x.2xlarge", Lifecycle: "on-demand"}))
		}
		sp.Price(Machine{Set: "superci-4cpu", Type: "z9x.xlarge", Lifecycle: "on-demand"})
		sp.Price(Machine{Set: "superci-8cpu", Lifecycle: "on-demand"}) // not yet listed: no type, no line
	})
	for _, got := range prices {
		if want := 8*onDemandPerVCPUHour + od8cpuExtras; !sameUSD(got, want) {
			t.Fatalf("z9x.2xlarge costs %.5f an hour, want 8 vCPUs at %.3f plus extras: %.5f", got, onDemandPerVCPUHour, want)
		}
	}
	if got, want := sp.Price(Machine{Set: "superci-4cpu", Type: "z9x.xlarge", Lifecycle: "on-demand"}), 4*onDemandPerVCPUHour+60*gp3PerGBHour+volumeExtraPerHour(SetSpec{})+ipv4PerHour; !sameUSD(got, want) {
		t.Fatalf("z9x.xlarge in a 4-vCPU set costs %.5f an hour, want its set's 4 vCPUs: %.5f", got, want)
	}
	if len(lines) != 2 || lines[0]["type"] != "z9x.2xlarge" || lines[1]["type"] != "z9x.xlarge" {
		t.Fatalf("log lines %v, want one for each of the two unlisted types", lines)
	}
}

// A spot machine with a spot price costs it, as before; one with none yet is estimated at its type's list price, the most it can cost.
func TestASpotMachineIsPricedAsBefore(t *testing.T) {
	sp := NewSpend(0, 0, []SetSpec{spec8cpu()}, t0)
	sp.SetPrices(map[string]float64{"us-east-1a/m8a.2xlarge": 0.17})
	spot := Machine{Set: "superci-8cpu", Type: "m8a.2xlarge", AZ: "us-east-1a", Lifecycle: "spot"}
	if got, want := sp.Price(spot), 0.17+od8cpuExtras; !sameUSD(got, want) {
		t.Fatalf("spot costs %.5f an hour, want its spot price's %.5f", got, want)
	}
	other := spot
	other.AZ = "us-east-1b" // no price for this zone yet
	if got, want := sp.Price(other), 0.48688+od8cpuExtras; !sameUSD(got, want) {
		t.Fatalf("an unpriced spot machine costs %.5f an hour, want its type's list price: %.5f", got, want)
	}
}

// The job's record is priced by the same estimate: usd over the machine's life, busy_usd over the job's wall.
func TestAJobRecordOnAnM8a2xlargeUsesItsTypesPrice(t *testing.T) {
	sp := NewSpend(0, 0, []SetSpec{spec8cpu()}, t0)
	m := &Machine{Set: "superci-8cpu", Type: "m8a.2xlarge", Lifecycle: "on-demand", Launched: t0}
	start, finish := t0.Add(30*time.Minute), t0.Add(90*time.Minute)
	base := jobBase("guid-1", t0.Add(10*time.Minute))
	base.RunnerAssignTime = start
	done := scaleset.JobCompleted{Result: "Succeeded", RunnerName: "superci-8cpu-i-0abc", JobMessageBase: scaleset.JobMessageBase{JobID: "guid-1", FinishTime: finish}}
	r := newJobRecord("superci-8cpu", &done, m, sp.Price, began{queued: base.QueueTime, started: start})
	perHour := 0.48688 + od8cpuExtras
	if !sameUSD(r.USD, perHour*1.5) || !sameUSD(r.BusyUSD, perHour*1.0) {
		t.Fatalf("usd %.5f and busy_usd %.5f, want %.5f for 1.5 h on the machine and %.5f for the 1 h job", r.USD, r.BusyUSD, perHour*1.5, perHour)
	}
}

// 100 m8a.2xlarge machines running all day reach a $400 cap at the real spend of about $400, after what it really costs
// (about 7.9 h), not after the 2.5x faster the flat rate's $1.24 an hour made it; and the hard stop is 110% of it.
func TestADayOfM8aMachinesReachesTheCapAtItsRealSpend(t *testing.T) {
	const capUSD, n = 400.0, 100
	sp := NewSpend(capUSD, 0, []SetSpec{spec8cpu()}, t0)
	ms := make([]Machine, n)
	for i := range ms {
		ms[i] = Machine{Set: "superci-8cpu", Type: "m8a.2xlarge", Lifecycle: "on-demand"}
	}
	perHour := n * (0.48688 + od8cpuExtras)
	var overAt, stoppedAt time.Duration
	for step := 1; step <= 24*12; step++ {
		now := t0.Add(time.Duration(step) * 5 * time.Minute)
		sp.Accrue(now, ms)
		if overAt == 0 && sp.Over() {
			overAt = now.Sub(t0)
			if sp.DayUSD < capUSD || sp.DayUSD > capUSD+perHour/12 {
				t.Fatalf("over the cap with %.2f spent, want %.0f to %.2f (one step past)", sp.DayUSD, capUSD, capUSD+perHour/12)
			}
		}
		if stoppedAt == 0 && sp.Stopped() {
			stoppedAt = now.Sub(t0)
		}
	}
	if want := time.Duration(capUSD / perHour * float64(time.Hour)); overAt < want || overAt > want+5*time.Minute {
		t.Fatalf("over the cap after %s, want %s (within a step): $%.2f an hour", overAt, want, perHour)
	}
	if want := time.Duration(1.1 * capUSD / perHour * float64(time.Hour)); stoppedAt < want || stoppedAt > want+5*time.Minute {
		t.Fatalf("stopped after %s, want %s at 110%% of the cap", stoppedAt, want)
	}
}

// Every type a set launches (the built-in sizes and the deploy override's) has a list price, so no machine of the sets as configured is estimated by the fallback.
func TestEveryTypeAConfiguredSetLaunchesHasAListPrice(t *testing.T) {
	for _, path := range []string{"", "deploy/override.json"} {
		c, err := LoadConfig(path)
		if err != nil {
			t.Fatal(err)
		}
		for _, spec := range c.Sets() {
			for _, typ := range spec.Types {
				p, ok := onDemandListPrice[typ]
				if !ok {
					t.Errorf("%s (%q): type %s has no on-demand list price in prices.go", spec.Name, path, typ)
				}
				if ok && (p <= 0 || p > onDemandPerVCPUHour*float64(spec.CPU)*1.01) {
					t.Errorf("%s: %s lists at %.5f an hour, over the per-vCPU rate's %.5f for its %d vCPUs", spec.Name, typ, p, onDemandPerVCPUHour*float64(spec.CPU), spec.CPU)
				}
			}
		}
	}
}
