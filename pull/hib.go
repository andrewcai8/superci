package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math/rand/v2"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/ec2"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
	"github.com/aws/smithy-go"
)

// A dispatch set's hibernated pool (SizeConfig.Hibernated) stands behind its running pool. Each hand-off orders a
// replacement; with no hibernated pool that is a cold launch, ready about 47 s later (28.9 s of it hydration), and at
// unit-tests' 100 legs a minute a running pool of 60 drains. A hibernated machine was booted, hydrated and pinned, then
// hibernated: StartInstances brings it back in about 10 s with its page cache and pin, and while it sleeps it costs its
// volume only. So a hand-off resumes one, and the hibernated pool is refilled by cold launches in the background.
//
// A machine of the pool (dmachine.back) is never the running pool's supply: live() leaves it out until it is drawn.
//   - Launched by BackDeficit's rounds (LaunchBack: on demand, the size's types in order, every zone), it boots as any
//     dispatch machine does and asks /work. Unless a job is waiting then, it is not put in the idle queue: it is
//     mHibernating, and the back pool's loop asks EC2 to hibernate it (Fleet.Hibernate). Its connection is left to break
//     when it sleeps; a /work it sends meanwhile is answered 503, so its agent asks again later.
//   - Once EC2 lists it stopped it is mHibernated: it may be resumed.
//   - Draw takes the oldest for the running pool's deficit before Deficit launches cold: each is drawn (back false),
//     mResuming, counted as supply as a booting machine is, and started (Fleet.Start). Its agent sees that it slept and
//     asks /work at once (agent.py), which puts it in the idle queue as a waiting machine.
//   - A resume EC2 refuses, or one whose machine has not asked /work within resumeLate, is ended: it stops counting, and
//     the next Plan launches cold for it (st.owed), never another resume. A hibernation EC2 refuses, or that EC2 has not finished within parkLate,
//     ends its machine too.
//   - A restart adopts what the first listing shows (adoptParked): stopped asleep, stopping hibernating, and running or
//     pending on its first launch with no job reattached a refill still booting, which parks at /work even with a job
//     waiting (the process before may have asked its hibernation). A machine resumed before, or whose resume is unknown,
//     is a running machine of the set.

const (
	// resumeLate is how long a resumed machine has to ask /work. The lab's resumes of hydrated, pinned machines on
	// 1,000 MiB/s roots were ready (ssh) at 10.6 s; across 100 resumes a minute ready was p90 14.2 s and at most 22.0 s
	// (23.6 s from the first try when throttled), and the agent asks within a second of waking. 30 s is past every one
	// of those with room for the call's own retries, and a late one costs a cold launch on top: about 77 s for a job that
	// had no other machine, against a cold launch's 47 s.
	resumeLate = 30 * time.Second
	// parkLate is how long EC2 has to list a machine stopped after it took the hibernation: the lab's took 7 to 36 s.
	parkLate = 3 * time.Minute
	// hibReady is how long after its launch EC2 may still refuse a machine's hibernation as "not ready to hibernate yet":
	// the lab's pilots were refused at 1m41s and taken by 2m06s and by 3m53s. Until then that refusal is asked again,
	// parkRetry after the first and twice as long each time after, up to a minute.
	hibReady  = 6 * time.Minute
	parkRetry = 15 * time.Second
	// hibSoon is how long after its launch a machine is first asked to hibernate: EC2 refuses every machine younger than
	// its first-launch window, which the Nov 28 replay fits at 90 s (superci-4cpu) and 98 s (superci-8cpu) (replaycal,
	// inferred; the lab's pilots were refused at 1m41s). A refill asks /work about 45 s after its launch, so asking it then
	// only earns a refusal. Past hibSoon a machine EC2 still refuses is split out of its batch (hibernate).
	hibSoon = 90 * time.Second
	// parkSplits is the most calls a batch's not-ready split makes in one park after its first: enough to halve a batch of
	// powerBatch down to one machine on both sides when EC2's message names none.
	parkSplits = 12
	// The hibernation breaker (BackDeficit): hibProbe hibernations failed with none done inside hibWindow stop the pool's
	// launches for hibWindow, and until a machine of the pool has gone to sleep it keeps at most hibProbe alive. A
	// refusal for every machine (the listener's role denied StopInstances, a type that cannot hibernate) then costs about
	// hibProbe boots a window, some minutes of an on-demand machine each, not the pool's H a cycle; three tell a systemic
	// refusal from one bad machine, and the pool's own refill takes about 3 minutes from launch to its first sleep.
	hibProbe  = 3
	hibWindow = 10 * time.Minute
	// powerParallel is how many one-machine calls a refused batch is asked again in at once.
	powerParallel = 8
	// The hibernated machines' root by default (hibernated_mbps 0): hibernation writes their memory to it, and a resume
	// reads it back at the volume's throughput (hydrated and pinned: 20 to 22 s at 250 MiB/s, 10.6 s at 1,000 MiB/s and
	// 4,000 IOPS). hibVolume says what a size's gets.
	hibIOPS = 4000
	hibMBps = 1000
	// resumeSoon is how soon a resume brings a machine: with autoscaling a waiting job a booting machine reaches sooner
	// draws no sleeper (toResume). Between the lab's 10.6 s at 1,000 MiB/s and 20 to 22 s at 250.
	resumeSoon = 20 * time.Second
	// launchDefault is a cold launch to /work until the set has timed eight of its own (meter.launchTime): 47 s, Nov 28.
	launchDefault = 47 * time.Second
	// powerBatch is the most machines one StartInstances or StopInstances names; one call with 100 was taken in 2.7 s.
	powerBatch = 50
)

// hibTemplate is the launch template a hibernated pool's machines of one type launch from in a region.
type hibTemplate struct {
	template, version string
	rootGB            int
	hash              string            // what the data of version boots (bootHash)
	versions          map[string]string // the template's newest versions by number, and what each boots: how a sleeper's version is judged (SetFleet.boots)
}

// typesAPI is the call that reads a type's memory and whether it hibernates, so a test can stand in for EC2.
type typesAPI interface {
	DescribeInstanceTypes(ctx context.Context, in *ec2.DescribeInstanceTypesInput, opts ...func(*ec2.Options)) (*ec2.DescribeInstanceTypesOutput, error)
}

// powerAPI is the calls that hibernate and resume machines, so a test can stand in for EC2.
type powerAPI interface {
	StartInstances(ctx context.Context, in *ec2.StartInstancesInput, opts ...func(*ec2.Options)) (*ec2.StartInstancesOutput, error)
	StopInstances(ctx context.Context, in *ec2.StopInstancesInput, opts ...func(*ec2.Options)) (*ec2.StopInstancesOutput, error)
}

