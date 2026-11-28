package main

import (
	"context"
	"encoding/json"
	"math"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/cloudwatch"
	cwtypes "github.com/aws/aws-sdk-go-v2/service/cloudwatch/types"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
)

var testAuto = AutoRule{Sizes: []string{"superci-4cpu"}, Days: 7, FloorQuantile: 0.67, ReserveQuantile: 0.99, QuietMinutes: 120, RefreshMinutes: 60}

// day0 is a midnight UTC, as a Unix minute: the profile's tests lay their minutes from it.
var day0 = time.Date(2026, 11, 20, 0, 0, 0, 0, time.UTC).Unix() / 60

// hourOf lays one day's hour of minutes: every minute published (a heartbeat), with the jobs handed out in each.
func hourOf(handed map[int64]float64, beats map[int64]bool, day int64, hour int, jobs ...float64) {
	for i := 0; i < 60; i++ {
		m := day0 + day*1440 + int64(hour*60+i)
		beats[m] = true
		if i < len(jobs) && jobs[i] > 0 {
			handed[m] = jobs[i]
		}
	}
}

// bundle is an hour of a set at a run's pace: one minute in which a run's 13 legs arrive together, and 20 minutes of a
// leg each (Saturday's superci-8cpu, @50).
func bundle(storm float64) []float64 {
	jobs := []float64{13}
	for i := 0; i < 20; i++ {
		jobs = append(jobs, 1)
	}
	if storm > 0 {
		jobs = append(jobs, storm)
	}
	return jobs
}

// The floor of an hour is the burst a typical day's jobs met at that hour: weighted by jobs (13 legs that arrive
// together meet a burst of 13, where most minutes hand out one or none), and the median of the days, so one day's
// merge-queue storm does not set every day's floor. The reserve is the largest burst any day had: a sleeper costs its
// volume only.
func TestAProfileFloorIsATypicalDaysBurstAndItsReserveTheLargest(t *testing.T) {
	handed, beats := map[int64]float64{}, map[int64]bool{}
	for day := int64(0); day < 7; day++ {
		storm := 0.0
		if day == 4 {
			storm = 200
		}
		hourOf(handed, beats, day, 15, bundle(storm)...)
	}
	p := profileOf(handed, beats, time.Unix((day0+7*1440)*60, 0), testAuto)
	if !p.Known[15] || p.Floor[15] != 13 || p.Reserve[15] != 200 || p.Days != 7 {
		t.Fatalf("hour 15: known %v floor %d reserve %d over %d days, want floor 13 (a typical day's run of 13 legs), reserve 200 (the storm), 7 days",
			p.Known[15], p.Floor[15], p.Reserve[15], p.Days)
	}
	if q := weightedQuantile(bundle(0), 0.67); q != 13 {
		t.Fatalf("the weighted 0.67 quantile of a run of 13 and 20 single legs is %d, want 13: 13 of the hour's 33 jobs met a burst of 13", q)
	}
	if p.Known[3] {
		t.Fatal("an hour no day published in is known")
	}
}

