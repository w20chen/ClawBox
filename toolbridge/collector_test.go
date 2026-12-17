package main

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

func TestProcKiBVmRSS(t *testing.T) {
	data := []byte("Name:\tVmRSS: 8\nVmHWM:\t99 kB\nVmRSS:\t  42 kB\nRssAnon: 7 kB\n")
	if got, ok := procKiB(data, "VmRSS:"); !ok || got != 42 {
		t.Fatalf("VmRSS = %d, %t", got, ok)
	}
	for _, input := range []string{"VmHWM: 9 kB", "VmRSS:", "VmRSS: invalid kB"} {
		if got, ok := procKiB([]byte(input), "VmRSS:"); ok || got != 0 {
			t.Errorf("%q: expected missing RSS, got %d, %t", input, got, ok)
		}
	}
}

func TestParseGuestUsedMemory(t *testing.T) {
	for _, tc := range []struct {
		input string
		want  int64
		ok    bool
	}{
		{"MemTotal: 1024 kB\nMemFree: 20 kB\nMemAvailable:\t  600 kB\n", 424 * 1024, true},
		{"MemAvailable: 0 kB\nMemTotal: 20 kB", 20 * 1024, true},
		{"MemTotal: 20 kB\nMemAvailable: 20 kB", 0, true},
		{"MemTotal: 20 kB\nMemFree: 10 kB", 0, false},
		{"MemAvailable: 10 kB", 0, false},
		{"MemTotal: 20 kB\nMemAvailable: 21 kB", 0, false},
		{"MemTotal: 20 kB\nMemAvailable: -1 kB", 0, false},
		{"MemTotal: 20 kB\nMemAvailable: bad kB", 0, false},
		{"MemTotal: 9007199254740992 kB\nMemAvailable: 0 kB", 0, false},
	} {
		if got, ok := parseGuestUsedMemory([]byte(tc.input)); got != tc.want || ok != tc.ok {
			t.Errorf("%q: got %d, %t, want %d, %t", tc.input, got, ok, tc.want, tc.ok)
		}
	}
}

// startCpuBurner launches a detached process group whose shell busy-loops in
// user space (so the process-tree sampler must observe real utime), plus a
// short-lived child that allocates ~4MB and sleeps.  Returns the pgid (= the
// shell pid, Setpgid) and a way to wait for completion.
func startCpuBurner(t *testing.T) (*exec.Cmd, int) {
	t.Helper()
	cmd := exec.Command("/bin/sh", "-lc",
		// busy-loop in user space for ~0.5s, then a memory-holding sleep
		"i=0; while [ $i -lt 3000000 ]; do i=$((i+1)); done; "+
			"(head -c 4194304 /dev/zero | tail -c 4194304 >/dev/null 2>&1 &) ; sleep 0.2",
	)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		t.Fatalf("start burner: %v", err)
	}
	return cmd, cmd.Process.Pid
}

// TestCollectorProcessTree verifies the process-tree sampler attributes real
// user CPU and processes to the execution's process group, and that it keeps
// sampling across the run.
func TestCollectorProcessTree(t *testing.T) {
	if os.Getenv("CI_SKIP_COLLECTOR") != "" {
		t.Skip("collector smoke test skipped (CI_SKIP_COLLECTOR)")
	}
	cmd, pgid := startCpuBurner(t)
	defer cmd.Wait() //nolint:errcheck

	dir := t.TempDir()
	collector := startResourceCollector(pgid, "exec-tree-test", dir, 50)
	time.Sleep(600 * time.Millisecond)
	stats := collector.Finish(time.Now())

	if stats.PidCount <= 0 && stats.SamplingPointCount == 0 {
		t.Fatal("collector sampled nothing")
	}
	if stats.CPUUserSeconds <= 0 {
		t.Errorf("expected user CPU > 0 from process-tree sampler, got %v (points=%d)",
			stats.CPUUserSeconds, stats.SamplingPointCount)
	}
	if stats.SamplingPointCount < 2 {
		t.Errorf("expected >=2 sampling points, got %d", stats.SamplingPointCount)
	}
	if stats.Source == "process-tree" && stats.SamplingQuality != "degraded" {
		t.Errorf("process-tree fallback must be degraded, got %q", stats.SamplingQuality)
	}
	if stats.NetworkSource != "unavailable" {
		t.Errorf("network must be explicitly unavailable, got %q", stats.NetworkSource)
	}
	if stats.Source == "cgroup-v2" && stats.RSSPeakBytes <= 0 {
		t.Errorf("cgroup-v2 path should report a positive RSS peak, got %d", stats.RSSPeakBytes)
	}
	// Artifact must be written by writeResourceArtifact in the cgroup layout.
	writeResourceArtifact("exec-tree-test", stats, dir)
	artifacts, err := filepath.Glob(filepath.Join(dir, "tool-resource", "cgroup-resource-*.json"))
	if err != nil || len(artifacts) != 1 {
		t.Fatalf("expected 1 artifact, got %v (err=%v)", artifacts, err)
	}
	raw, err := os.ReadFile(artifacts[0])
	if err != nil {
		t.Fatalf("read artifact: %v", err)
	}
	var artifact map[string]any
	if err := json.Unmarshal(raw, &artifact); err != nil {
		t.Fatalf("parse artifact: %v", err)
	}
	if artifact["execution_id"] != "exec-tree-test" {
		t.Errorf("artifact missing execution_id: %s", raw)
	}
	if artifact["schema"] != "cgroup_resource_v1" {
		t.Errorf("artifact missing schema: %s", raw)
	}
	if artifact["network_source"] != "unavailable" {
		t.Errorf("artifact misreported network source: %s", raw)
	}
	if _, ok := artifact["independence"]; !ok {
		t.Errorf("artifact missing independence statement: %s", raw)
	}
	if _, ok := artifact["memory_timeline"]; ok {
		t.Errorf("compact artifact unexpectedly retained memory timeline: %s", raw)
	}
}

