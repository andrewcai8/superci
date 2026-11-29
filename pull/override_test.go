package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// A size in the override replaces its built-in entry whole, so an override that only means to make a size a dispatch
// size must repeat the rest of the entry as it is: a stale copy would undo a later change to the built-in size (#53's
// on-demand fallback and #56's gp3 settings were nearly undone that way, Nov 27). The dispatch-only fields (dispatch;
// hibernated, which a size may set only when it dispatches; and hibernated_types, which a size may set only when it keeps a
// hibernated pool, and hibernated_mbps, its root's throughput) are the override's own and are left out of the comparison. The
// routed override (deploy/override.routed.json) is held to the same rule: a size it names that the shipped one does not yet runs
// as its built-in entry until it is turned on, so the two must be one entry but for dispatch.
func TestTheOverridesSizesAreTheirBuiltInEntriesPlusDispatch(t *testing.T) {
	read := func(path string) map[string]map[string]any {
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		var c struct {
			Sizes map[string]map[string]any `json:"sizes"`
		}
		if err := json.Unmarshal(raw, &c); err != nil {
			t.Fatal(err)
		}
		return c.Sizes
	}
	builtIn := read("config.json")
	for _, file := range []string{"override.json", "override.routed.json"} {
		for name, entry := range read(filepath.Join("deploy", file)) {
			rest := map[string]any{}
			for k, v := range entry {
				if k != "dispatch" && k != "hibernated" && k != "hibernated_types" && k != "hibernated_mbps" {
					rest[k] = v
				}
			}
			if !reflect.DeepEqual(rest, builtIn[name]) {
				t.Errorf("%s: deploy/%s's entry, without its dispatch-only fields, is %v; the built-in entry is %v", name, file, rest, builtIn[name])
			}
		}
	}
}