// hibRootGB is a hibernated machine's root: its memory, which hibernation writes there, and the size's disk.
func hibRootGB(memMiB int64, diskGB int) int { return int((memMiB+1023)/1024) + diskGB }

// hibVolume is the IOPS and throughput (MiB/s) of a hibernated pool's root: hibernated_mbps, 1,000 by default, with
// 4,000 IOPS at 1,000 MiB/s and gp3's 3,000 below it (at most 0.25 MiB/s for each IOPS: 750 MiB/s takes 3,000).
func (s SetSpec) hibVolume() (iops, mbps int) {
	if s.HibMBps == 0 || s.HibMBps == hibMBps {
		return hibIOPS, hibMBps
	}
	return max(3000, 4*s.HibMBps), s.HibMBps
}

// hibTemplateData is a hibernated pool's template for one type: the set's machines' data, with an encrypted root of
// rootGB at the size's hibVolume, launched able to hibernate. Only these machines get that volume: every other
// machine of the set keeps the size's own.
func hibTemplateData(r *Region, userData, group string, rootGB int, spec SetSpec, tags []ec2types.Tag) *ec2types.RequestLaunchTemplateData {
	d := templateData(r, userData, group, rootGB, spec, tags)
	iops, mbps := spec.hibVolume()
	d.BlockDeviceMappings = []ec2types.LaunchTemplateBlockDeviceMappingRequest{{DeviceName: aws.String(r.root), Ebs: &ec2types.LaunchTemplateEbsBlockDeviceRequest{
		VolumeSize: aws.Int32(int32(rootGB)), VolumeType: ec2types.VolumeTypeGp3, Iops: aws.Int32(int32(iops)), Throughput: aws.Int32(int32(mbps)),
		Encrypted: aws.Bool(true), DeleteOnTermination: aws.Bool(true)}}}
	d.HibernationOptions = &ec2types.LaunchTemplateHibernationOptionsRequest{Configured: aws.Bool(true)}
	return d
}

// imageRootGiB is the size of the image's root snapshot, read once from DescribeImages.
func imageRootGiB(ctx context.Context, api imageAPI, image, root string) (int64, error) {
	out, err := api.DescribeImages(ctx, &ec2.DescribeImagesInput{ImageIds: []string{image}})
	if err != nil {
		return 0, err
	}
	for _, img := range out.Images {
		for _, b := range img.BlockDeviceMappings {
			if aws.ToString(b.DeviceName) == root && b.Ebs != nil && aws.ToInt32(b.Ebs.VolumeSize) > 0 {
				return int64(aws.ToInt32(b.Ebs.VolumeSize)), nil
			}
		}
	}
	return 0, fmt.Errorf("image %s lists no snapshot for its root %s", image, root)
}

// bootUnit is what a hibernated pool's user data runs first (hibUserData). RunsOn's image runs user data in cloud-init's
// config stage (scripts_user is a cloud_config_module), and boot.sh never ends, so neither does the stage; the image's
// hibinit-agent.service is After=cloud-config.service, so it never starts, makes no swap file, and nothing hibernates
// (labhib/RESULTS.md, Defect 1). So boot.sh runs as its own unit, superci-boot, and the config stage ends. The unit gets
// what boot.sh has under cloud-init: this shell's environment, file mode mask and limits, and the TasksMax and Delegate
// of the unit this shell runs in (cloud-config.service). It runs boot.sh once, and only there: a second run of the user
// data (cloud-final, or anything else), or one that finds the unit, logs and ends; a systemd-run that fails logs and ends
// with a failure, never running boot.sh in this shell, so the machine never asks /work and is ended as one with no
// connection. The set's own template has none of this: every other machine boots as it does on main.
const bootUnit = `# superci-boot (pull/hib.go, bootUnit): a hibernated pool's machine runs boot.sh as its own unit, once.
if [ -z "${SUPERCI_BOOT_UNIT:-}" ]; then
  superci_boot_say() { echo "superci-boot: $*" >&2; logger -t superci-boot -- "$*" 2> /dev/null || :; }
  if systemctl list-units --all --plain --no-legend superci-boot.service 2> /dev/null | grep -q . || ! mkdir /var/lib/superci-boot 2> /dev/null; then
    superci_boot_say "boot.sh was already started: not run again"
    exit 0
  fi
  superci_boot_args=(--quiet --no-block --unit=superci-boot --setenv=SUPERCI_BOOT_UNIT=1 -p "UMask=$(umask)")
  # limit <systemd name> <ulimit flag> <suffix>: this shell's soft and hard limit, as systemd takes it.
  superci_boot_limit() {
    local s h
    s=$(ulimit -S "$2") && h=$(ulimit -H "$2") || return 0
    [ "$s" = unlimited ] && s=infinity || s=$s$3
    [ "$h" = unlimited ] && h=infinity || h=$h$3
    superci_boot_args+=(-p "Limit$1=$s:$h")
  }
  superci_boot_limit NOFILE -n ""; superci_boot_limit NPROC -u ""; superci_boot_limit MEMLOCK -l K; superci_boot_limit STACK -s K
  superci_boot_limit CORE -c K; superci_boot_limit FSIZE -f K; superci_boot_limit DATA -d K; superci_boot_limit AS -v K
  superci_boot_limit RSS -m K; superci_boot_limit CPU -t ""; superci_boot_limit SIGPENDING -i ""; superci_boot_limit MSGQUEUE -q ""
  superci_boot_limit LOCKS -x ""; superci_boot_limit RTTIME -R ""
  superci_boot_unit=$(sed -n 's|^0::.*/\([^/]*\.service\)$|\1|p' /proc/self/cgroup)
  for superci_boot_p in TasksMax Delegate; do
    superci_boot_v=$([ -n "$superci_boot_unit" ] && systemctl show -P "$superci_boot_p" "$superci_boot_unit" 2> /dev/null)
    [ -n "$superci_boot_v" ] && superci_boot_args+=(-p "$superci_boot_p=$superci_boot_v")
  done
  while IFS= read -r -d '' superci_boot_kv; do
    case ${superci_boot_kv%%=*} in _ | SHLVL | PWD | OLDPWD | INVOCATION_ID | JOURNAL_STREAM | SYSTEMD_EXEC_PID | BASH_FUNC_* | SUPERCI_BOOT_UNIT) continue ;; esac
    superci_boot_args+=("--setenv=$superci_boot_kv")
  done < <(env -0)
  if systemd-run "${superci_boot_args[@]}" /bin/bash "$0"; then
    exit 0
  fi
  superci_boot_say "systemd-run failed: boot.sh is not run (never in this shell)"
  exit 1
fi
`