// An hour the listener published no minute of in the window is not known, and keeps the static config: the pool's
// floor of pools.<label>.floor and the reserve of hibernated. An hour it published in with no job is known, and quiet.
// With fewer days than the window the profile uses the days it has.
func TestAnHourTheListenerDidNotPublishInKeepsTheStaticConfig(t *testing.T) {
	handed, beats := map[int64]float64{}, map[int64]bool{}
	for day := int64(5); day < 7; day++ { // 2 days of data
		hourOf(handed, beats, day, 15, bundle(0)...)
		hourOf(handed, beats, day, 16)
	}
	p := profileOf(handed, beats, time.Unix((day0+7*1440)*60, 0), testAuto)
	if p.Days != 2 || !p.Known[15] || p.Floor[15] != 13 || !p.Known[16] || p.Floor[16] != 0 || p.Reserve[16] != 0 || p.Known[3] {
		t.Fatalf("profile %+v: want 2 days, hour 15 at 13, hour 16 known and quiet, hour 3 unknown", p)
	}
	c := Config{Pools: map[string]PoolConfig{"superci-4cpu": {}}, Pool: PoolRule{LeadMinutes: 15}, Auto: testAuto}
	for h := range c.Pools["superci-4cpu"].Floor {
		pc := c.Pools["superci-4cpu"]
		pc.Floor[h], pc.Cap[h] = 7, 200
		c.Pools["superci-4cpu"] = pc
	}
	spec := SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Split: 1, Hibernated: 120}
	at := func(h int) time.Time { return time.Date(2026, 11, 28, h, 10, 0, 0, time.UTC) }
	if got := c.AutoPoolTarget(spec, at(3), 1, &p); got != 7 {
		t.Fatalf("an unknown hour's pool is %d, want the static floor 7", got)
	}
	if got := c.AutoPoolTarget(spec, at(16), 1, &p); got != 1 {
		t.Fatalf("a known quiet hour's pool is %d, want the burst 1 (floor 0)", got)
	}
	if got := c.ReserveTarget(spec, at(3), &p, 0); got != 120 {
		t.Fatalf("an unknown hour's reserve is %d, want hibernated (120)", got)
	}
	if got := c.ReserveTarget(spec, at(16), &p, 0); got != 0 {
		t.Fatalf("a known quiet hour's reserve is %d, want 0", got)
	}
	if got := c.AutoPoolTarget(spec, at(3), 1, nil); got != 7 {
		t.Fatalf("before the first read the pool is %d, want the static floor 7", got)
	}
}

// fakeMetrics answers GetMetricData from minute series by query id, two pages of them: the first half of each
// series, then the rest under a NextToken. It keeps the queries it was asked.
type fakeMetrics struct {
	series map[string]map[int64]float64 // id -> Unix minute -> SampleCount
	asked  []*cloudwatch.GetMetricDataInput
}

func (f *fakeMetrics) GetMetricData(_ context.Context, in *cloudwatch.GetMetricDataInput, _ ...func(*cloudwatch.Options)) (*cloudwatch.GetMetricDataOutput, error) {
	f.asked = append(f.asked, in)
	page := 0
	if in.NextToken != nil {
		page = 1
	}
	out := &cloudwatch.GetMetricDataOutput{}
	for _, q := range in.MetricDataQueries {
		id := aws.ToString(q.Id)
		var ms []int64
		for m := range f.series[id] {
			ms = append(ms, m)
		}
		slices.Sort(ms)
		half := len(ms) / 2
		part := ms[:half]
		if page == 1 {
			part = ms[half:]
		}
		r := cwtypes.MetricDataResult{Id: aws.String(id)}
		for _, m := range part {
			r.Timestamps, r.Values = append(r.Timestamps, time.Unix(m*60, 0)), append(r.Values, f.series[id][m])
		}
		out.MetricDataResults = append(out.MetricDataResults, r)
	}
	if page == 0 {
		out.NextToken = aws.String("page-2")
	}
	return out, nil
}

