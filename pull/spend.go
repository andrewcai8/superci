package main

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"sync"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ssm"
	ssmtypes "github.com/aws/aws-sdk-go-v2/service/ssm/types"
)

// Spend is what the machines have cost today and this month (UTC), accrued every reconcile from each running
// machine's price: its pool's spot price, or for on-demand (and a spot machine not yet priced) its instance type's
// on-demand list price (prices.go), plus its gp3 volume and its public IPv4 address. Data transfer out is not counted. It is an estimate made to cap the
// bill, not the bill. It survives a restart in an SSM
// parameter. At either cap the listener launches nothing and keeps no pool, so the bill stops growing once the
// running jobs end.
type Spend struct {
	mu          sync.Mutex
	DailyCap    float64 `json:"-"`
	MonthlyCap  float64 `json:"-"`
	Day         string  `json:"day"`
	Month       string  `json:"month"`
	DayUSD      float64 `json:"day_usd"`
	MonthUSD    float64 `json:"month_usd"`
	PerHour     float64 `json:"per_hour"`
	BusyPerHour float64 `json:"-"` // of PerHour, the machines whose runner holds a job
	IdlePerHour float64 `json:"-"` // the rest: booting, waiting for a runner or for a job
	last        time.Time
	prices      map[string]float64 // zone/type -> spot $/h
	unlisted    map[string]bool    // the types with no list price that onDemandPrice has logged
	sets        map[string]SetSpec
}

const (
	onDemandPerVCPUHour = 0.155            // a type with no list price (prices.go) is priced at this a vCPU: m8azn.3xlarge's list price over its 8 vCPUs, the most of the types used
	gp3PerGBHour        = 0.08 / 730       // storage
	gp3ExtraPerHour     = 125 * 0.04 / 730 // the defaults' extra: 250 MiB/s is 125 above the free 125, and 3,000 IOPS are free
	gp3PerMBpsHour      = 0.04 / 730       // a MiB/s above 125
	gp3PerIOPSHour      = 0.005 / 730      // an IOPS above 3,000
	ipv4PerHour         = 0.005            // every machine has a public IPv4 address (the default subnets give one)
)

func NewSpend(daily, monthly float64, sets []SetSpec, now time.Time) *Spend {
	s := &Spend{DailyCap: daily, MonthlyCap: monthly, prices: map[string]float64{}, unlisted: map[string]bool{}, sets: map[string]SetSpec{}, last: now,
		Day: now.UTC().Format("2006-01-02"), Month: now.UTC().Format("2006-01")}
	for _, spec := range sets {
		s.sets[spec.Name] = spec
	}
	return s
}

func (s *Spend) SetCaps(daily, monthly float64) {
	s.mu.Lock()
	s.DailyCap, s.MonthlyCap = daily, monthly
	s.mu.Unlock()
}

func (s *Spend) SetPrices(p map[string]float64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for k, v := range p {
		s.prices[k] = v
	}
}

// volumeExtraPerHour is what a machine's root volume costs an hour beyond its storage: the throughput over 125 MiB/s and the IOPS over 3,000.
func volumeExtraPerHour(spec SetSpec) float64 {
	iops, mbps := spec.RootVolume()
	return float64(mbps-125)*gp3PerMBpsHour + float64(max(0, iops-3000))*gp3PerIOPSHour
}

// hibVolumePerHour is a hibernated pool machine's root an hour: rootGB at the size's hibVolume (hib.go).
func hibVolumePerHour(spec SetSpec, rootGB int) float64 {
	iops, mbps := spec.hibVolume()
	return float64(rootGB)*gp3PerGBHour + float64(mbps-125)*gp3PerMBpsHour + float64(iops-3000)*gp3PerIOPSHour
}

// onDemandPrice is a machine's instance an hour at its type's on-demand list price. A type with no list price costs
// onDemandPerVCPUHour for each vCPU of the set it serves (its size: a set's types all serve its vCPUs, and a size
// name does not give them: superci-8cpu's types have been 12 vCPU m8azn.3xlarge and 8 vCPU m8a.2xlarge), and is logged once; a
// machine with no type (one not yet listed) is priced the same.
func (s *Spend) onDemandPrice(m Machine, spec SetSpec) float64 {
	if p, ok := onDemandListPrice[m.Type]; ok {
		return p
	}
	cpu := max(1, spec.CPU)
	if m.Type != "" && !s.unlisted[m.Type] {
		s.unlisted[m.Type] = true
		slog.Warn("no on-demand list price for type", "type", m.Type, "set", m.Set, "vcpus", cpu, "usd_per_hour", onDemandPerVCPUHour*float64(cpu))
	}
	return onDemandPerVCPUHour * float64(cpu)
}

// price is a machine's cost an hour. A hibernated pool's machine has its own root, and asleep (Parked) it costs that
// root and nothing else: no instance and no public address.
func (s *Spend) price(m Machine) float64 {
	spec := s.sets[m.Set]
	if m.Hib {
		vol := hibVolumePerHour(spec, max(m.RootGB, spec.DiskGB))
		if m.Parked {
			return vol
		}
		return s.onDemandPrice(m, spec) + vol + ipv4PerHour
	}
	var p float64
	if v, ok := s.prices[m.AZ+"/"+m.Type]; m.Lifecycle == "spot" && ok && v > 0 {
		p = v
	} else {
		p = s.onDemandPrice(m, spec)
	}
	return p + float64(spec.DiskGB)*gp3PerGBHour + volumeExtraPerHour(spec) + ipv4PerHour
}