// hibDiskLine is the line of boot.sh's disk() that sizes the pre-read by the root, and hibDisk what a hibernated pool's
// script has there: on a machine launched able to hibernate, the image grows the root before boot.sh runs
// (superci-hibinit-prepare), so the pre-read is the image's root snapshot less the root partition's start, which growing
// never moves. A start that cannot be read leaves ROOT_BYTES unset, and preread() then reads nothing.
const hibDiskLine = `  ROOT_BYTES=$(lsblk -bndo SIZE "$root")`

func hibDisk(gib int64) string {
	return fmt.Sprintf(`  start=$(cat "/sys/class/block/${root##*/}/start") && ROOT_BYTES=$(( %d - start * 512 )) # hib.go hibDisk: the snapshot's part`, gib<<30)
}

// hibGrowLine is the line of boot.sh's disk() that grows the root in the background, and hibNoGrow what a hibernated
// pool's script has there. On such a machine the image's superci-hibinit-prepare (hibinit-agent's ExecStartPre) grows the
// root, and with boot.sh out of the config stage it starts as boot.sh does: two on-line resize2fs at once fail one with
// "Device or resource busy", and when the agent's fails it makes no swap file and the machine never hibernates (the #97
// lab, run 1 of the final code: 2 of 5 machines). So the image's step is the root's one grower there.
const (
	hibGrowLine = `  ( growpart "/dev/$(lsblk -no PKNAME "$root")" "${root##*[!0-9]}" && resize2fs "$root" ) > /dev/null 2>&1 &`
	hibNoGrow   = `  : # hib.go hibNoGrow: the image's superci-hibinit-prepare grows the root (one grower; two at once fail one)`
)

// hibUserData is the set's boot script as a hibernated pool's machines run it: as its own unit (bootUnit), with its
// pre-read sized to the image's root snapshot of gib GiB (hibDisk), and with the image's step its root's one grower
// (hibNoGrow). The set's own template keeps the script unchanged.
func hibUserData(script string, gib int64) (string, error) {
	const shebang = "#!/bin/bash\n"
	if !strings.HasPrefix(script, shebang) || strings.Count(script, hibDiskLine) != 1 || strings.Count(script, hibGrowLine) != 1 {
		return "", errors.New("the boot script does not start with #!/bin/bash, or lacks the one line of disk() that sizes the pre-read or the one that grows the root")
	}
	script = strings.Replace(strings.Replace(script, hibDiskLine, hibDisk(gib), 1), hibGrowLine, hibNoGrow, 1)
	return shebang + bootUnit + strings.TrimPrefix(script, shebang), nil
}

// hibTemplateName is the hibernated pool's template of one type.
func hibTemplateName(deployment, set, typ string) string {
	return templateName(deployment, set) + "-hib-" + typ
}

// ensureHibTemplates makes the hibernated pool's template of each of the set's types the region offers and EC2 can
// hibernate, its root sized to the type's memory.
func (sr *setRegion) ensureHibTemplates(ctx context.Context, api templateAPI, types typesAPI, images imageAPI, r *Region, deployment, userData, group string, spec SetSpec, tags []ec2types.Tag) error {
	var offered []string
	for _, t := range spec.Types {
		if len(sr.poolsOf([]string{t})) > 0 {
			offered = append(offered, t)
		}
	}
	if len(offered) == 0 {
		return errors.New("no type offered")
	}
	out, err := types.DescribeInstanceTypes(ctx, &ec2.DescribeInstanceTypesInput{InstanceTypes: toTypes(offered)})
	if err != nil {
		return err
	}
	gib, err := imageRootGiB(ctx, images, r.image, r.root)
	if err != nil {
		return err
	}
	if userData, err = hibUserData(userData, gib); err != nil {
		return err
	}
	sr.hib = map[string]hibTemplate{}
	for _, it := range out.InstanceTypes {
		t := string(it.InstanceType)
		if !aws.ToBool(it.HibernationSupported) || it.MemoryInfo == nil {
			slog.Warn("type cannot hibernate: the hibernated pool launches none of it", "set", spec.Name, "region", r.Name, "type", t)
			continue
		}
		gb := hibRootGB(aws.ToInt64(it.MemoryInfo.SizeInMiB), spec.DiskGB)
		ht := &setRegion{}
		if err := ht.ensureData(ctx, api, hibTemplateName(deployment, spec.Name, t), hibTemplateData(r, userData, group, gb, spec, tags), tags); err != nil {
			return fmt.Errorf("%s: %w", t, err)
		}
		sr.hib[t] = hibTemplate{template: ht.template, version: ht.version, rootGB: gb, hash: ht.hash, versions: ht.versions}
	}
	if len(sr.hib) == 0 {
		return errors.New("no type of the size can hibernate")
	}
	return nil
}

// LaunchBack starts n machines for the hibernated pool, on demand: EC2 stops no one-time spot machine, and Fleet
// instant spot is one-time. Each type is asked in the size's order (one type an ask, as Launch's on-demand asks are),
// across every zone of a region, each region its weighted part and then the others its shortfall. A zone with no
// capacity does not stall it: askBack asks again without the pools EC2 named.
func (sf *SetFleet) LaunchBack(ctx context.Context, round string, n int) []*Machine {
	var got []*Machine
	for _, t := range sf.spec.Types {
		if left := n - len(got); left > 0 {
			got = append(got, sf.backAcross(ctx, round, "hib-"+t, left, t)...)
		}
	}
	if left := n - len(got); left > 0 {
		slog.Warn("hibernated launch short", "set", sf.spec.Name, "round", round, "asked", n, "short", left)
	}
	return got
}