// The profile is read from the listener's own metrics: the minute's Heartbeat and the set's QueueWait SampleCount (one a
// job handed out), at 60 s over the last days, every page of them.
func TestTheProfileIsReadFromQueueWaitAndHeartbeatAcrossPages(t *testing.T) {
	handed, beats := map[int64]float64{}, map[int64]bool{}
	for day := int64(0); day < 7; day++ {
		hourOf(handed, beats, day, 15, bundle(0)...)
		hourOf(handed, beats, day, 22, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 40)
	}
	hb := map[int64]float64{}
	for m := range beats {
		hb[m] = 1
	}
	api := &fakeMetrics{series: map[string]map[int64]float64{"beat": hb, "q0": handed}}
	now := time.Unix((day0+7*1440)*60+30, 0)
	got, err := readProfiles(context.Background(), api, []string{"superci-4cpu"}, testAuto, now)
	if err != nil {
		t.Fatal(err)
	}
	p := got["superci-4cpu"]
	if p.Floor[15] != 13 || p.Reserve[22] != 40 || !p.Known[22] || p.Days != 7 {
		t.Fatalf("profile floor[15] %d reserve[22] %d known[22] %v days %d, want 13, 40 (the late minutes, on the second page), true and 7",
			p.Floor[15], p.Reserve[22], p.Known[22], p.Days)
	}
	in := api.asked[0]
	if len(api.asked) != 2 || aws.ToString(api.asked[1].NextToken) != "page-2" {
		t.Fatalf("%d calls, want 2: the second with the first's NextToken", len(api.asked))
	}
	if !in.EndTime.Equal(now.Truncate(time.Minute)) || in.EndTime.Sub(*in.StartTime) != 7*24*time.Hour {
		t.Fatalf("window %v to %v, want the last 7 days to the minute", in.StartTime, in.EndTime)
	}
	for _, q := range in.MetricDataQueries {
		s := q.MetricStat
		if aws.ToInt32(s.Period) != 60 || aws.ToString(s.Stat) != "SampleCount" || aws.ToString(s.Metric.Namespace) != Namespace {
			t.Fatalf("query %s: %d s %s in %s, want SampleCount at 60 s in %s", aws.ToString(q.Id), aws.ToInt32(s.Period), aws.ToString(s.Stat), aws.ToString(s.Metric.Namespace), Namespace)
		}
		switch aws.ToString(q.Id) {
		case "beat":
			if aws.ToString(s.Metric.MetricName) != "Heartbeat" || len(s.Metric.Dimensions) != 0 {
				t.Fatalf("beat reads %s %v, want Heartbeat without dimensions", aws.ToString(s.Metric.MetricName), s.Metric.Dimensions)
			}
		case "q0":
			if aws.ToString(s.Metric.MetricName) != "QueueWait" || len(s.Metric.Dimensions) != 1 || aws.ToString(s.Metric.Dimensions[0].Value) != "superci-4cpu" {
				t.Fatalf("q0 reads %s %v, want QueueWait of Set superci-4cpu", aws.ToString(s.Metric.MetricName), s.Metric.Dimensions)
			}
		default:
			t.Fatalf("an unexpected query %s", aws.ToString(q.Id))
		}
	}
}

// The running pool is PoolRule's burst within the hour's bounds, as before, with each known hour's floor the profile's,
// at most the hour's cap (a measured floor above the cap would win in PoolBounds), and the next hour's within lead. No
// job in the window is a pool of 0 whatever the profile says.
func TestAnAutoscaledPoolTakesItsFloorFromTheProfileWithinItsCap(t *testing.T) {
	c := Config{Pools: map[string]PoolConfig{}, Pool: PoolRule{LeadMinutes: 15}, Auto: testAuto}
	var pc PoolConfig
	for h := range pc.Cap {
		pc.Cap[h] = 50
	}
	c.Pools["superci-4cpu"] = pc
	spec := SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Split: 1}
	var p Profile
	for h := range p.Known {
		p.Known[h] = true
	}
	p.Floor[15], p.Floor[16] = 30, 80
	at := func(h, m int) time.Time { return time.Date(2026, 11, 28, h, m, 0, 0, time.UTC) }
	for _, tc := range []struct {
		t     time.Time
		burst int
		want  int
	}{
		{at(15, 10), 10, 30}, // the profile's floor
		{at(15, 10), 40, 40}, // the burst above it
		{at(15, 50), 10, 50}, // within lead of 16Z: its floor of 80, at most the cap of 50
		{at(16, 10), 10, 50},
		{at(15, 10), 0, 0}, // no job in the window
	} {
		if got := c.AutoPoolTarget(spec, tc.t, tc.burst, &p); got != tc.want {
			t.Fatalf("at %s with burst %d the pool is %d, want %d", tc.t.Format("15:04"), tc.burst, got, tc.want)
		}
	}
	if got := c.PoolTarget(spec, at(15, 10), 10); got != 10 {
		t.Fatalf("PoolTarget, which no profile changes, is %d, want the burst", got)
	}
}

