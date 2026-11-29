package main

import (
	"context"
	"log/slog"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
)

// A hibernated machine starts only in its own zone and on its own type, so when EC2 has no capacity there for that type
// a resume is refused (InsufficientInstanceCapacity) with nothing wrong with the sleeper. Production, Nov 28 17:22-17:23Z:
// 14 of 16 superci-8cpu resumes were refused so (us-east-2 8 of 8, us-east-1 6 of 8), each sleeper was ended as refused,
// and 8 of 102 hand-offs counted as fallbacks. Now such a sleeper is kept, its pool (region, zone, type) cools for iceCool
// so the next draws go to other pools, and the job it was drawn for is owed a cold launch as before.

// iceCool is how long a pool EC2 refused for capacity is passed over by Draw and the spread refill. A zone's shortage for
// one type comes and goes over minutes (Nov 28: us-east-2 refused at 17:22:13Z, us-east-1 at 17:23:37-39Z, and cold
// launches, which may take any zone, kept placing); a draw into a cooled pool would cost a call and a cold launch for
// nothing, and a sleeper kept cooled too long only waits (it stays under its age, hibage.go). 10 minutes is past such a
// spell, and well inside a sleeper's 7 to 8 hours. A start that succeeds in the pool, or a machine CreateFleet places in
// it, ends the cooling at once.
const iceCool = 10 * time.Minute

// capacityShort says whether EC2 refused a start for its capacity in the machine's pool, read through the SDK's retries
// ("exceeded maximum number of attempts, 3, ... InsufficientInstanceCapacity").
func capacityShort(err error) bool { return capacityCode(errCode(err)) }

// capacityCode says whether an EC2 error code is a shortage of capacity in the pool asked.
func capacityCode(code string) bool {
	switch code {
	case "InsufficientInstanceCapacity", "InsufficientCapacity", "Unsupported":
		return true
	}
	return false
}

// fleetShortForCapacity says whether a CreateFleet that started fewer than asked did so for capacity: it answered, and
// gave a capacity code for some of what it did not start. A call refused outright (a throttle, a permission, a template)
// or a fleet error of another code says nothing about the pool's capacity, and cooling the pool would also keep Draw off
// its sleepers for iceCool.
func fleetShortForCapacity(errs map[string]int, err error) bool {
	if err != nil {
		return false
	}
	for code := range errs {
		if capacityCode(code) {
			return true
		}
	}
	return false
}

// An account's vCPU quota is not a pool's shortage. EC2 refuses a launch or a start past it (VcpuLimitExceeded; the older
// per-type InstanceLimitExceeded; MaxSpotInstanceCountExceeded for spot) with nothing wrong with the sleeper, as it does
// for capacity, so a sleeper whose resume it refused is kept and the job owed a cold launch. But the quota is the
// region's, for the instance family's bucket (the standard bucket holds A, C, D, H, I, M, R, T and Z), not a zone's or a
// type's: a resume in another zone, or of another type of the bucket, would be refused the same, one call and one wasted
// draw each. So it cools the region's whole bucket (quotaKey) for iceCool, and Draw and the spread refill pass over it.

// quotaCode says whether an EC2 error code is the account's quota on instances, for a launch or a start.
func quotaCode(code string) bool {
	switch code {
	case "VcpuLimitExceeded", "InstanceLimitExceeded", "MaxSpotInstanceCountExceeded":
		return true
	}
	return false
}

// quotaShort says whether EC2 refused a start for the account's quota (read through the SDK's retries, as capacityShort).
func quotaShort(err error) bool { return quotaCode(errCode(err)) }

// fleetShortForQuota says whether a CreateFleet came back refused for the account's quota: as the call's own error or as
// the fleet's error for what it did not start.
func fleetShortForQuota(errs map[string]int, err error) bool {
	if quotaShort(err) {
		return true
	}
	for code := range errs {
		if quotaCode(code) {
			return true
		}
	}
	return false
}

// quotaClass is the quota bucket of an instance type, by its family: "m8azn.3xlarge" and "r8a.2xlarge" are both the
// standard (A, C, D, H, I, M, R, T, Z) bucket, G and VT share one, and the other families have their own.
func quotaClass(typ string) string {
	fam, _, _ := strings.Cut(typ, ".")
	if i := strings.IndexAny(fam, "0123456789-"); i >= 0 {
		fam = fam[:i]
	}
	switch fam {
	case "vt":
		return "g"
	case "f", "g", "p", "x", "u", "inf", "trn", "dl", "hpc", "mac":
		return fam
	}
	if fam != "" && strings.Contains("acdhimrtz", fam[:1]) {
		return "standard"
	}
	return fam
}

// quotaKey is the cooling of a region's quota bucket, held in iceUntil beside the pools: a zone "*" no pool has.
func quotaKey(region, typ string) string { return region + "/*/" + quotaClass(typ) }