// backAcross asks each region for its weighted part of n machines of one type, then the other regions for a
// region's shortfall.
func (sf *SetFleet) backAcross(ctx context.Context, round, step string, n int, typ string) []*Machine {
	var got []*Machine
	want := sf.fleet.split(n)
	short := map[string]int{}
	var mu sync.Mutex
	var wg sync.WaitGroup
	for _, r := range sf.fleet.regions {
		wg.Add(1)
		go func() {
			defer wg.Done()
			m := sf.askBack(ctx, r, want[r.Name], round, step, typ)
			mu.Lock()
			got = append(got, m...)
			short[r.Name] = want[r.Name] - len(m)
			mu.Unlock()
		}()
	}
	wg.Wait()
	for _, r := range sf.fleet.regions {
		for _, other := range sf.fleet.regions {
			if other != r && short[r.Name] > 0 {
				m := sf.askBack(ctx, other, short[r.Name], round, step+"-for-"+r.Name, typ)
				got = append(got, m...)
				short[r.Name] -= len(m)
			}
		}
	}
	return got
}

// askBack asks one region for n machines of one type for the hibernated pool, every zone's pool in one CreateFleet.
// What EC2 could not start in a pool it names (InsufficientInstanceCapacity in a zone) is asked again of the pools left,
// until n started, no pool is left, or EC2 named none: the lab saw bulk launches refused in two zones while others
// had room.
func (sf *SetFleet) askBack(ctx context.Context, r *Region, n int, round, step, typ string) []*Machine {
	sr := sf.regions[r.Name]
	if r.refused != "" || n <= 0 || sr == nil {
		return nil
	}
	ht, ok := sr.hib[typ]
	if !ok {
		return nil
	}
	pools := sr.poolsOf([]string{typ})
	var got []*Machine
	for try := 0; n > len(got) && len(pools) > 0; try++ {
		k := min(n-len(got), chunk)
		token := clientToken(sf.spec.Name, round, step+"-"+strconv.Itoa(try), r.Name, 0)
		started := time.Now()
		ms, errs, failed, err := sf.createFleet(ctx, r, k, ec2types.DefaultTargetCapacityTypeOnDemand, token, round, pools, &ht)
		slog.Info("fleet", "set", sf.spec.Name, "region", r.Name, "step", step, "round", round, "part", try, "asked", k, "got", len(ms),
			"ms", time.Since(started).Milliseconds(), "errors", errs, "err", errString(err), "token", token, "hibernated", true)
		tlLaunched(sf.spec.Name, round, step, started, ms)
		for _, m := range ms {
			m.Hib, m.RootGB, m.Born, m.Image = true, ht.rootGB, m.Launched, r.image
		}
		got = append(got, ms...)
		left := slices.DeleteFunc(slices.Clone(pools), func(p ec2types.FleetLaunchTemplateOverridesRequest) bool {
			return slices.Contains(failed, aws.ToString(p.SubnetId))
		})
		if err != nil || len(left) == len(pools) {
			break
		}
		pools = left
	}
	return got
}

// hibTags is the instance tags of a hibernated pool's machine: the set's, its round's, and its root's size.
func hibTags(t *hibTemplate) []ec2types.Tag {
	if t == nil {
		return nil
	}
	return []ec2types.Tag{{Key: aws.String(tagHib), Value: aws.String(strconv.Itoa(t.rootGB))}}
}

// clientToken is a CreateFleet call's ClientToken, unique to this set, round, step, region and part.
func clientToken(set, round, step, region string, part int) string {
	return tokenOf(fmt.Sprintf("%s/%s/%s/%s/%d", set, round, step, region, part))
}

// Start resumes hibernated machines of one region, and Hibernate hibernates running ones: powerCall's pacing for each.
// Each returns the machines EC2 refused, with why.
func (f *Fleet) Start(ctx context.Context, region string, ids []string) map[string]error {
	return f.powerCall(ctx, region, ids, func(ctx context.Context, r *Region, batch []string) error {
		_, err := r.power.StartInstances(ctx, &ec2.StartInstancesInput{InstanceIds: batch})
		return err
	})
}

func (f *Fleet) Hibernate(ctx context.Context, region string, ids []string) map[string]error {
	return f.powerCall(ctx, region, ids, func(ctx context.Context, r *Region, batch []string) error {
		_, err := r.power.StopInstances(ctx, &ec2.StopInstancesInput{InstanceIds: batch, Hibernate: aws.Bool(true)})
		return err
	})
}

// powerCall makes call for ids, at most powerBatch a call. A throttle (RequestLimitExceeded) or EC2's own fault is
// asked again after a jittered wait that doubles from f.powerWait (250 ms) up to 4 s, until ctx ends: of 100 starts
// fired at once in the lab 55 were throttled, and every one went through on its retries, so a throttle never drops a
// machine. A batch refused for any other reason is asked again one machine a call, so a machine in a wrong state fails
// only itself. It returns each machine that did not go through, with why.
func (f *Fleet) powerCall(ctx context.Context, region string, ids []string, call func(context.Context, *Region, []string) error) map[string]error {
	failed := map[string]error{}
	r := f.Region(region)
	if r == nil || r.power == nil {
		for _, id := range ids {
			failed[id] = fmt.Errorf("no region %q", region)
		}
		return failed
	}
	base := f.powerWait
	if base <= 0 {
		base = 250 * time.Millisecond
	}
	try := func(batch []string) error {
		for wait := base; ; wait = min(2*wait, 4*time.Second) {
			err := call(ctx, r, batch)
			if err == nil || !retryable(err) {
				return err
			}
			select {
			case <-ctx.Done():
				return fmt.Errorf("%w (last: %v)", ctx.Err(), err)
			case <-time.After(wait/2 + rand.N(wait/2+1)):
			}
		}
	}
	var mu sync.Mutex
	for i := 0; i < len(ids); i += powerBatch {
		batch := ids[i:min(len(ids), i+powerBatch)]
		err := try(batch)
		switch {
		case err == nil:
		// A not-ready refusal is EC2's word on a machine's age, not a fault of the call: no call per machine (hibernate
		// splits the batch by EC2's message and the machines' ages).
		case len(batch) > 1 && ctx.Err() == nil && !notReady(err) && !noAnswer(err):
			sem := make(chan struct{}, powerParallel)
			var wg sync.WaitGroup
			for _, id := range batch {
				wg.Add(1)
				sem <- struct{}{}
				go func() {
					defer func() { <-sem; wg.Done() }()
					if err := try([]string{id}); err != nil {
						mu.Lock()
						failed[id] = err
						mu.Unlock()
					}
				}()
			}
			wg.Wait()
		case len(batch) > 1 && !notReady(err) && !noAnswer(err):
			// Refused as a batch with no time left to ask one machine a call: which machine EC2 refused is unknown.
			for _, id := range batch {
				failed[id] = fmt.Errorf("%w: its batch was refused (%v) and there was no time to ask it alone", context.DeadlineExceeded, err)
			}
		default:
			for _, id := range batch {
				failed[id] = err
			}
		}
	}
	return failed
}