// The reserve is the profile's for the hour, within lead the next hour's too, at most hibernated; none once the set has
// had no job for quiet_minutes, so a set no job is routed to stops paying for sleepers.
func TestTheReserveFollowsTheHourAndIsNoneOnceTheSetIsQuiet(t *testing.T) {
	c := Config{Pool: PoolRule{LeadMinutes: 15}, Auto: testAuto}
	spec := SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Hibernated: 120}
	var p Profile
	for h := range p.Known {
		p.Known[h] = true
	}
	p.Reserve[9], p.Reserve[10], p.Reserve[11] = 25, 300, 60
	at := func(h, m int) time.Time { return time.Date(2026, 11, 28, h, m, 0, 0, time.UTC) }
	for _, tc := range []struct {
		t    time.Time
		idle time.Duration
		want int
	}{
		{at(9, 10), time.Minute, 25},
		{at(9, 50), time.Minute, 120}, // within lead of 10Z, whose 300 is bounded by hibernated
		{at(11, 10), time.Minute, 60},
		{at(11, 10), 119 * time.Minute, 60},
		{at(11, 10), 121 * time.Minute, 0}, // quiet
	} {
		if got := c.ReserveTarget(spec, tc.t, &p, tc.idle); got != tc.want {
			t.Fatalf("at %s, %v without a job, the reserve is %d, want %d", tc.t.Format("15:04"), tc.idle, got, tc.want)
		}
	}
}

// autoSet is a superci-4cpu dispatch set with a hibernated pool of up to hibernated, the given sleepers, and autoscale
// set on or off (a reserve of reserve).
func autoSet(t *testing.T, on bool, hibernated, reserve int, asleep ...string) *DispatchSet {
	t.Helper()
	st := hibDispatchSet(hibernated, asleep...)
	st.SetAuto(on, reserve, nil)
	return st
}

// waitJob puts a job in the set's queue, as the dispatcher does when a shim's job arrives.
func waitJob(st *DispatchSet, id string, now time.Time) {
	st.enqueue(&session{set: st, arrived: now}, jobHead{ID: id}, now)
}

// With autoscale a resume is for a job that would wait: the running pool's own replacements launch cold. On main every
// deficit drew a sleeper, and each draw launched a refill that boots, waits for EC2 to take its hibernation and
// hibernates (about 158 s of an on-demand machine on Nov 28) where a cold replacement only boots (48 s).
func TestWithAutoscaleOnlyAWaitingJobDrawsASleeperAndThePoolsTopUpLaunchesCold(t *testing.T) {
	now := time.Now()
	sleepers := []string{"i-0h1", "i-0h2", "i-0h3", "i-0h4"}
	st := autoSet(t, true, 4, 4, sleepers...)
	st.SetPool(2)
	resume, _, n := st.Plan(now)
	if len(resume) != 0 || n != 2 {
		t.Fatalf("with no job waiting Plan resumed %d and launched %d cold, want the pool's 2 launched cold", len(resume), n)
	}
	st2 := autoSet(t, true, 4, 4, sleepers...)
	st2.SetPool(2)
	waitJob(st2, "job-1", now)
	resume, _, n = st2.Plan(now)
	if len(resume) != 1 || n != 2 {
		t.Fatalf("with a job waiting and no machine Plan resumed %d and launched %d cold, want 1 resumed for the job and the pool's 2 cold", len(resume), n)
	}
	off := autoSet(t, false, 4, 0, sleepers...)
	off.SetPool(2)
	waitJob(off, "job-1", now)
	if resume, _, n := off.Plan(now); len(resume) != 3 || n != 0 {
		t.Fatalf("with autoscale off Plan resumed %d and launched %d cold, want main's 3 resumed (the whole deficit)", len(resume), n)
	}
}

// A waiting job that a machine will reach sooner than a resume draws no sleeper: one booting and due within resumeSoon
// by the set's launch time (47 s until it has timed its own), or one waiting on /work or resuming already.
func TestABootingMachineDueSoonerThanAResumeCoversAWaitingJob(t *testing.T) {
	now := time.Now()
	for _, tc := range []struct {
		name    string
		ordered time.Duration // how long ago the booting machine was launched
		resumes int
	}{
		{"due in 7 s", 40 * time.Second, 0},
		{"due in 46 s", time.Second, 1},
	} {
		st := autoSet(t, true, 2, 2, "i-0h1", "i-0h2")
		st.SetPool(1)
		st.Launched("r1", []*Machine{{ID: "i-0c1", Region: "us-east-1", Launched: now.Add(-tc.ordered), Dispatch: true}}, now.Add(-tc.ordered))
		waitJob(st, "job-1", now)
		resume, _, _ := st.Plan(now)
		if len(resume) != tc.resumes {
			t.Fatalf("%s: a waiting job with a machine booting %s drew %d sleepers, want %d", tc.name, tc.name, len(resume), tc.resumes)
		}
	}
}