// iceKey is a pool a stopped machine can start in: its region, zone and type.
func iceKey(region, az, typ string) string { return region + "/" + az + "/" + typ }

// iceCooled says whether a pool is cooling at now, itself or by its region's quota bucket. The caller holds the lock.
func (st *DispatchSet) iceCooled(key string, now time.Time) bool {
	if until, ok := st.iceUntil[key]; ok && now.Before(until) {
		return true
	}
	if parts := strings.Split(key, "/"); len(parts) == 3 && parts[1] != "*" {
		until, ok := st.iceUntil[quotaKey(parts[0], parts[2])]
		return ok && now.Before(until)
	}
	return false
}

// coolPool cools a pool EC2 refused for capacity, or a region's quota bucket (quotaKey). The caller holds the lock.
func (st *DispatchSet) coolPool(key string, now time.Time) {
	if st.iceUntil == nil {
		st.iceUntil = map[string]time.Time{}
	}
	if until, cooling := st.iceUntil[key]; !cooling || !now.Before(until) {
		if strings.Contains(key, "/*/") {
			slog.Warn("quota cooled: EC2 refused for the account's quota", "set", st.spec.Name, "region_bucket", key, "for", iceCool.String())
		} else {
			slog.Warn("pool cooled: EC2 has no capacity in it", "set", st.spec.Name, "pool", key, "for", iceCool.String())
		}
	}
	st.iceUntil[key] = now.Add(iceCool)
}

// iceClear ends a pool's cooling once EC2 placed or started a machine in it. An on-demand machine placed also shows room in
// its region's quota bucket (a spot one does not: spot has quotas of its own). The caller holds the lock.
func (st *DispatchSet) iceClear(m *Machine) {
	if len(st.iceUntil) > 0 {
		delete(st.iceUntil, iceKey(m.Region, m.AZ, m.Type))
		if m.Lifecycle != "spot" {
			delete(st.iceUntil, quotaKey(m.Region, m.Type))
		}
	}
}

// logQuota names a launch EC2 refused for the account's quota: its own line and level, for the log's readers, with no
// notification. The cooling is the callers' (spreadRegion, whose refill cools it), and the counter is ResumeQuota's.
func logQuota(set, region, step string, errs map[string]int, err error) {
	if fleetShortForQuota(errs, err) {
		slog.Warn("launch refused for the account's quota", "set", set, "region", region, "step", step, "errors", errs, "err", errString(err))
	}
}

// resumeStarted clears the pools of the resumes EC2 took.
func (st *DispatchSet) resumeStarted(ms []*Machine, refused map[string]error) {
	st.mu.Lock()
	defer st.mu.Unlock()
	for _, r := range ms {
		if _, no := refused[r.ID]; !no {
			if m := st.machines[r.ID]; m != nil {
				st.iceClear(m.Machine)
			}
		}
	}
}

// typeRank is a type's place in the size's types: Draw takes the first type's sleepers first.
func (st *DispatchSet) typeRank(typ string) int {
	if i := slices.Index(st.spec.Types, typ); i >= 0 {
		return i
	}
	return len(st.spec.Types)
}

// backMix is what the spread refill weighs: the pool's machines by pool, and the pools cooling.
func (st *DispatchSet) backMix(now time.Time) (have map[string]int, cooled map[string]bool) {
	st.mu.Lock()
	defer st.mu.Unlock()
	have, cooled = map[string]int{}, map[string]bool{}
	for _, m := range st.machines {
		if m.back && m.phase != mEnding {
			have[iceKey(m.Region, m.AZ, m.Type)]++
		}
	}
	for k := range st.iceUntil {
		if st.iceCooled(k, now) {
			cooled[k] = true
		}
	}
	return have, cooled
}

// LaunchBackSpread starts n machines for the hibernated pool spread over the size's hibernated_types and the zones: each
// region its weighted part, then the others a region's shortfall; within a region each machine goes to the pool (type,
// zone) that holds the fewest of the pool's machines (have), types in the size's order and zones in theirs on a tie, and
// a cooling pool takes none. A pool CreateFleet starts fewer in than asked (capacity) is returned among iced, to cool, and
// its shortfall goes to the others; a refusal for the account's quota returns the region's quota bucket (quotaKey) instead,
// and the rest of the refill leaves the region's pools of that bucket.
func (sf *SetFleet) LaunchBackSpread(ctx context.Context, round string, n int, have map[string]int, cooled map[string]bool) (got []*Machine, iced []string) {
	counts := map[string]int{}
	for k, v := range have {
		counts[k] = v
	}
	skip := map[string]bool{}
	for k := range cooled {
		skip[k] = true
	}
	want := sf.fleet.split(n)
	short := map[string]int{}
	for _, r := range sf.fleet.regions {
		g, ic := sf.spreadRegion(ctx, r, want[r.Name], round, counts, skip)
		got, iced = append(got, g...), append(iced, ic...)
		short[r.Name] = want[r.Name] - len(g)
	}
	for _, r := range sf.fleet.regions { // a region's shortfall, asked of the others (its own pools were asked in spreadRegion)
		for _, other := range sf.fleet.regions {
			if other != r && short[r.Name] > 0 {
				g, ic := sf.spreadRegion(ctx, other, short[r.Name], round+"-for-"+r.Name, counts, skip)
				got, iced = append(got, g...), append(iced, ic...)
				short[r.Name] -= len(g)
			}
		}
	}
	if left := n - len(got); left > 0 {
		slog.Warn("hibernated launch short", "set", sf.spec.Name, "round", round, "asked", n, "short", left, "spread", true)
	}
	return got, iced
}

