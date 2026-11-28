package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"slices"
	"sort"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/cloudwatch"
	cwtypes "github.com/aws/aws-sdk-go-v2/service/cloudwatch/types"
)

// Autoscaling sizes a dispatch set from what its jobs did over the last days, not from a pin (README, Autoscaling):
//   - The running pool is PoolRule's burst, within the hour's floor and cap as before, but the floor of each hour is the
//     profile's: a typical day's burst at that hour, so a busy hour's first jobs find machines before the rule has seen
//     them, and a quiet hour keeps few.
//   - The hibernated reserve is the profile's too: the largest burst any day of the window had at that hour, at most
//     sizes.<label>.hibernated, and none once the set has had no job for quiet_minutes.
//   - Only a job that would wait draws a sleeper: the running pool's own replacements are cold launches (Plan). A resume
//     costs a refill's boot, wait for EC2's hibernation and the hibernation itself (about 158 s of an on-demand machine,
//     Nov 28), a cold launch only its boot, so drawing a sleeper for every hand-off made every job pay for a park.
//   - An idle running machine past the pool ends within 20 s, as before (surplus): it is not put to sleep. The replay
//     found the reserve full whenever the pool shrinks, so a machine put back to sleep would have nowhere to go, and a
//     running pool that sleeps between bursts is slower than Blacksmith on a quiet day (README, Autoscaling).
// A size autoscale does not name runs exactly as before.

// AutoRule is the config's autoscale: the sizes it sizes and how.
type AutoRule struct {
	Sizes []string `json:"sizes"`
	// Days is the window of the profile (CloudWatch keeps a minute's data 15 days).
	Days int `json:"days"`
	// FloorQuantile and ReserveQuantile are the shares of an hour's jobs that came in minutes of at most the floor's and
	// the reserve's hand-offs (weightedQuantile).
	FloorQuantile   float64 `json:"floor_quantile"`
	ReserveQuantile float64 `json:"reserve_quantile"`
	// QuietMinutes is how long a set with no job keeps its reserve: a set no job is routed to stops paying for sleepers.
	QuietMinutes int `json:"quiet_minutes"`
	// RefreshMinutes is how often the profile is read again.
	RefreshMinutes int `json:"refresh_minutes"`
}

// On says whether autoscale sizes the size.
func (r AutoRule) On(label string) bool { return slices.Contains(r.Sizes, label) }

func (r AutoRule) quiet() time.Duration { return time.Duration(r.QuietMinutes) * time.Minute }
func (r AutoRule) refresh() time.Duration {
	return time.Duration(max(5, r.RefreshMinutes)) * time.Minute
}

func (r AutoRule) validate(sizes map[string]SizeConfig) error {
	for _, l := range r.Sizes {
		s, ok := sizes[l]
		if !ok || !s.Dispatch {
			return fmt.Errorf("config: autoscale names %s, which is not a dispatch size", l)
		}
	}
	if len(r.Sizes) == 0 {
		return nil
	}
	if r.Days < 1 || r.Days > 14 || r.FloorQuantile < 0 || r.FloorQuantile > 1 || r.ReserveQuantile <= 0 || r.ReserveQuantile > 1 || r.QuietMinutes < 0 {
		return errors.New("config: autoscale needs days of 1 to 14 (CloudWatch keeps a minute 15 days), floor_quantile in [0, 1], reserve_quantile in (0, 1] and quiet_minutes of 0 or more")
	}
	return nil
}

// A Profile is one set's floor and reserve by the hour of the day (UTC), measured over the last days.
type Profile struct {
	At    time.Time `json:"at"`
	Days  int       `json:"days"`  // days of the window with a minute the listener published in
	Known [24]bool  `json:"known"` // the hour had a minute the listener published in: else the static config holds
	Floor Hours     `json:"floor"`
	// Reserve is before sizes.<label>.hibernated bounds it.
	Reserve Hours `json:"reserve"`
}

// weightedQuantile is the count c of a minute such that a share q of the minutes' jobs came in minutes of at most c:
// the minutes weighted by their jobs, so it is the burst a job meets, not the minute's. 0 with no job.
func weightedQuantile(minutes []float64, q float64) int {
	xs := slices.Clone(minutes)
	slices.Sort(xs)
	tot := 0.0
	for _, x := range xs {
		tot += x
	}
	if tot == 0 {
		return 0
	}
	acc := 0.0
	for _, x := range xs {
		acc += x
		if acc >= q*tot {
			return int(math.Ceil(x))
		}
	}
	return int(math.Ceil(xs[len(xs)-1]))
}

// profileOf is a set's profile at now from its jobs handed out a minute (QueueWait's SampleCount, by the minute's
// start in Unix minutes) and the minutes the listener published in (Heartbeat): a minute it published in with no
// hand-off handed out none, and a minute it did not publish in is not known. For each hour of the day, each day's
// minutes of that hour give the day's weighted quantile; the floor is the median of the days' at floor_quantile (the
// upper one of an even count: a typical day, which one day's storm does not set), and the reserve the largest at
// reserve_quantile (a burst any day had: a sleeper costs its volume only). An hour no day was observed in is not known.
func profileOf(handed map[int64]float64, beats map[int64]bool, now time.Time, r AutoRule) Profile {
	type dayHour struct {
		day  int64
		hour int
	}
	per := map[dayHour][]float64{}
	days := map[int64]bool{}
	for m := range beats {
		k := dayHour{m / 1440, int(m%1440) / 60}
		per[k] = append(per[k], handed[m])
		days[k.day] = true
	}
	p := Profile{At: now, Days: len(days)}
	for h := 0; h < 24; h++ {
		var floors []int
		for k, xs := range per {
			if k.hour != h {
				continue
			}
			floors = append(floors, weightedQuantile(xs, r.FloorQuantile))
			p.Reserve[h] = max(p.Reserve[h], weightedQuantile(xs, r.ReserveQuantile))
		}
		if len(floors) == 0 {
			continue
		}
		sort.Ints(floors)
		p.Known[h], p.Floor[h] = true, floors[len(floors)/2]
		if r.FloorQuantile == 0 {
			p.Floor[h] = 0
		}
	}
	return p
}