// With autoscale the reserve's target is the hour's (SetAuto), at most hibernated: BackDeficit refills to it and
// backSurplus ends past it.
func TestTheReserveTargetIsTheHoursWhenAutoscaled(t *testing.T) {
	now := time.Now()
	st := autoSet(t, true, 120, 30)
	st.hibProven = true
	if _, n := st.BackDeficit(now); n != 30 {
		t.Fatalf("an autoscaled set with a reserve of 30 launched %d for it, want 30", n)
	}
	st2 := autoSet(t, true, 20, 30)
	st2.hibProven = true
	if _, n := st2.BackDeficit(now); n != 20 {
		t.Fatalf("a reserve of 30 over hibernated 20 launched %d, want 20", n)
	}
	off := autoSet(t, false, 120, 30)
	off.hibProven = true
	if _, n := off.BackDeficit(now); n != 120 {
		t.Fatalf("with autoscale off the pool launched %d, want hibernated (120)", n)
	}
	if snap := st.Snapshot(now); !snap.Auto || snap.Reserve != 30 || snap.Hibernated != 120 {
		t.Fatalf("snapshot auto %v reserve %d hibernated %d, want true, 30, 120", snap.Auto, snap.Reserve, snap.Hibernated)
	}
}

// A set's quiet time runs from its last job, or from its start when none came since: a restart does not read as a set
// no job is routed to, which would end its reserve.
func TestAQuietSetIsTimedFromItsStartAfterARestart(t *testing.T) {
	now := time.Now()
	st := NewDispatchSet(SetSpec{Name: "superci-4cpu", Label: "superci-4cpu", Max: 10, Dispatch: true}, nil, []string{"us-east-1"}, now.Add(-10*time.Minute))
	if q := st.Quiet(now); q != 10*time.Minute {
		t.Fatalf("a set started 10 min ago with no job is quiet %v, want 10m", q)
	}
	st.mu.Lock()
	st.arrive(now.Add(-time.Minute))
	st.mu.Unlock()
	if q := st.Quiet(now); q != time.Minute {
		t.Fatalf("after a job a minute ago the set is quiet %v, want 1m", q)
	}
}

// hibernated_mbps sets the reserve's root: 250 MiB/s at gp3's free 3,000 IOPS, priced as such; 0 is 1,000 MiB/s and
// 4,000 IOPS, as before. The config takes 125 to 1,000.
func TestAReserveAt250MiBIsWhatItsTemplateAndSpendSay(t *testing.T) {
	for _, tc := range []struct{ mbps, wantIOPS, wantMBps int }{{0, 4000, 1000}, {1000, 4000, 1000}, {250, 3000, 250}, {800, 3200, 800}} {
		if iops, mbps := (SetSpec{HibMBps: tc.mbps}).hibVolume(); iops != tc.wantIOPS || mbps != tc.wantMBps {
			t.Fatalf("hibernated_mbps %d: %d IOPS %d MiB/s, want %d and %d", tc.mbps, iops, mbps, tc.wantIOPS, tc.wantMBps)
		}
	}
	spec := SetSpec{Name: "superci-8cpu", CPU: 8, DiskGB: 80, HibMBps: 250}
	r := &Region{Name: "us-east-1", image: "ami-pinned", root: "/dev/sda1"}
	e := hibTemplateData(r, testBoot, "sg-1", 128, spec, []ec2types.Tag{}).BlockDeviceMappings[0].Ebs
	if aws.ToInt32(e.Throughput) != 250 || aws.ToInt32(e.Iops) != 3000 || aws.ToInt32(e.VolumeSize) != 128 || !aws.ToBool(e.Encrypted) {
		t.Fatalf("the reserve's root at hibernated_mbps 250 is %d MiB/s %d IOPS %d GiB, want 250, 3,000 and 128, encrypted", aws.ToInt32(e.Throughput), aws.ToInt32(e.Iops), aws.ToInt32(e.VolumeSize))
	}
	s := NewSpend(0, 0, []SetSpec{spec}, time.Now())
	if asleep, want := s.Price(Machine{Set: "superci-8cpu", Hib: true, RootGB: 128, Parked: true}), 128*0.08/730+125*0.04/730; math.Abs(asleep-want) > 1e-9 {
		t.Fatalf("a sleeper at 250 MiB/s costs %.5f/h, want %.5f", asleep, want)
	}
	for _, bad := range []int{100, 2000, -1} {
		_, err := loadOverride(t, `{"sizes": {"superci-8cpu": {"cpu": 8, "split": 1, "max": 600, "disk_gb": 80, "types": ["m8azn.3xlarge"], "dispatch": true, "hibernated": 120, "hibernated_mbps": `+itoa(bad)+`}}}`)
		if err == nil || !strings.Contains(err.Error(), "hibernated_mbps") {
			t.Fatalf("hibernated_mbps %d: %v, want refused", bad, err)
		}
	}
}