// Price is a machine's estimated cost an hour, for a record of the job it ran.
func (s *Spend) Price(m Machine) float64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.price(m)
}

// Accrue adds the running machines' cost since the last accrual (at most five minutes of it, so a pause of the
// listener is not charged at today's fleet).
func (s *Spend) Accrue(now time.Time, ms []Machine) {
	s.mu.Lock()
	defer s.mu.Unlock()
	day, month := now.UTC().Format("2006-01-02"), now.UTC().Format("2006-01")
	if month != s.Month {
		s.Month, s.MonthUSD = month, 0
	}
	if day != s.Day {
		s.Day, s.DayUSD = day, 0
	}
	hours := min(5*time.Minute, max(0, now.Sub(s.last))).Hours()
	s.last = now
	perHour, busy := 0.0, 0.0
	for _, m := range ms {
		p := s.price(m)
		perHour += p
		if m.Runner != nil && m.Runner.Busy {
			busy += p
		}
	}
	s.PerHour, s.BusyPerHour, s.IdlePerHour = perHour, busy, perHour-busy
	s.DayUSD += perHour * hours
	s.MonthUSD += perHour * hours
}

// capOverrunPercent is how far past a cap the spend may run while the jobs superci holds finish. At a cap each dispatch set keeps
// no pool but still gives a held job its machine, and the canary's rollback on spend-capped sends the jobs after it to
// Blacksmith (canary.sh checks every 10 minutes; on demand, unit-tests' Nov 26 peak hour was about 105 to 205 USD of jobs). At
// capOverrunPercent of a cap nothing more launches and a job still waiting for a machine is failed at once, never left to
// wait out its timeout.
const capOverrunPercent = 110

// Stopped says whether the spend has reached capOverrunPercent of a cap: the hard stop. (In percent: 100 x 1.1 is a hair
// over 110 in floating point.)
func (s *Spend) Stopped() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return (s.DailyCap > 0 && 100*s.DayUSD >= capOverrunPercent*s.DailyCap) || (s.MonthlyCap > 0 && 100*s.MonthUSD >= capOverrunPercent*s.MonthlyCap)
}

// Over says whether a cap is reached.
func (s *Spend) Over() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return (s.DailyCap > 0 && s.DayUSD >= s.DailyCap) || (s.MonthlyCap > 0 && s.MonthUSD >= s.MonthlyCap)
}

type SpendSnapshot struct {
	Day         string  `json:"day"`
	DayUSD      float64 `json:"day_usd"`
	MonthUSD    float64 `json:"month_usd"`
	PerHour     float64 `json:"per_hour"`
	BusyPerHour float64 `json:"busy_per_hour"`
	IdlePerHour float64 `json:"idle_per_hour"`
	DailyCap    float64 `json:"daily_cap"`
	MonthlyCap  float64 `json:"monthly_cap"`
	Capped      bool    `json:"capped"`
}

func (s *Spend) Snapshot() SpendSnapshot {
	over := s.Over()
	s.mu.Lock()
	defer s.mu.Unlock()
	return SpendSnapshot{Day: s.Day, DayUSD: s.DayUSD, MonthUSD: s.MonthUSD, PerHour: s.PerHour, BusyPerHour: s.BusyPerHour, IdlePerHour: s.IdlePerHour, DailyCap: s.DailyCap,
		MonthlyCap: s.MonthlyCap, Capped: over}
}

// Load takes the totals a previous listener saved, if they are of this day and month.
func (s *Spend) Load(ctx context.Context, client *ssm.Client, name string) error {
	out, err := client.GetParameter(ctx, &ssm.GetParameterInput{Name: aws.String(name)})
	var missing *ssmtypes.ParameterNotFound
	if errors.As(err, &missing) {
		return nil
	}
	if err != nil {
		return err
	}
	var saved struct {
		Day, Month       string
		DayUSD, MonthUSD float64
	}
	if err := json.Unmarshal([]byte(aws.ToString(out.Parameter.Value)), &saved); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if saved.Month == s.Month {
		s.MonthUSD = saved.MonthUSD
	}
	if saved.Day == s.Day {
		s.DayUSD = saved.DayUSD
	}
	return nil
}

func (s *Spend) Save(ctx context.Context, client *ssm.Client, name string) error {
	s.mu.Lock()
	value, _ := json.Marshal(struct {
		Day, Month       string
		DayUSD, MonthUSD float64
	}{s.Day, s.Month, s.DayUSD, s.MonthUSD})
	s.mu.Unlock()
	_, err := client.PutParameter(ctx, &ssm.PutParameterInput{Name: aws.String(name), Type: ssmtypes.ParameterTypeString,
		Value: aws.String(string(value)), Overwrite: aws.Bool(true)})
	return err
}