// spreadPool is one pool of a region the spread refill can launch in.
type spreadPool struct {
	key, az, typ string
	override     ec2types.FleetLaunchTemplateOverridesRequest
}

// spreadRegion launches k machines over a region's pools, filling the emptiest first (counts, which it updates), asking
// each pool its share in one CreateFleet, all at once, and the shortfall of the pools that came up short of the others.
func (sf *SetFleet) spreadRegion(ctx context.Context, r *Region, k int, round string, counts map[string]int, skip map[string]bool) (got []*Machine, iced []string) {
	sr := sf.regions[r.Name]
	if r.refused != "" || k <= 0 || sr == nil {
		return nil, nil
	}
	azOf := map[string]string{}
	for az, subnet := range r.subnets {
		azOf[subnet] = az
	}
	var pools []spreadPool
	for _, typ := range sf.spec.HibernatedTypes {
		if _, ok := sr.hib[typ]; !ok {
			continue
		}
		for _, o := range sr.poolsOf([]string{typ}) {
			az := azOf[aws.ToString(o.SubnetId)]
			pools = append(pools, spreadPool{key: iceKey(r.Name, az, typ), az: az, typ: typ, override: o})
		}
	}
	for pass := 0; k > 0 && pass < 3; pass++ {
		ask := map[int]int{}
		for range k {
			best := -1
			for i, p := range pools {
				if !skip[p.key] && !skip[quotaKey(r.Name, p.typ)] && (best < 0 || counts[p.key] < counts[pools[best].key]) {
					best = i
				}
			}
			if best < 0 {
				break
			}
			ask[best]++
			counts[pools[best].key]++
		}
		if len(ask) == 0 {
			break
		}
		var mu sync.Mutex
		var wg sync.WaitGroup
		for i, a := range ask {
			p := pools[i]
			wg.Add(1)
			go func() {
				defer wg.Done()
				ht := sr.hib[p.typ]
				token := clientToken(sf.spec.Name, round, "hib-spread-"+p.typ+"-"+p.az+"-"+strconv.Itoa(pass), r.Name, 0)
				started := time.Now()
				ms, errs, _, err := sf.createFleet(ctx, r, a, ec2types.DefaultTargetCapacityTypeOnDemand, token, round, []ec2types.FleetLaunchTemplateOverridesRequest{p.override}, &ht)
				slog.Info("fleet", "set", sf.spec.Name, "region", r.Name, "step", "hib-spread", "pool", p.key, "round", round, "asked", a, "got", len(ms),
					"ms", time.Since(started).Milliseconds(), "errors", errs, "err", errString(err), "token", token, "hibernated", true)
				tlLaunched(sf.spec.Name, round, "hib-spread", started, ms)
				for _, m := range ms {
					m.Hib, m.RootGB, m.Born, m.Image = true, ht.rootGB, m.Launched, r.image
					if m.AZ == "" {
						m.AZ = p.az
					}
				}
				mu.Lock()
				defer mu.Unlock()
				got = append(got, ms...)
				k -= len(ms)
				if len(ms) < a {
					counts[p.key] -= a - len(ms)
					skip[p.key] = true // not asked again this refill, whatever the reason
					switch {
					case fleetShortForQuota(errs, err):
						skip[quotaKey(r.Name, p.typ)] = true
						iced = append(iced, quotaKey(r.Name, p.typ))
					case fleetShortForCapacity(errs, err):
						iced = append(iced, p.key)
					}
				}
			}()
		}
		wg.Wait()
	}
	return got, iced
}

// SetDraw turns the pool's draws on or off (POST /override draw=on|off). With draws off a burst's deficits are all cold
// launches, which may take any zone and type, while the pool sleeps on and refills: the burst revert's switch, which keeps
// the pins (Nov 28 17:23Z: raising them instead forced a mass resume into a type with no capacity). A set that keeps no
// pool has nothing to switch. Like a pin it is in memory, so a restart turns draws on again.
func (st *DispatchSet) SetDraw(on bool) {
	st.mu.Lock()
	defer st.mu.Unlock()
	if st.hibernated == 0 {
		return
	}
	if st.drawOff == on {
		slog.Warn("hibernated pool draws switched", "set", st.spec.Name, "draw", on)
	}
	st.drawOff = !on
}