// noAnswer says whether a machine's call ended before EC2 answered for it (its context ended): EC2 did not refuse
// it, so it is not ended; it is asked again.
func noAnswer(err error) bool {
	return errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled)
}

// errCode is an EC2 error's code, or "" when it is not one.
func errCode(err error) string {
	var ae smithy.APIError
	if errors.As(err, &ae) {
		return ae.ErrorCode()
	}
	return ""
}

// backLive is the hibernated pool's machines, booting to hibernating to hibernated, and the capacity asked for it.
func (st *DispatchSet) backLive() int {
	n := 0
	for _, k := range st.backReserved {
		n += k
	}
	for _, m := range st.machines {
		if m.back && m.phase != mEnding {
			n++
		}
	}
	return n
}

// backTarget is the hibernated pool the set keeps: none past the hard stop, so the bill stops growing. With
// autoscaling it is the hour's reserve (SetAuto), at most hibernated.
func (st *DispatchSet) backTarget() int {
	if st.stopped {
		return 0
	}
	if st.auto {
		return min(st.hibernated, st.reserve)
	}
	return st.hibernated
}

// toResume is how many sleepers Draw may resume now: the running pool's whole deficit, or with autoscaling only the
// jobs waiting that no machine will reach sooner than a resume (one waiting on /work, resuming, or booting and due
// within resumeSoon by the set's launch time). The rest of the deficit, the pool's own replacements, launches cold: it
// costs a boot, where a resume costs a refill's boot, its wait for EC2 to take its hibernation and the hibernation.
// The caller holds the lock.
func (st *DispatchSet) toResume(now time.Time) int {
	n := st.desired() - st.live()
	if !st.auto || n <= 0 {
		return n
	}
	launch := st.launchTime(launchDefault)
	soon := 0
	for _, m := range st.machines {
		switch {
		case m.back || m.session != nil:
		case m.phase == mWaiting, m.phase == mResuming:
			soon++
		case m.phase == mBooting && (!m.firstWork.IsZero() || !m.Ordered.Add(launch).After(now.Add(resumeSoon))):
			soon++
		}
	}
	return min(n, max(0, len(st.queue)-soon))
}

// BackDeficit reserves the machines to launch for the hibernated pool now. At the spend cap it launches none; the
// machines it has are kept, and resumed for the jobs superci already holds.
// While the breaker is open it launches none, and until a machine of the pool has gone to sleep it keeps at most
// hibProbe of them (hibProbe).
func (st *DispatchSet) BackDeficit(now time.Time) (round string, n int) {
	st.mu.Lock()
	defer st.mu.Unlock()
	if st.hibernated == 0 || st.capped || st.stopped || !st.ready() || now.Before(st.breakerUntil) {
		return "", 0
	}
	n = st.backTarget() - st.backLive()
	if !st.hibProven {
		n = min(n, hibProbe-st.backLive())
	}
	if n <= 0 {
		return "", 0
	}
	st.rounds++
	round = fmt.Sprintf("%s-hib-%d", st.boot, st.rounds)
	st.backReserved[round] = n
	return round, n
}

// parkFailed counts a hibernation that failed (the caller holds the lock): hibProbe of them inside hibWindow with none
// done open the breaker for hibWindow, and the pool proves itself again after.
func (st *DispatchSet) parkFailed(now time.Time, why string) {
	st.parkFails = slices.DeleteFunc(st.parkFails, func(t time.Time) bool { return now.Sub(t) > hibWindow })
	st.parkFails = append(st.parkFails, now)
	if len(st.parkFails) < hibProbe {
		return
	}
	st.breakerUntil, st.breakerErr, st.parkFails, st.hibProven = now.Add(hibWindow), why, nil, false
	slog.Error("hibernation breaker open: the hibernated pool launches nothing for a while", "set", st.spec.Name, "failures", hibProbe,
		"window", hibWindow.String(), "until", st.breakerUntil.UTC().Format(time.RFC3339), "why", why)
}

// parkDone records that a machine of the pool went to sleep (the caller holds the lock): the pool works.
func (st *DispatchSet) parkDone() {
	st.parkFails, st.hibProven = nil, true
}

// LaunchedBack ends a hibernated round's reservation: the machines EC2 started join the set as the pool's.
func (st *DispatchSet) LaunchedBack(round string, got []*Machine, now time.Time) {
	st.mu.Lock()
	defer st.mu.Unlock()
	delete(st.backReserved, round)
	for _, m := range got {
		st.iceClear(m)
		if d, ok := st.machines[m.ID]; ok {
			d.Hib, d.RootGB = true, m.RootGB
			continue
		}
		m.Ordered, m.Dispatch = now, true
		st.machines[m.ID] = &dmachine{Machine: m, since: now, back: true}
	}
}

// park takes a pool machine that came to /work for its hibernation (waiting's caller holds the lock): it is never
// in the idle queue, and its connection is left to break when it sleeps.
func (st *DispatchSet) park(m *dmachine, mw *wire, now time.Time) {
	m.wire, m.phase, m.since, m.refill = mw, mHibernating, now, false
	st.toPark = append(st.toPark, m)
}

// wanted says whether a job waits that a machine could take now.
func (st *DispatchSet) wanted(now time.Time) bool {
	return slices.ContainsFunc(st.queue, func(s *session) bool { return !now.Before(s.after) })
}

// parked says whether a machine sleeps or is going to: a /work from it is answered 503 (Dispatcher.work).
func (st *DispatchSet) parked(m *dmachine) bool {
	st.mu.Lock()
	defer st.mu.Unlock()
	return m.phase == mHibernating || m.phase == mHibernated
}

// TakeParks hands over the machines to hibernate now: those past their first-launch window (hibSoon) and not waiting out
// a not-ready refusal (Parked). A young one is never asked with the ready ones, so it cannot get their call refused.
func (st *DispatchSet) TakeParks(now time.Time) []*Machine {
	st.mu.Lock()
	defer st.mu.Unlock()
	var out []*Machine
	var later []*dmachine
	for _, m := range st.toPark {
		switch {
		case m.phase != mHibernating:
		case now.Before(m.parkAfter), now.Sub(m.Launched) < hibSoon:
			later = append(later, m)
		default:
			out = append(out, m.Machine)
		}
	}
	st.toPark = later
	return out
}

// instanceID is an instance id in an EC2 message.
var instanceID = regexp.MustCompile(`\bi-[0-9a-f]+\b`)