func itoa(n int) string { b, _ := json.Marshal(n); return string(b) }

// setPools sizes an autoscaled set from its profile: its floor and its reserve for the hour. An operator's pin still
// sets its running pool, and only that; a size autoscale does not name is sized as before.
func TestSetPoolsSizesAnAutoscaledSetFromItsProfileAndKeepsAPinForItsPoolOnly(t *testing.T) {
	now := time.Now()
	c, err := loadOverride(t, `{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "disk_mbps": 1000, "disk_iops": 4000,
		"types": ["m8azn.xlarge"], "on_demand": true, "dispatch": true, "hibernated": 180}}, "autoscale": {"sizes": ["superci-4cpu"]}}`)
	if err != nil {
		t.Fatal(err)
	}
	var spec SetSpec
	for _, s := range c.Sets() {
		if s.Name == "superci-4cpu" {
			spec = s
		}
	}
	d := NewDispatchSet(spec, nil, []string{"us-east-1"}, now.Add(-time.Hour))
	d.mu.Lock()
	d.arrive(now.Add(-time.Minute))
	d.mu.Unlock()
	var p Profile
	for h := range p.Known {
		p.Known[h], p.Floor[h], p.Reserve[h] = true, 33, 44
	}
	l := &Listener{cfg: c, pins: map[string]int{}, profiles: map[string]Profile{"superci-4cpu": p}, dsets: []*DispatchSet{d}}
	l.setPools(now)
	snap := d.Snapshot(now)
	if snap.Pool != 33 || !snap.Auto || snap.Reserve != 44 {
		t.Fatalf("pool %d auto %v reserve %d, want the profile's floor 33 and reserve 44", snap.Pool, snap.Auto, snap.Reserve)
	}
	l.override("superci-4cpu", 5, -1, nil)
	if snap := d.Snapshot(now); snap.Pool != 5 || snap.Reserve != 44 {
		t.Fatalf("pinned: pool %d reserve %d, want the pin 5 and the profile's reserve 44", snap.Pool, snap.Reserve)
	}
	l.override("superci-4cpu", -1, -1, nil)
	l.mu.Lock()
	l.cfg.Auto.Sizes = nil
	l.mu.Unlock()
	l.setPools(now)
	if snap := d.Snapshot(now); snap.Pool != 1 || snap.Auto || snap.Reserve != 0 || d.backTarget() != 180 {
		t.Fatalf("autoscale off: pool %d auto %v reserve %d target %d, want the burst 1 (static floor 0), off, hibernated 180", snap.Pool, snap.Auto, snap.Reserve, d.backTarget())
	}
}