// AutoPoolTarget is PoolTarget with the profile's floors (Config.poolBounds).
func (c Config) AutoPoolTarget(spec SetSpec, t time.Time, burst int, prof *Profile) int {
	if burst <= 0 {
		return 0
	}
	floor, top := c.poolBounds(spec, t, prof)
	return min(top, max(floor, burst))
}

// ReserveTarget is the hibernated reserve an autoscaled set keeps at t: the profile's for the hour (the larger of this
// hour's and, within lead of the next, the next hour's), sizes.<label>.hibernated for an hour it does not know, at most
// that; and none once the set has had no job for quiet (idle is how long it has had none).
func (c Config) ReserveTarget(spec SetSpec, t time.Time, prof *Profile, idle time.Duration) int {
	if q := c.Auto.quiet(); q > 0 && idle > q {
		return 0
	}
	n := 0
	for _, h := range c.leadHours(t) {
		v := spec.Hibernated
		if prof != nil && prof.Known[h] {
			v = prof.Reserve[h]
		}
		n = max(n, v)
	}
	return min(n, spec.Hibernated)
}

// metricsAPI is the read of CloudWatch the profiles take, so a test can stand in for it.
type metricsAPI interface {
	GetMetricData(ctx context.Context, in *cloudwatch.GetMetricDataInput, opts ...func(*cloudwatch.Options)) (*cloudwatch.GetMetricDataOutput, error)
}

// readProfiles reads the sets' profiles from this listener's metrics: the minute's Heartbeat and each set's QueueWait
// SampleCount (one a job handed out) at a 60 s period over the last r.Days days.
func readProfiles(ctx context.Context, api metricsAPI, sets []string, r AutoRule, now time.Time) (map[string]Profile, error) {
	end := now.UTC().Truncate(time.Minute)
	start := end.Add(-time.Duration(r.Days) * 24 * time.Hour)
	stat := func(id, name string, dims ...cwtypes.Dimension) cwtypes.MetricDataQuery {
		return cwtypes.MetricDataQuery{Id: aws.String(id), ReturnData: aws.Bool(true), MetricStat: &cwtypes.MetricStat{Period: aws.Int32(60), Stat: aws.String("SampleCount"),
			Metric: &cwtypes.Metric{Namespace: aws.String(Namespace), MetricName: aws.String(name), Dimensions: dims}}}
	}
	queries := []cwtypes.MetricDataQuery{stat("beat", "Heartbeat")}
	for i, s := range sets {
		queries = append(queries, stat(fmt.Sprintf("q%d", i), "QueueWait", cwtypes.Dimension{Name: aws.String("Set"), Value: aws.String(s)}))
	}
	series := map[string]map[int64]float64{}
	in := &cloudwatch.GetMetricDataInput{StartTime: aws.Time(start), EndTime: aws.Time(end), MetricDataQueries: queries, ScanBy: cwtypes.ScanByTimestampAscending}
	for {
		out, err := api.GetMetricData(ctx, in)
		if err != nil {
			return nil, err
		}
		for _, r := range out.MetricDataResults {
			id := aws.ToString(r.Id)
			if series[id] == nil {
				series[id] = map[int64]float64{}
			}
			for i, t := range r.Timestamps {
				if i < len(r.Values) {
					series[id][t.Unix()/60] += r.Values[i]
				}
			}
		}
		if out.NextToken == nil {
			break
		}
		in.NextToken = out.NextToken
	}
	beats := map[int64]bool{}
	for m, v := range series["beat"] {
		if v > 0 {
			beats[m] = true
		}
	}
	out := map[string]Profile{}
	for i, s := range sets {
		out[s] = profileOf(series[fmt.Sprintf("q%d", i)], beats, now, r)
	}
	return out, nil
}

// refreshProfiles reads the autoscaled sets' profiles now and every refresh_minutes. A read that fails keeps the
// profiles the last one gave; with none yet, each hour keeps the static config.
func (l *Listener) refreshProfiles(ctx context.Context, api metricsAPI) {
	for {
		cfg := l.config()
		var sets []string
		for _, d := range l.dsets {
			if cfg.Auto.On(d.spec.Label) {
				sets = append(sets, d.spec.Name)
			}
		}
		if len(sets) > 0 {
			rctx, cancel := context.WithTimeout(ctx, time.Minute)
			got, err := readProfiles(rctx, api, sets, cfg.Auto, time.Now())
			cancel()
			if err != nil {
				slog.Error("autoscale profile read: the last profile holds", "err", err.Error())
			} else {
				l.mu.Lock()
				for s, p := range got {
					l.profiles[s] = p
				}
				l.mu.Unlock()
				for s, p := range got {
					slog.Info("autoscale profile", "set", s, "days", p.Days, "floor", fmt.Sprint(p.Floor[:]), "reserve", fmt.Sprint(p.Reserve[:]), "known", fmt.Sprint(p.Known[:]))
				}
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(cfg.Auto.refresh()):
		}
	}
}

func maxTime(a, b time.Time) time.Time {
	if a.After(b) {
		return a
	}
	return b
}

// profile is the set's last profile, or nil before the first read.
func (l *Listener) profile(set string) *Profile {
	l.mu.Lock()
	defer l.mu.Unlock()
	if p, ok := l.profiles[set]; ok {
		return &p
	}
	return nil
}