// notReadyNames is the instances a not-ready refusal names ("Instance i-... is not ready to hibernate yet").
func notReadyNames(err error) []string {
	if err == nil || !notReady(err) {
		return nil
	}
	return instanceID.FindAllString(err.Error(), -1)
}

// notReady says whether EC2 refused a hibernation because the machine was launched too recently.
func notReady(err error) bool {
	return errCode(err) == "UnsupportedOperation" && strings.Contains(err.Error(), "not ready to hibernate")
}

// notReadyByAge is a machine's part of a not-ready refusal that named another machine launched no later: EC2's window
// runs from the launch, so it is not ready either. It names no machine, so Parked waits it out and never ends it for it.
type notReadyByAge struct{ err error }

func (e notReadyByAge) Error() string {
	return "not ready to hibernate yet: launched no earlier than a machine EC2 named not ready"
}

func (e notReadyByAge) Unwrap() error { return e.err }

// hibernate hibernates ms, machines of one region, oldest first and at most powerBatch a call (Fleet.Hibernate). EC2
// refuses a whole StopInstances while any machine in it is not ready to hibernate, naming one (Nov 28 23:13Z: us-east-1's
// 17 to 67 refills were refused whole for 2 minutes, so none slept until the youngest was ready). So a batch it refuses
// so is split, and its ready part asked again at once:
//   - a message naming machines of the batch: those, and every machine launched no earlier than the oldest of them, are
//     not ready; the older ones are asked again;
//   - one naming none: the batch is halved, older half first, and each half asked again.
//
// Each batch splits at most parkSplits times a park; a part not asked by then keeps the refusal it was split from (Parked
// asks it again). It returns the machines EC2 refused, with why.
func hibernate(ctx context.Context, f *Fleet, region string, ms []*Machine) map[string]error {
	type part struct {
		ms  []*Machine
		err error // the refusal this part was split from
	}
	ms = slices.Clone(ms)
	slices.SortStableFunc(ms, func(a, b *Machine) int { return a.Launched.Compare(b.Launched) })
	refused := map[string]error{}
	for i := 0; i < len(ms); i += powerBatch {
		parts := []part{{ms: ms[i:min(len(ms), i+powerBatch)]}}
		for calls := 0; len(parts) > 0; calls++ {
			p := parts[0]
			parts = parts[1:]
			if calls > parkSplits {
				for _, m := range p.ms {
					refused[m.ID] = p.err
				}
				continue
			}
			ids := make([]string, len(p.ms))
			for j, m := range p.ms {
				ids[j] = m.ID
			}
			got := f.Hibernate(ctx, region, ids)
			err := got[ids[0]]
			if len(got) < len(ids) || !notReady(err) || slices.ContainsFunc(ids, func(id string) bool { return got[id].Error() != err.Error() }) {
				for id, e := range got { // taken, or refused machine by machine (powerCall)
					refused[id] = e
				}
				continue
			}
			var named []*Machine
			for _, m := range p.ms {
				if slices.Contains(notReadyNames(got[m.ID]), m.ID) {
					named = append(named, m)
				}
			}
			switch {
			case len(named) > 0:
				cut := named[0].Launched // p.ms is oldest first
				var older []*Machine
				for _, m := range p.ms {
					switch {
					case m.Launched.Before(cut):
						older = append(older, m)
					case slices.Contains(named, m):
						refused[m.ID] = got[m.ID]
					default:
						refused[m.ID] = notReadyByAge{err}
					}
				}
				if len(older) > 0 {
					parts = append(parts, part{older, err})
				}
			case len(p.ms) > 1:
				h := len(p.ms) / 2
				parts = append(parts, part{p.ms[:h], err}, part{p.ms[h:], err})
			default:
				refused[ids[0]] = err
			}
		}
	}
	return refused
}

// Parked takes in EC2's answers to the hibernations asked at now. A machine EC2 took is timed from now (parkLate). One
// refused as not ready yet is asked again later until hibReady after its launch; any other refusal, or that one past
// hibReady, ends it.
func (st *DispatchSet) Parked(now time.Time, asked []*Machine, refused map[string]error) {
	st.mu.Lock()
	defer st.mu.Unlock()
	for _, a := range asked {
		m := st.machines[a.ID]
		if m == nil || m.phase != mHibernating {
			continue
		}
		err, no := refused[a.ID]
		named := notReadyNames(err)
		switch {
		case !no:
			m.parkedAt = now
			st.counts.Parked++
		case noAnswer(err), notReady(err) && len(named) > 0 && !slices.Contains(named, a.ID):
			// EC2 did not answer for it, or refused its batch for another machine and the split ran out of calls before
			// asking it again (hibernate): it is asked again at the next park.
			m.parkAfter = time.Time{}
			st.toPark = append(st.toPark, m)
		case notReady(err) && (len(named) == 0 || now.Sub(m.Launched) < hibReady):
			// Not ready yet: this machine, or one the message does not name, which ends none (expire bounds it).
			m.parkAfter = now.Add(min(parkRetry<<m.parkTries, time.Minute))
			m.parkTries++
			st.toPark = append(st.toPark, m)
		default:
			st.counts.ParkFailed++
			st.parkFailed(now, errCode(err))
			st.end(m, "its hibernation was refused: "+errCode(err))
		}
	}
}

// Draw draws hibernated machines for the running pool's deficit, oldest first, before Deficit launches cold for the
// rest: each is resuming and counts as supply. It first ends the resumes and hibernations past their time and the
// machines asleep too long (expire), and never draws one past its age.
// The caller starts the machines it returns (resumeAll).
func (st *DispatchSet) Draw(now time.Time) []*Machine {
	st.mu.Lock()
	defer st.mu.Unlock()
	st.expire(now)
	if st.stopped || !st.ready() || st.drawOff {
		return nil // draws off: every deficit is Deficit's cold launch, and the pool sleeps on (its ages still end it)
	}
	n := st.toResume(now)
	// A resume that failed or was late is owed a cold launch, not another resume: a fault that keeps resumes from
	// arriving costs each job one resumeLate at most, never one per hibernated machine.
	st.owed = min(st.owed, max(0, n))
	if n -= st.owed; n <= 0 {
		return nil
	}
	var sleeping []hibCand
	for _, m := range st.machines {
		if s, ok := st.drawable(m, now); ok {
			sleeping = append(sleeping, hibCand{m, s, st.typeRank(m.Type)})
		}
	}
	slices.SortFunc(sleeping, drawOrder)
	var out []*Machine
	for _, c := range sleeping[:min(n, len(sleeping))] {
		m := c.m
		m.back, m.phase, m.since, m.resumed = false, mResuming, now, now
		out = append(out, m.Machine)
	}
	return out
}