func TestResourceArtifactTimelineRetentionIsExplicit(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("CLAWBOX_RETAIN_RESOURCE_TIMELINES", "1")
	stats := resourceStats{MemoryTimeline: [][2]float64{{1, 100}, {2, 150}}}
	writeResourceArtifact("timeline-audit", stats, dir)
	raw, err := os.ReadFile(filepath.Join(dir, "tool-resource", "cgroup-resource-timeline-audit.json"))
	if err != nil {
		t.Fatal(err)
	}
	var artifact map[string]any
	if err := json.Unmarshal(raw, &artifact); err != nil {
		t.Fatal(err)
	}
	timeline, ok := artifact["memory_timeline"].([]any)
	if !ok || len(timeline) != 2 {
		t.Fatalf("explicit audit did not retain timeline: %s", raw)
	}
}

func TestGuestEnvironmentMemoryLabelAndOverlapGate(t *testing.T) {
	start := time.Now()
	collector := &resourceCollector{
		execID: "memory-one", done: make(chan struct{}), executionStarted: start,
		environmentSamples: []environmentMemorySample{
			{at: start.Add(-time.Millisecond), bytes: 100},
			{at: start.Add(5 * time.Millisecond), bytes: 150},
		},
	}
	registerEnvironmentCall(collector.execID)
	stats := collector.Finish(start.Add(10 * time.Millisecond))
	if !stats.MemoryEligible || stats.MemoryBaselineBytes != 100 ||
		stats.MemoryTotalPeakBytes != 150 || stats.MemoryExtraPeakBytes != 50 {
		t.Fatalf("unexpected environment memory label: %+v", stats)
	}
	if stats.MemoryMeasurement != "guest_memtotal_minus_memavailable" {
		t.Fatalf("unexpected memory measurement: %q", stats.MemoryMeasurement)
	}

	first := &resourceCollector{execID: "overlap-a", done: make(chan struct{}), executionStarted: start}
	second := &resourceCollector{execID: "overlap-b", done: make(chan struct{}), executionStarted: start}
	registerEnvironmentCall(first.execID)
	registerEnvironmentCall(second.execID)
	if got := first.Finish(start.Add(time.Millisecond)); got.MemoryEligible ||
		got.MemoryUnavailableReason != "overlapping_environment_calls" {
		t.Fatalf("first overlapping call was not rejected: %+v", got)
	}
	if got := second.Finish(start.Add(time.Millisecond)); got.MemoryEligible ||
		got.MemoryUnavailableReason != "overlapping_environment_calls" {
		t.Fatalf("second overlapping call was not rejected: %+v", got)
	}
}

// TestReadCgroupCountersMissing verifies readCgroupCounters fails closed (ok
// = false) when the per-exec cgroup does not exist, so the collector falls
// back to process-tree instead of emitting garbage.
func TestReadCgroupCountersMissing(t *testing.T) {
	_, _, _, _, _, _, _, ok := readCgroupCounters("/sys/fs/cgroup/clawbox/definitely-not-here")
	if ok {
		t.Fatal("expected ok=false for missing cgroup")
	}
}

func TestReadCgroupCountersKeepsUsageSeparateFromUser(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "cpu.stat"), []byte(
		"usage_usec 49123\nuser_usec 0\nsystem_usec 0\n"), 0600); err != nil {
		t.Fatal(err)
	}
	usage, user, system, _, _, _, _, ok := readCgroupCounters(dir)
	if !ok {
		t.Fatal("expected readable cgroup counters")
	}
	if usage != 49123 || user != 0 || system != 0 {
		t.Fatalf("unexpected CPU counters: usage=%d user=%d system=%d", usage, user, system)
	}
}

func TestReadCgroupCountersDistinguishesZeroFromMissingOrInvalid(t *testing.T) {
	for name, payload := range map[string]string{
		"zero":      "usage_usec 0\nuser_usec 0\nsystem_usec 0\n",
		"missing":   "user_usec 0\nsystem_usec 0\n",
		"malformed": "usage_usec invalid\n",
		"negative":  "usage_usec -1\n",
	} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, "cpu.stat"), []byte(payload), 0600); err != nil {
				t.Fatal(err)
			}
			usage, _, _, _, _, _, _, ok := readCgroupCounters(dir)
			if ok != (name == "zero") || (ok && usage != 0) {
				t.Fatalf("unexpected counter result: usage=%d ok=%v", usage, ok)
			}
		})
	}
}

