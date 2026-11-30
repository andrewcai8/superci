package main

// onDemandListPrice is each instance type's on-demand list price an hour, in dollars: Linux, shared tenancy, no
// preinstalled software, from the AWS Pricing API (service AmazonEC2) read on 2026-11-28 17:00-17:35Z (the spot lists' r8a.2xlarge, r8i.2xlarge, r7a, m7a and m8i.2xlarge types on 2026-11-29 04:00Z). us-east-1 and
// us-east-2 list the same price for every type here, and those are the regions superci launches in. It is every type the
// sets in config.json and deploy/override.json launch. A type missing from it (a set changed to a new one) is priced at
// onDemandPerVCPUHour a vCPU, once logged (Spend.onDemandPrice); add it here when a set takes it.
var onDemandListPrice = map[string]float64{
	"m8azn.xlarge":  0.41292,
	"m8azn.3xlarge": 1.23876,
	"r8a.xlarge":    0.31952,
	"r8a.large":     0.15976,
	"r8a.2xlarge":   0.63904,
	"r8i.2xlarge":   0.55568,
	"r7a.xlarge":    0.3043,
	"r7a.2xlarge":   0.6086,

	"c8a.large":   0.10777,
	"c8a.xlarge":  0.21554,
	"c8a.2xlarge": 0.43108,
	"c8a.4xlarge": 0.86216,
	"c8a.8xlarge": 1.72432,
	"m8a.large":   0.12172,
	"m8a.xlarge":  0.24344,
	"m8a.2xlarge": 0.48688,
	"m8a.4xlarge": 0.97376,
	"m8a.8xlarge": 1.94752,

	"c8i.large":   0.09371,
	"c8i.4xlarge": 0.74968,
	"c8i.8xlarge": 1.49936,
	"m8i.large":   0.10584,
	"m8i.2xlarge": 0.42336,
	"m8i.4xlarge": 0.84672,
	"m8i.8xlarge": 1.69344,

	"c7a.large":   0.10264,
	"c7a.4xlarge": 0.82112,
	"c7a.8xlarge": 1.64224,
	"m7a.large":   0.11592,
	"m7a.xlarge":  0.23184,
	"m7a.2xlarge": 0.46368,
	"m7a.4xlarge": 0.92736,
	"m7a.8xlarge": 1.85472,

	"c7i.large":   0.08925,
	"c7i.4xlarge": 0.714,
	"c7i.8xlarge": 1.428,
	"m7i.large":   0.1008,
	"m7i.4xlarge": 0.8064,
	"m7i.8xlarge": 1.6128,

	"c6i.large":   0.085,
	"c6i.4xlarge": 0.68,
	"c6i.8xlarge": 1.36,
	"m6i.large":   0.096,
	"m6i.4xlarge": 0.768,
	"m6i.8xlarge": 1.536,

	"c6a.large":   0.0765,
	"c6a.4xlarge": 0.612,
	"c6a.8xlarge": 1.224,
	"m6a.large":   0.0864,
	"m6a.4xlarge": 0.6912,
	"m6a.8xlarge": 1.3824,
}