// drawable says whether Draw may resume m now, and its state: a machine of the pool asleep, not past its age, and not of
// a pool EC2 has just refused for capacity. One past its age is never resumed, even while the ending cap keeps it a
// minute more (hibage.go): its ending is expireAsleep's alone, so the age bound is one rule with one reason, one count and
// one cap. A cooling pool's sleeper is sound but cannot start until the pool warms (hibice.go). The set's own gates are
// Draw's: Snapshot counts with this too, and as Draw takes none while the set is stopped or not ready, counts none then,
// so what /state calls drawable is what Draw takes. The draw switch is shown apart (Draw). The caller holds the lock.
func (st *DispatchSet) drawable(m *dmachine, now time.Time) (hibState, bool) {
	if !m.back || m.phase != mHibernated {
		return hibFresh, false
	}
	s := st.sleptTooLong(m, now)
	return s, s != hibPastAge && !st.iceCooled(iceKey(m.Region, m.AZ, m.Type), now)
}

// Plan is one launcher tick's decision for the running pool: the hibernated machines to resume (Draw), then the cold
// launch for what they leave (Deficit).
func (st *DispatchSet) Plan(now time.Time) (resume []*Machine, round string, n int) {
	resume = st.Draw(now)
	round, n = st.Deficit(now)
	st.mu.Lock()
	st.owed = max(0, st.owed-n)
	st.mu.Unlock()
	return resume, round, n
}

// ResumeRefused ends each resumed machine EC2 refused to start: it stops counting, and the next Deficit launches cold
// for it. A refusal for capacity (its pool cools) or for the account's quota (its region's bucket cools) ends none: the
// sleeper is kept and the job is owed the cold launch.
func (st *DispatchSet) ResumeRefused(refused map[string]error) {
	st.mu.Lock()
	defer st.mu.Unlock()
	for id, err := range refused {
		m := st.machines[id]
		switch {
		case m == nil || m.phase != mResuming:
		case noAnswer(err):
			// EC2 never answered for it: it sleeps on, and a later Draw may take it. The deficit it was drawn for is owed a
			// cold launch, as a late resume's is: a start API that hangs or throttles past resumeLate must not keep one job
			// waiting a resumeLate per tick on the same sleeper. It counts as late (a fallback).
			m.back, m.phase = true, mHibernated
			st.counts.ResumeLate++
			st.owed++
		case quotaShort(err):
			// The account's quota, which a stopped machine's start counts against as a cold launch does: the sleeper is
			// sound, and so is every other in the region of its family's bucket, none of which would start either. Kept, the
			// bucket cools, and the job it was drawn for is owed a cold launch.
			m.back, m.phase = true, mHibernated
			st.counts.ResumeQuota++
			st.owed++
			st.coolPool(quotaKey(m.Region, m.Type), time.Now())
		case capacityShort(err):
			// No room in its zone for its type: a stopped machine starts nowhere else, but the sleeper is sound. It sleeps
			// on, its pool cools (iceCool), and the job it was drawn for is owed a cold launch, which may go anywhere.
			m.back, m.phase = true, mHibernated
			st.counts.ResumeICE++
			st.owed++
			st.coolPool(iceKey(m.Region, m.AZ, m.Type), time.Now())
		default:
			st.counts.ResumeFailed++
			st.owed++
			st.end(m, "its resume was refused: "+err.Error())
		}
	}
	if len(refused) > 0 {
		select {
		case st.wake <- struct{}{}:
		default:
		}
	}
}

// expire ends a resumed machine that has not asked /work within resumeLate, a machine EC2 has not hibernated within
// parkLate, and a machine asleep too long (expireAsleep). The caller holds the lock.
func (st *DispatchSet) expire(now time.Time) {
	st.expireAsleep(now)
	for _, m := range st.machines {
		switch {
		case m.phase == mResuming && now.Sub(m.resumed) > resumeLate:
			st.counts.ResumeLate++
			st.owed++
			st.end(m, "its resume did not ask for work in time")
		case m.phase == mHibernating && !m.parkedAt.IsZero() && now.Sub(m.parkedAt) > parkLate,
			m.phase == mHibernating && m.parkedAt.IsZero() && now.Sub(m.Launched) > hibReady+parkLate:
			st.counts.ParkFailed++
			st.parkFailed(now, "it did not hibernate in time")
			st.end(m, "it did not hibernate in time")
		}
	}
}

// listedParked is what a listing of a pool machine says: stopped once its hibernation is done. One running that sleeps
// in this process was started by someone else, and one leaving running for good ends. A refill adopted booting after a
// restart (adoptParked) that EC2 lists stopping or stopped had its hibernation taken by the process before: it is
// hibernating, timed by parkLate from this listing, or asleep.
func (st *DispatchSet) listedParked(m *dmachine, state string, now time.Time) {
	switch {
	case m.phase == mHibernating && state == string(ec2types.InstanceStateNameStopped):
		m.phase = mHibernated
		st.parkDone()
	case m.phase == mHibernated && (state == string(ec2types.InstanceStateNameRunning) || state == string(ec2types.InstanceStateNamePending)):
		st.end(m, "it runs, and was not resumed by this listener")
	case m.back && (state == string(ec2types.InstanceStateNameShuttingDown) || state == string(ec2types.InstanceStateNameTerminated)):
		st.end(m, "EC2 lists it "+state)
	case m.refill && m.phase == mBooting && state == string(ec2types.InstanceStateNameStopping):
		m.phase, m.parkedAt, m.refill = mHibernating, now, false
	case m.refill && m.phase == mBooting && state == string(ec2types.InstanceStateNameStopped):
		m.phase, m.refill = mHibernated, false
		st.parkDone()
	}
}

// freshLaunch is how far apart a pool machine's LaunchTime and its root volume's attach time (Born) may be for it to be
// never resumed. EC2 sets LaunchTime again on each start, and the attach time is the first launch's (rootAttached), so on
// a first launch the two are the same launch, seconds apart at most (inferred: EC2 attaches the root while the instance
// is pending). A resumed sleeper's LaunchTime is at least its boot, EC2's not-ready-to-hibernate window and its
// hibernation after its Born: the lab's machines were still refused at 1m41s and the hibernation took 7 s or more (hibReady,
// parkLate), so at least 1m48s. A minute is past the first and under the second.
const freshLaunch = time.Minute