func TestCgroupMembershipRequiresGatedExecutionPID(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "cgroup.procs"), []byte("123\n456\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := verifyCgroupMembership(dir, 456); err != nil {
		t.Fatal(err)
	}
	if verifyCgroupMembership(dir, 789) == nil {
		t.Fatal("unrelated process was accepted as the execution")
	}
	if verifyCgroupMembership(filepath.Join(dir, "missing"), 456) == nil {
		t.Fatal("missing cgroup membership was accepted")
	}
}

func TestFinishedZeroCPURequiresVerifiedAttachmentAndValidCounter(t *testing.T) {
	for _, test := range []struct {
		name       string
		attached   bool
		cpu        string
		wantCgroup bool
	}{
		{"observed-zero", true, "usage_usec 0\n", true},
		{"unused-cgroup", false, "usage_usec 0\n", false},
		{"missing-counter", true, "user_usec 0\n", false},
		{"malformed-counter", true, "usage_usec invalid\n", false},
	} {
		t.Run(test.name, func(t *testing.T) {
			dir := t.TempDir()
			for name, value := range map[string]string{"cpu.stat": test.cpu, "memory.peak": "749568\n", "pids.current": "0\n"} {
				if err := os.WriteFile(filepath.Join(dir, name), []byte(value), 0600); err != nil {
					t.Fatal(err)
				}
			}
			collector := &resourceCollector{execID: test.name, done: make(chan struct{}),
				cgroupPath: dir, cgroupOK: true, cgroupAttachmentVerified: test.attached}
			stats := collector.Finish(time.Now())
			if (stats.Source == "cgroup-v2") != test.wantCgroup {
				t.Fatalf("wrong accounting source: %+v", stats)
			}
			if test.wantCgroup {
				if stats.CPUTimeSeconds != 0 || stats.CgroupReadError != "" || !stats.CgroupAttachmentVerified {
					t.Fatalf("observed zero or attachment evidence lost: %+v", stats)
				}
			} else if stats.CgroupReadError == "" || len(stats.CollectorErrors) == 0 {
				t.Fatalf("fallback reason was hidden: %+v", stats)
			}
		})
	}
}

func TestGuestMemoryRejectsGapInsideExecution(t *testing.T) {
	start := time.Now()
	collector := &resourceCollector{
		execID: "memory-gap", done: make(chan struct{}), executionStarted: start,
		environmentSamples: []environmentMemorySample{
			{at: start.Add(-time.Millisecond), bytes: 100},
			{at: start.Add(5 * time.Millisecond), bytes: 150},
			{at: start.Add(time.Second), bytes: 120},
		},
	}
	registerEnvironmentCall(collector.execID)
	stats := collector.Finish(start.Add(time.Second + time.Millisecond))
	if stats.MemoryEligible || stats.MemoryUnavailableReason != "memory_sampling_gap" {
		t.Fatalf("gap inside execution must exclude the label: %+v", stats)
	}
}

func TestGuestMemoryRejectsTruncatedTimeline(t *testing.T) {
	collector := &resourceCollector{execID: "memory-truncated", done: make(chan struct{}),
		executionStarted: time.Now(), environmentSamplesTruncated: true}
	registerEnvironmentCall(collector.execID)
	stats := collector.Finish(time.Now())
	if stats.MemoryEligible || stats.MemoryUnavailableReason != "memory_timeline_truncated" {
		t.Fatalf("truncated memory timeline must be unavailable: %+v", stats)
	}
}

// TestSanitizeCgroupLeaf verifies the leaf sanitizer is stable and safe.
func TestSanitizeCgroupLeaf(t *testing.T) {
	cases := map[string]string{
		"exec-1234-ab": "exec-1234-ab",
		"a/b c:d":      "a_b_c_d",
		"":             "",
	}
	for in, want := range cases {
		if got := sanitizeCgroupLeaf(in); got != want {
			t.Errorf("sanitizeCgroupLeaf(%q) = %q, want %q", in, got, want)
		}
	}
}

// TestTicksToSeconds guards the USER_HZ=100 assumption used by /proc/stat.
func TestTicksToSeconds(t *testing.T) {
	if ticksToSeconds(100) != 1.0 {
		t.Fatalf("ticksToSeconds(100) = %v, want 1.0", ticksToSeconds(100))
	}
}

// TestDescendantPids verifies the children-walker includes the root pid and
// its descendants regardless of process-group semantics.
func TestDescendantPids(t *testing.T) {
	cmd := exec.Command("/bin/sh", "-c", "sleep 2")
	if err := cmd.Start(); err != nil {
		t.Fatalf("start: %v", err)
	}
	defer cmd.Wait() //nolint:errcheck
	pids := descendantPids(cmd.Process.Pid)
	foundRoot := false
	for _, pid := range pids {
		if pid == cmd.Process.Pid {
			foundRoot = true
		}
	}
	if !foundRoot {
		t.Fatalf("descendantPids did not include root pid %d: %v", cmd.Process.Pid, pids)
	}
}
