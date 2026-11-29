package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// The hibernated reserve is sized for the jobs superci takes. While no megpt-mono job routes to superci (SUPERCI_JOBS unset) the
// 420 sleepers (300 superci-4cpu, 120 superci-8cpu) cost about 27 USD an hour in volumes for no job, so the shipped override
// (deploy/override.json) keeps none. The sizing that routing needs lives in deploy/override.routed.json, which the sizing and spread
// tests read (shipped_reserve_test.go, shipped_spread_test.go), so ending the reserve does not end the guard on its size.
//
// Before a release that re-routes jobs to superci, restore the reserve in the release before the re-route: copy the reserve keys
// (hibernated, hibernated_types, hibernated_mbps) of each size in deploy/override.routed.json into deploy/override.json, and nothing else.

var reserveKeys = []string{"hibernated", "hibernated_types", "hibernated_mbps"}

const restoreStep = "to restore the reserve before a re-route, copy hibernated, hibernated_types and hibernated_mbps of each size deploy/override.json names from deploy/override.routed.json into it (a size it does not name yet is turned on, not restored)"

// notTurnedOn is every size the routed file names that the shipped file may leave out: one no release has made a dispatch set
// yet. It is exact. A size outside it that the shipped file lacks fails (a dropped 4cpu or 8cpu entry would delete that dispatch
// set and recreate its scale set at the next release), and a size in it that the shipped file names fails until it leaves the list.
var notTurnedOn = map[string]bool{"superci-2cpu": true}

// A size the routed file names and the shipped file does not is one no release has made a dispatch set yet (superci-2cpu): the
// listener runs it as config.json's scale set, and making it a dispatch set deletes that scale set, so its jobs then wait for
// identities. It is turned on in the release of its identity cutover (README, "Cutover and rollback of a size").
const turnOnStep = "to turn the size on, register its identities parked (identity.sh register), copy its entry from deploy/override.routed.json into deploy/override.json (with its reserve keys, or with none of them to turn it on unrouted) and release, then relabel its identities to its label"

// readOverride reads a deploy override file as JSON.
func readOverride(t *testing.T, name string) map[string]any {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("deploy", name))
	if err != nil {
		t.Errorf("deploy/%s: %v", name, err)
		return nil
	}
	var o map[string]any
	if err := json.Unmarshal(raw, &o); err != nil {
		t.Fatalf("deploy/%s: %v", name, err)
	}
	return o
}

// sizesOf is an override's sizes, each with its reserve keys apart from the rest.
func sizesOf(t *testing.T, o map[string]any) (sizes, reserve map[string]map[string]any) {
	t.Helper()
	sizes, reserve = map[string]map[string]any{}, map[string]map[string]any{}
	raw, _ := o["sizes"].(map[string]any)
	for name, v := range raw {
		entry, _ := v.(map[string]any)
		sizes[name], reserve[name] = map[string]any{}, map[string]any{}
		for k, val := range entry {
			if isReserveKey(k) {
				reserve[name][k] = val
			} else {
				sizes[name][k] = val
			}
		}
	}
	return sizes, reserve
}

func isReserveKey(k string) bool {
	for _, r := range reserveKeys {
		if k == r {
			return true
		}
	}
	return false
}

// The routed and the shipped override are one config but for the reserve, so the file that pins the reserve's size and the file a
// listener runs cannot drift apart in a type, a cap, a disk or a pool.
func TestTheRoutedAndShippedOverridesDifferOnlyInTheReserveKeys(t *testing.T) {
	routed, shipped := readOverride(t, "override.routed.json"), readOverride(t, "override.json")
	if routed == nil || shipped == nil {
		return
	}
	routedSizes, _ := sizesOf(t, routed)
	shippedSizes, _ := sizesOf(t, shipped)
	if len(routedSizes) == 0 {
		t.Fatal("deploy/override.routed.json names no size")
	}
	for name := range shippedSizes {
		if _, ok := routedSizes[name]; !ok {
			t.Errorf("%s: deploy/override.json names it and deploy/override.routed.json does not: the routed file holds every size routing runs", name)
		}
	}
	for name, entry := range routedSizes {
		got, on := shippedSizes[name]
		switch {
		case !on && notTurnedOn[name]:
			t.Logf("%s: not turned on, a scale set of config.json until its cutover: %s", name, turnOnStep)
			continue
		case !on:
			t.Errorf("%s: deploy/override.routed.json names it and deploy/override.json does not, and it is not in notTurnedOn: a shipped dispatch size was dropped (%s), or a new size belongs in notTurnedOn", name, restoreStep)
			continue
		case notTurnedOn[name]:
			t.Errorf("%s: deploy/override.json names it, so it is turned on: take it out of notTurnedOn", name)
		}
		if !reflect.DeepEqual(entry, got) {
			t.Errorf("%s without its reserve keys differs: routed %v, shipped %v: the two files may differ only in %v, or in a size the shipped file does not name yet", name, entry, got, reserveKeys)
		}
	}
	rest := func(o map[string]any) map[string]any {
		r := map[string]any{}
		for k, v := range o {
			if k != "sizes" {
				r[k] = v
			}
		}
		return r
	}
	if !reflect.DeepEqual(rest(routed), rest(shipped)) {
		t.Errorf("keys outside sizes differ: routed %v, shipped %v: the two files may differ only in the reserve keys of a size", rest(routed), rest(shipped))
	}
}

// The routed file holds the reserve that routing needs, for each size the reserve is kept for.
func TestTheRoutedOverrideKeepsAReserveForEachDispatchSize(t *testing.T) {
	c, err := LoadConfig(filepath.Join("deploy", "override.routed.json"))
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"superci-2cpu", "superci-4cpu", "superci-8cpu"} {
		if s := c.Sizes[name]; !s.Dispatch || s.Hibernated == 0 {
			t.Errorf("deploy/override.routed.json: %s dispatch %v hibernated %d: the routed config keeps a reserve for each", name, s.Dispatch, s.Hibernated)
		}
	}
}

// The shipped reserve is, per size, in one state or the other: none (unrouted, nothing routes to superci: hibernated 0, or no reserve
// keys), or the routed file's keys exactly, which is what restoring is. A half-restored or hand-edited reserve is neither and fails.
func TestTheShippedReserveIsNoneWhileUnroutedOrTheRoutedOneRestored(t *testing.T) {
	routed, shipped := readOverride(t, "override.routed.json"), readOverride(t, "override.json")
	if routed == nil || shipped == nil {
		return
	}
	_, routedReserve := sizesOf(t, routed)
	_, shippedReserve := sizesOf(t, shipped)
	for name, want := range routedReserve {
		got, on := shippedReserve[name]
		if !on {
			continue // not turned on: TestTheRoutedAndShippedOverridesDifferOnlyInTheReserveKeys
		}
		none := len(got) == 0 || (len(got) == 1 && got["hibernated"] == float64(0))
		switch {
		case reflect.DeepEqual(got, want):
			t.Logf("%s: routed, the reserve %v", name, got)
		case none:
			t.Logf("%s: unrouted, no reserve (routed is %v): %s", name, want, restoreStep)
		default:
			t.Errorf("%s: the shipped reserve %v is neither none (hibernated 0 and no other reserve key) nor the routed %v: %s", name, got, want, restoreStep)
		}
	}
}