// neverResumed says whether a listed pool machine is still on its first launch: its LaunchTime and root attach time are
// within freshLaunch. A listing that shows no attach time (or no LaunchTime) leaves it unknown, which reads as resumed.
func neverResumed(l *Machine) bool {
	if l.Born.IsZero() || l.Launched.IsZero() {
		return false
	}
	d := l.Launched.Sub(l.Born)
	return d <= freshLaunch && d >= -freshLaunch
}

// adoptParked is a pool machine a listing found that this process did not launch, as after a restart: one stopped or
// stopping sleeps. One running or pending that was never resumed (neverResumed) and that may be a refill (no round of
// this process launched it, and no job of the process before is reattached to it) is a refill still booting: it is the
// pool's, not the running pool's supply, and it parks when it comes to /work (dmachine.refill). Any other running one, a
// sleeper the process before resumed or one whose resume is unknown, is any machine of the set, which comes to /work.
func adoptParked(l *Machine, now time.Time, mayRefill bool) *dmachine {
	m := &dmachine{Machine: l, since: now}
	switch l.State {
	case string(ec2types.InstanceStateNameStopped):
		m.back, m.phase = true, mHibernated
	case string(ec2types.InstanceStateNameStopping):
		m.back, m.phase = true, mHibernating
	case string(ec2types.InstanceStateNameRunning), string(ec2types.InstanceStateNamePending):
		m.back = mayRefill && neverResumed(l)
		m.refill = m.back
	}
	return m
}

// backSurplus ends the newest pool machines past the pool's target. A set that keeps no pool (hibernated 0, or past the
// hard stop) ends every one a listing shows, asleep or not, so turning a pool off strands none. A refill adopted after a
// restart (dmachine.refill) is neither ended nor counted here: the process before may have handed it a job whose agent has
// not reconnected yet, and ending it would lose that job (410 to the resume). It parks at /work and is trimmed from then
// on, its job's reattach clears it (adopt), and one that does neither ends as "no connection" (Reconcile).
func (st *DispatchSet) backSurplus() {
	refills := 0
	var back []*dmachine
	for _, m := range st.machines {
		switch {
		case m.back && m.phase != mEnding && m.refill:
			refills++
		case m.back && m.phase != mEnding:
			back = append(back, m)
		}
	}
	excess := st.backLive() - refills - st.backTarget()
	if excess <= 0 {
		return
	}
	slices.SortFunc(back, func(a, b *dmachine) int { return b.Launched.Compare(a.Launched) })
	why := "the hibernated pool's surplus"
	if st.backTarget() == 0 {
		why = "its set keeps no hibernated pool"
	}
	for _, m := range back[:min(len(back), excess)] {
		st.end(m, why)
	}
}

// TakeResumeWaits hands over the seconds from each resume to its machine's /work since the last call.
func (st *DispatchSet) TakeResumeWaits() []float64 {
	st.mu.Lock()
	defer st.mu.Unlock()
	w := st.resumeWaits
	st.resumeWaits = nil
	return w
}

// parkedMachines is the pool machines of a listing that are leaving running for their sleep, or asleep: a dispatch
// set lists them with its running ones (DispatchSet.Seen).
func parkedMachines(leaving []*Machine) []*Machine {
	var out []*Machine
	for _, m := range leaving {
		if m.Hib && (m.State == string(ec2types.InstanceStateNameStopping) || m.State == string(ec2types.InstanceStateNameStopped)) {
			out = append(out, m)
		}
	}
	return out
}

// untaggedStopped is the stopped machines of a listing that carry no superci-pull-hib tag: no hibernated pool stopped
// them, so the listener names them in its log and leaves them alone.
func untaggedStopped(leaving []*Machine) []string {
	var out []string
	for _, m := range leaving {
		if !m.Hib && m.State == string(ec2types.InstanceStateNameStopped) {
			out = append(out, m.ID)
		}
	}
	return out
}

// resumeAll starts the machines Draw drew, and takes in EC2's refusals; a call still throttled or unanswered at
// resumeLate gives up, and its machines go back to sleep with the deficit owed a cold launch (ResumeRefused).
func (st *DispatchSet) resumeAll(ctx context.Context, f *Fleet, ms []*Machine) {
	by := map[string][]string{}
	for _, m := range ms {
		by[m.Region] = append(by[m.Region], m.ID)
	}
	ctx, cancel := context.WithTimeout(ctx, resumeLate)
	defer cancel()
	var wg sync.WaitGroup
	for region, ids := range by {
		wg.Add(1)
		go func() {
			defer wg.Done()
			started := time.Now()
			refused := f.Start(ctx, region, ids)
			slog.Info("resume", "set", st.spec.Name, "region", region, "asked", len(ids), "refused", len(refused), "ms", time.Since(started).Milliseconds())
			st.ResumeRefused(refused)
			st.resumeStarted(ids, refused)
		}()
	}
	wg.Wait()
}

// parkAll hibernates the machines that came to /work for the pool and are due (TakeParks).
func (st *DispatchSet) parkAll(ctx context.Context, f *Fleet, now time.Time) {
	ms := st.TakeParks(now)
	by := map[string][]*Machine{}
	for _, m := range ms {
		by[m.Region] = append(by[m.Region], m)
	}
	ctx, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	refused := map[string]error{}
	for region, rms := range by {
		got := hibernate(ctx, f, region, rms)
		for id, err := range got {
			refused[id] = err
		}
		slog.Info("hibernate", "set", st.spec.Name, "region", region, "asked", len(rms), "refused", len(got))
	}
	st.Parked(now, ms, refused)
}

// refill launches the hibernated pool's deficit.
func (st *DispatchSet) refill(ctx context.Context) {
	round, n := st.BackDeficit(time.Now())
	if n == 0 {
		return
	}
	var got []*Machine
	if len(st.spec.HibernatedTypes) > 0 {
		have, cooled := st.backMix(time.Now())
		var iced []string
		got, iced = st.fleet.LaunchBackSpread(ctx, round, n, have, cooled)
		st.LaunchedBack(round, got, time.Now())
		st.mu.Lock()
		for _, k := range iced {
			st.coolPool(k, time.Now())
		}
		st.mu.Unlock()
	} else {
		got = st.fleet.LaunchBack(ctx, round, n)
		st.LaunchedBack(round, got, time.Now())
	}
	slog.Info("launched hibernated", "set", st.spec.Name, "round", round, "asked", n, "got", len(got))
}
