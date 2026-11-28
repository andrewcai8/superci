package main

import (
	"encoding/base64"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/aws/aws-sdk-go-v2/aws"
	ec2types "github.com/aws/aws-sdk-go-v2/service/ec2/types"
)

// versionsOtherThanBoot is a set's view of its template versions for the tests of the release rules that model a version as a
// kind of content: the version the set launches (current) boots its data, and any other version is one that boots something else.
func versionsOtherThanBoot(current string) func(region, typ, version string) (same, known bool) {
	return func(_, _, version string) (bool, bool) { return version == current, true }
}

func hashData(t *testing.T, mutate func(d *ec2types.RequestLaunchTemplateData)) string {
	t.Helper()
	spec := templateSpec(t)
	d := hibTemplateData(&Region{Name: "us-east-1", image: "ami-1", root: "/dev/sda1"}, "#!/bin/bash\necho a\n", "sg-1", 128, spec, []ec2types.Tag{{Key: aws.String("purpose"), Value: aws.String("x")}})
	if mutate != nil {
		mutate(d)
	}
	return bootHash(d)
}

// What counts as a change of what a machine boots: the image, the script, the groups, the profile, the shutdown behavior, the
// metadata options, each part of the root volume and hibernation. What does not: the tags, and how the script is zipped.
func TestTheHashCoversWhatAMachineBootsAndNothingElse(t *testing.T) {
	base := hashData(t, nil)
	if base != hashData(t, nil) {
		t.Fatal("the same data hashed twice differently")
	}
	for name, mutate := range map[string]func(d *ec2types.RequestLaunchTemplateData){
		"image": func(d *ec2types.RequestLaunchTemplateData) { d.ImageId = aws.String("ami-2") },
		"script": func(d *ec2types.RequestLaunchTemplateData) {
			d.UserData = aws.String(encodeUserData("#!/bin/bash\necho b\n"))
		},
		"security group": func(d *ec2types.RequestLaunchTemplateData) { d.SecurityGroupIds = []string{"sg-2"} },
		"profile":        func(d *ec2types.RequestLaunchTemplateData) { d.IamInstanceProfile.Name = aws.String("other") },
		"shutdown behavior": func(d *ec2types.RequestLaunchTemplateData) {
			d.InstanceInitiatedShutdownBehavior = ec2types.ShutdownBehaviorStop
		},
		"imds hop limit": func(d *ec2types.RequestLaunchTemplateData) { d.MetadataOptions.HttpPutResponseHopLimit = aws.Int32(2) },
		"imds tokens": func(d *ec2types.RequestLaunchTemplateData) {
			d.MetadataOptions.HttpTokens = ec2types.LaunchTemplateHttpTokensStateOptional
		},
		"root size":       func(d *ec2types.RequestLaunchTemplateData) { d.BlockDeviceMappings[0].Ebs.VolumeSize = aws.Int32(129) },
		"root iops":       func(d *ec2types.RequestLaunchTemplateData) { d.BlockDeviceMappings[0].Ebs.Iops = aws.Int32(3000) },
		"root throughput": func(d *ec2types.RequestLaunchTemplateData) { d.BlockDeviceMappings[0].Ebs.Throughput = aws.Int32(250) },
		"root encryption": func(d *ec2types.RequestLaunchTemplateData) { d.BlockDeviceMappings[0].Ebs.Encrypted = aws.Bool(false) },
		"root device": func(d *ec2types.RequestLaunchTemplateData) {
			d.BlockDeviceMappings[0].DeviceName = aws.String("/dev/xvda")
		},
		"hibernation": func(d *ec2types.RequestLaunchTemplateData) { d.HibernationOptions = nil },
	} {
		if hashData(t, mutate) == base {
			t.Errorf("a change of the %s does not change the hash: a sleeper would keep what it no longer boots", name)
		}
	}
	for name, mutate := range map[string]func(d *ec2types.RequestLaunchTemplateData){
		"tags": func(d *ec2types.RequestLaunchTemplateData) {
			d.TagSpecifications = []ec2types.LaunchTemplateTagSpecificationRequest{{ResourceType: ec2types.ResourceTypeInstance, Tags: []ec2types.Tag{{Key: aws.String("superci-pull-round"), Value: aws.String("r2")}}}}
		},
		"gzip": func(d *ec2types.RequestLaunchTemplateData) {
			d.UserData = aws.String(base64.StdEncoding.EncodeToString(gzipped(t, "#!/bin/bash\necho a\n")))
		},
		"the script as text": func(d *ec2types.RequestLaunchTemplateData) {
			d.UserData = aws.String(base64.StdEncoding.EncodeToString([]byte("#!/bin/bash\necho a\n")))
		},
	} {
		if hashData(t, mutate) != base {
			t.Errorf("%s changed the hash: a release that changed nothing a machine boots would end the pool", name)
		}
	}
}

