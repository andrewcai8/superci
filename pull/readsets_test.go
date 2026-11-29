package main

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// writtenOnMachines are trees a job or the machine's own boot writes: a read set recorded on a lab machine (tools/readset)
// holds only paths of the image, checked against a volume of its snapshot, so none of these can be in it.
var writtenOnMachines = []string{"/home/runner/_work/", "/home/runner/hydrated/", "/home/runner/.", "/tmp/", "/run/", "/proc/",
	"/sys/", "/dev/", "/root/", "/var/lib/cloud/", "/var/log/", "/var/lib/dhcp", "/etc/ssh/ssh_host_"}

// bootWritten are files every boot writes afresh, so the image's copy is never what a job reads.
var bootWritten = []string{"/etc/hosts", "/etc/hostname", "/etc/machine-id"}

func TestEachReadSetIsSortedAbsoluteImagePathsAndNamesASize(t *testing.T) {
	cfg, err := LoadConfig("")
	if err != nil {
		t.Fatal(err)
	}
	lists, _ := filepath.Glob("readsets/*.list")
	if len(lists) == 0 {
		t.Fatal("no read set in readsets/")
	}
	for _, f := range lists {
		label := strings.TrimSuffix(filepath.Base(f), ".list")
		if _, ok := cfg.Sizes[label]; !ok {
			t.Errorf("%s: %s is no size of the config, so no machine would read it", f, label)
		}
		raw, err := os.ReadFile(f)
		if err != nil {
			t.Fatal(err)
		}
		paths := strings.Split(strings.TrimSuffix(string(raw), "\n"), "\n")
		if !slices.IsSorted(paths) || len(slices.Compact(slices.Clone(paths))) != len(paths) {
			t.Errorf("%s: paths are not sorted and unique (tools/readset build writes them so)", f)
		}
		for _, p := range paths {
			if !filepath.IsAbs(p) || filepath.Clean(p) != p {
				t.Errorf("%s: %q is not a clean absolute path", f, p)
			}
			if slices.Contains(bootWritten, p) {
				t.Errorf("%s: %q is written by every boot, not read from the image", f, p)
			}
			for _, w := range writtenOnMachines {
				if strings.HasPrefix(p, w) {
					t.Errorf("%s: %q is under %s, which jobs or boot write, not the image", f, p, w)
				}
			}
		}
	}
}

// A dispatch size's machines wait warm only with a read set: without one a machine pre-reads the whole root (172 s at the
// median in production, Nov 27) and a job that lands first reads the image cold. Every dispatch size of the routed config
// (deploy/override.routed.json, the config routing runs) has its list.
func TestEveryRoutedDispatchSizeHasAReadSet(t *testing.T) {
	c, err := LoadConfig(filepath.Join("deploy", "override.routed.json"))
	if err != nil {
		t.Fatal(err)
	}
	for label, s := range c.Sizes {
		if !s.Dispatch {
			continue
		}
		raw, err := os.ReadFile(filepath.Join("readsets", label+".list"))
		if err != nil || len(strings.TrimSpace(string(raw))) == 0 {
			t.Errorf("%s dispatches in deploy/override.routed.json and has no read set in readsets/%s.list (tools/readset records one)", label, label)
		}
	}
}