// autoscale is off as built in, names only dispatch sizes, and takes days of 1 to 14 (CloudWatch keeps a minute 15
// days) and quantiles in range.
func TestAutoscaleIsOffAsBuiltInAndNamesOnlyDispatchSizes(t *testing.T) {
	c, err := LoadConfig("")
	if err != nil {
		t.Fatal(err)
	}
	if len(c.Auto.Sizes) != 0 || c.Auto.Days != 7 || c.Auto.FloorQuantile != 0.67 || c.Auto.ReserveQuantile != 0.99 || c.Auto.QuietMinutes != 120 {
		t.Fatalf("built-in autoscale %+v, want off (no size) with days 7, floor 0.67, reserve 0.99, quiet 120", c.Auto)
	}
	for _, body := range []string{
		`{"autoscale": {"sizes": ["superci-2cpu"]}}`,
		`{"autoscale": {"sizes": ["superci-9cpu"]}}`,
		`{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "types": ["m8azn.xlarge"], "dispatch": true}}, "autoscale": {"sizes": ["superci-4cpu"], "days": 15}}`,
		`{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "types": ["m8azn.xlarge"], "dispatch": true}}, "autoscale": {"sizes": ["superci-4cpu"], "reserve_quantile": 0}}`,
	} {
		if _, err := loadOverride(t, body); err == nil || !strings.Contains(err.Error(), "autoscale") {
			t.Fatalf("%s: %v, want refused", body, err)
		}
	}
	if _, err := loadOverride(t, `{"sizes": {"superci-4cpu": {"cpu": 4, "split": 1, "max": 400, "disk_gb": 60, "types": ["m8azn.xlarge"], "dispatch": true}}, "autoscale": {"sizes": ["superci-4cpu"]}}`); err != nil {
		t.Fatalf("an override naming a dispatch size: %v", err)
	}
}

// An autoscaled set publishes the reserve it keeps; a set autoscale does not size does not.
func TestAnAutoscaledSetPublishesItsReserve(t *testing.T) {
	names := func(snap DispatchSnapshot, c DispatchCounts) []string {
		var out []string
		for _, d := range metricData(Metrics{Dispatch: []DispatchSnapshot{snap}, DispatchCounts: map[string]DispatchCounts{snap.Set: c}}, time.Now()) {
			out = append(out, aws.ToString(d.MetricName))
		}
		return out
	}
	on := names(DispatchSnapshot{Set: "superci-4cpu", Hibernated: 180, Auto: true, Reserve: 44}, DispatchCounts{})
	off := names(DispatchSnapshot{Set: "superci-4cpu", Hibernated: 180}, DispatchCounts{})
	if !slices.Contains(on, "ReserveTarget") || slices.Contains(off, "ReserveTarget") || len(on) != len(off)+1 {
		t.Fatalf("autoscaled %v, not %v: want ReserveTarget, and only it, where autoscaled", on, off)
	}
}

// With autoscale off (the built-in config) a dispatch set is what it was: Plan resumes a sleeper for the pool's own
// deficit as on main, the reserve's target is hibernated, and its snapshot and metrics carry nothing new.
func TestWithAutoscaleOffADispatchSetIsWhatItWas(t *testing.T) {
	now := time.Now()
	untouched := hibDispatchSet(3, "i-0h1", "i-0h2", "i-0h3")
	off := hibDispatchSet(3, "i-0h1", "i-0h2", "i-0h3")
	off.SetAuto(false, 0, nil)
	for _, st := range []*DispatchSet{untouched, off} {
		st.SetPool(2)
		if resume, _, n := st.Plan(now); len(resume) != 2 || n != 0 {
			t.Fatalf("Plan resumed %d and launched %d cold, want main's 2 resumed for the pool", len(resume), n)
		}
		if st.backTarget() != 3 {
			t.Fatalf("the reserve's target is %d, want hibernated (3)", st.backTarget())
		}
	}
	a, _ := json.Marshal(untouched.Snapshot(now))
	b, _ := json.Marshal(off.Snapshot(now))
	if string(a) != string(b) || strings.Contains(string(b), "auto") || strings.Contains(string(b), "reserve") || strings.Contains(string(b), "profile") {
		t.Fatalf("snapshot with autoscale off %s, want what a set never autoscaled shows, %s", b, a)
	}
}