// The fields the template data sets are each either in the hash or left out with its reason, so a field added to templateData or
// hibTemplateData that changes what a machine boots cannot be added without the hash seeing it.
func TestEveryFieldOfTheTemplateDataIsHashedOrLeftOutOnPurpose(t *testing.T) {
	spec := templateSpec(t)
	r := &Region{Name: "us-east-1", image: "ami-1", root: "/dev/sda1"}
	tags := []ec2types.Tag{{Key: aws.String("purpose"), Value: aws.String("x")}}
	for name, d := range map[string]*ec2types.RequestLaunchTemplateData{
		"templateData":    templateData(r, "#!/bin/bash\n", "sg-1", 60, spec, tags),
		"hibTemplateData": hibTemplateData(r, "#!/bin/bash\n", "sg-1", 128, spec, tags),
	} {
		v := reflect.ValueOf(d).Elem()
		for i := range v.NumField() {
			f := v.Type().Field(i)
			if v.Field(i).IsZero() {
				continue
			}
			_, left := bootHashLeftOutFor[f.Name]
			if hashed := slices.Contains(bootHashFields, f.Name); hashed == left {
				t.Errorf("%s sets %s, which is hashed %v and left out %v: it is exactly one of the two", name, f.Name, hashed, left)
			}
		}
	}
}

// A version is read by its description's hash, by sameData when it has none, and as something else otherwise; the version window
// bounds the read, and a read that fails is an error.
func TestAVersionIsReadByItsDescriptionThenByItsData(t *testing.T) {
	api := &templates{byName: map[string]*fakeTemplate{}}
	sr := ensure(t, api, "#!/bin/sh\nv1")
	tpl := api.byName["superci-pull-superci-4cpu"]
	want := sr.hash
	if got := descriptionHash(tpl.descs[0]); got != want || len(want) != 64 {
		t.Fatalf("version 1's description is %q, want the data's hash %q", tpl.descs[0], want)
	}
	if sr.versions["1"] != want {
		t.Fatalf("versions %v, want 1 mapped to %s", sr.versions, want)
	}
	// A version without a description that holds other data is a version of its own.
	other := *tpl.versions[0]
	other.ImageId = aws.String("ami-other")
	tpl.versions = append(tpl.versions, &other)
	tpl.descs = append(tpl.descs, "")
	sr2 := ensure(t, api, "#!/bin/sh\nv1")
	if sr2.version != "1" || sr2.versions["2"] == want || !strings.HasPrefix(sr2.versions["2"], "other-") {
		t.Fatalf("version %s, versions %v: version 2 holds another image and boots something else", sr2.version, sr2.versions)
	}
	// Outside the window a version is not read: data only an older version holds makes a new one.
	for i := 0; i < versionWindow+5; i++ {
		tpl.versions = append(tpl.versions, &other)
		tpl.descs = append(tpl.descs, "")
	}
	if sr3 := ensure(t, api, "#!/bin/sh\nv1"); sr3.version != "108" || len(tpl.versions) != 108 {
		t.Fatalf("data only a version outside the window holds: version %s of %d, want a new 108th", sr3.version, len(tpl.versions))
	}
}
