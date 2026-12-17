package main

// Per-execution resource collector for the Tool VM.
//
// Two independent measurement paths, both emitting the ClawTune-compatible
// ``cgroup_resource_v1`` artifact (see clawbox/tuning/schema.py and ClawTune
// services/sidecar/src/clawtune_sidecar/telemetry/cgroup_resource.py):
//
//   * ``cgroup-v2``    — when the guest /sys/fs/cgroup is writable: create a
//                        per-execution cgroup, move the execution process
//                        group into it, then read cpu.stat / memory.peak /
//                        io.stat / pids.current.  Exact counters, immune to
//                        process lifetime.
//   * ``process-tree`` — always-available fallback: periodic /proc sampling of
//                        the execution's process group (utime/stime, VmRSS,
//                        io bytes).  Requires no privileges and no kernel
//                        features; a small amount of CPU/mem of processes that
//                        exit between samples can be missed.
//
// The bridge prepares the login environment before its pre-exec gate, then
// runs the tool command as ``/bin/sh -c`` with Setpgid, so the whole tool
// process tree shares one process-group id (the shell pid).  The
// sampler walks /proc for every process in that group, which is exactly the
// set of processes that belong to this execution — and only this execution.
//
// Rationale for guest-side collection: the host OS only
// sees the whole Firecracker microVM as one process, so per-command attribution
// is impossible from the host.  The ClawTune sidecar in the Runtime VM only
// sees the SSH client, not the tool command.  The Tool VM is the only place
// that observes the real tool processes.

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

// resourceStats is the merged per-execution measurement.  It mirrors the
// ClawTune cgroup_resource_v1 fields (CgroupResourceResult) so the existing
// ClawBox pipeline (schema.py / dataset.py / join.py) parses it verbatim.
type resourceStats struct {
	CgroupPath               string         `json:"cgroup_path,omitempty"`
	Source                   string         `json:"source"`             // cgroup-v2 | process-tree
	MonitorSource            string         `json:"monitor_source"`     // cgroup-v2 | psutil-process-tree
	AttributionSource        string         `json:"attribution_source"` // tool-bridge-pgid
	TsStart                  float64        `json:"ts_start"`
	TsEnd                    float64        `json:"ts_end"`
	DurationMS               int64          `json:"duration_ms"`
	CPUUserSeconds           float64        `json:"cpu_user_seconds"`
	CPUSystemSeconds         float64        `json:"cpu_system_seconds"`
	CPUTimeSeconds           float64        `json:"cpu_time_seconds"`
	RSSBeforeBytes           int64          `json:"rss_before_bytes"`
	RSSAfterBytes            int64          `json:"rss_after_bytes"`
	RSSPeakBytes             int64          `json:"rss_peak_bytes"`
	ReadBytesDelta           int64          `json:"read_bytes_delta"`
	WriteBytesDelta          int64          `json:"write_bytes_delta"`
	PidCount                 int            `json:"pid_count"`
	SamplingIntervalMS       int64          `json:"sampling_interval_ms"`
	SamplingPointCount       int            `json:"sampling_point_count"`
	SamplingQuality          string         `json:"sampling_quality"`
	SamplingCoverageMS       int64          `json:"sampling_coverage_ms"`
	CPUSource                string         `json:"cpu_source"`
	MemorySource             string         `json:"memory_source"`
	MemoryBaselineBytes      int64          `json:"memory_baseline_bytes,omitempty"`
	MemoryTotalPeakBytes     int64          `json:"memory_total_peak_bytes,omitempty"`
	MemoryExtraPeakBytes     int64          `json:"memory_extra_peak_bytes,omitempty"`
	MemoryMeasurement        string         `json:"memory_measurement,omitempty"`
	MemoryEnvironmentID      string         `json:"memory_environment_id,omitempty"`
	MemoryEligible           bool           `json:"memory_eligible"`
	MemoryTimeline           [][2]float64   `json:"memory_timeline,omitempty"`
	MemoryUnavailableReason  string         `json:"memory_unavailable_reason,omitempty"`
	DiskSource               string         `json:"disk_source"`
	NetworkSource            string         `json:"network_source"`
	FallbackUsed             bool           `json:"fallback_used"`
	CgroupSetupError         string         `json:"cgroup_setup_error,omitempty"`
	CgroupReadError          string         `json:"cgroup_read_error,omitempty"`
	CgroupAttachmentVerified bool           `json:"cgroup_attachment_verified"`
	CollectorErrors          []string       `json:"collector_errors"`
	PMUProfile               map[string]any `json:"pmu"`
}

type resourceCollector struct {
	mu               sync.Mutex
	execID           string
	traceDir         string
	pgid             int
	intervalMS       int
	done             chan struct{}
	executionStarted time.Time

	// process-tree accumulators
	cpuUserSeconds float64
	cpuSysSeconds  float64
	rssPeakKiB     int64
	rssBeforeKiB   int64
	rssAfterKiB    int64
	readBytes      int64
	writeBytes     int64
	pointCount     int
	maxPidCount    int
	firstSample    time.Time
	lastSample     time.Time
	lastUser       map[int]int64 // pid -> last utime ticks
	lastSys        map[int]int64 // pid -> last stime ticks
	lastRead       map[int]int64 // pid -> last read_bytes
	lastWrite      map[int]int64 // pid -> last write_bytes

	// cgroup v2 path ("" when unavailable)
	cgroupPath                  string
	cgroupOK                    bool
	cgroupAttachmentVerified    bool
	cgroupSetupError            string
	environmentSamples          []environmentMemorySample
	environmentSamplesTruncated bool
}

type environmentMemorySample struct {
	at    time.Time
	bytes int64
}

var environmentCalls = struct {
	sync.Mutex
	active map[string]bool
}{active: map[string]bool{}}

func registerEnvironmentCall(execID string) {
	environmentCalls.Lock()
	defer environmentCalls.Unlock()
	overlap := len(environmentCalls.active) > 0
	if overlap {
		for id := range environmentCalls.active {
			environmentCalls.active[id] = true
		}
	}
	environmentCalls.active[execID] = overlap
}

func finishEnvironmentCall(execID string) bool {
	environmentCalls.Lock()
	defer environmentCalls.Unlock()
	overlap := environmentCalls.active[execID]
	delete(environmentCalls.active, execID)
	return overlap
}

func resourceTraceDir() string {
	if path := os.Getenv("TOOL_BRIDGE_LOG_PATH"); path != "" {
		return filepath.Dir(path)
	}
	return "/testbed/.clawbox"
}

// readProcStat parses /proc/<pid>/stat, returning (state, pgrp, utimeTicks,
// stimeTicks).  comm may contain spaces/parens, so we split after the last ')'.
func readProcStat(pid int) (state string, pgrp int, utime, stime int64, ok bool) {
	data, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", pid))
	if err != nil {
		return "", 0, 0, 0, false
	}
	raw := string(data)
	close := strings.LastIndexByte(raw, ')')
	if close < 0 || close+2 >= len(raw) {
		return "", 0, 0, 0, false
	}
	fields := strings.Fields(raw[close+2:])
	// fields[0]=state(f3) fields[1]=ppid(f4) fields[2]=pgrp(f5)
	// fields[11]=utime(f14) fields[12]=stime(f15)
	if len(fields) < 13 {
		return "", 0, 0, 0, false
	}
	pgrp, _ = strconv.Atoi(fields[2])
	utime, _ = strconv.ParseInt(fields[11], 10, 64)
	stime, _ = strconv.ParseInt(fields[12], 10, 64)
	return fields[0], pgrp, utime, stime, true
}

// procKiB reads one named /proc field without splitting the entire file.
func procKiB(data []byte, key string) (int64, bool) {
	for line := range bytes.Lines(data) {
		value, found := bytes.CutPrefix(line, []byte(key))
		if !found {
			continue
		}
		for field := range bytes.FieldsSeq(value) {
			kib, err := strconv.ParseInt(string(field), 10, 64)
			if err != nil || kib < 0 {
				return 0, false
			}
			return kib, true
		}
		break
	}
	return 0, false
}

// readProcStatusVMRSS reads the current VmRSS in KiB from /proc/<pid>/status.
func readProcStatusVMRSS(pid int) int64 {
	data, err := os.ReadFile(fmt.Sprintf("/proc/%d/status", pid))
	if err != nil {
		return 0
	}
	kib, _ := procKiB(data, "VmRSS:")
	return kib
}

// readGuestUsedMemory measures the whole Cube guest environment. This is a
// different metric from per-process RSS and must retain its own measurement
// identity through training and prediction.
func readGuestUsedMemory() (int64, bool) {
	data, err := os.ReadFile("/proc/meminfo")
	if err != nil {
		return 0, false
	}
	return parseGuestUsedMemory(data)
}

func parseGuestUsedMemory(data []byte) (int64, bool) {
	totalKiB, totalOK := procKiB(data, "MemTotal:")
	availableKiB, availableOK := procKiB(data, "MemAvailable:")
	if !totalOK || !availableOK || availableKiB > totalKiB || totalKiB-availableKiB > math.MaxInt64/1024 {
		return 0, false
	}
	return (totalKiB - availableKiB) * 1024, true
}

func guestEnvironmentID() string {
	bootID, _ := os.ReadFile("/proc/sys/kernel/random/boot_id")
	owner := os.Getenv("TASK_ID")
	if owner == "" {
		owner = os.Getenv("CELL_ID")
	}
	return "cube:" + owner + ":" + strings.TrimSpace(string(bootID))
}

// readProcIO reads read_bytes / write_bytes from /proc/<pid>/io.
func readProcIO(pid int) (readBytes, writeBytes int64) {
	data, err := os.ReadFile(fmt.Sprintf("/proc/%d/io", pid))
	if err != nil {
		return 0, 0
	}
	for _, line := range strings.Split(string(data), "\n") {
		switch {
		case strings.HasPrefix(line, "read_bytes:"):
			readBytes, _ = strconv.ParseInt(strings.TrimSpace(strings.TrimPrefix(line, "read_bytes:")), 10, 64)
		case strings.HasPrefix(line, "write_bytes:"):
			writeBytes, _ = strconv.ParseInt(strings.TrimSpace(strings.TrimPrefix(line, "write_bytes:")), 10, 64)
		}
	}
	return readBytes, writeBytes
}

func ticksToSeconds(ticks int64) float64 { return float64(ticks) / 100.0 } // USER_HZ=100

// scanProcessTree samples every process currently in the execution's process
// group and updates the accumulator with per-pid deltas (so CPU/IO is not
// double counted across samples).
func (c *resourceCollector) scanProcessTree() {
	var rssSum int64
	var observedPids int
	pids := descendantPids(c.pgid) // c.pgid is the execution's shell pid (root)
	first := c.pointCount == 0
	for _, pid := range pids {
		state, _, utime, stime, ok := readProcStat(pid)
		if !ok {
			continue
		}
		if state == "Z" {
			continue // zombies have no live resource attribution
		}
		observedPids++
		rssSum += readProcStatusVMRSS(pid)
		readBytes, writeBytes := readProcIO(pid)

		if first {
			c.lastUser[pid] = utime
			c.lastSys[pid] = stime
			c.lastRead[pid] = readBytes
			c.lastWrite[pid] = writeBytes
			continue
		}
		if prev, seen := c.lastUser[pid]; seen && utime >= prev {
			c.cpuUserSeconds += ticksToSeconds(utime - prev)
		}
		if prev, seen := c.lastSys[pid]; seen && stime >= prev {
			c.cpuSysSeconds += ticksToSeconds(stime - prev)
		}
		if prev, seen := c.lastRead[pid]; seen && readBytes >= prev {
			c.readBytes += readBytes - prev
		}
		if prev, seen := c.lastWrite[pid]; seen && writeBytes >= prev {
			c.writeBytes += writeBytes - prev
		}
		c.lastUser[pid] = utime
		c.lastSys[pid] = stime
		c.lastRead[pid] = readBytes
		c.lastWrite[pid] = writeBytes
	}
	c.pointCount++
	now := time.Now()
	if c.firstSample.IsZero() {
		c.firstSample = now
	}
	c.lastSample = now
	if observedPids > c.maxPidCount {
		c.maxPidCount = observedPids
	}
	if c.pointCount == 1 {
		c.rssBeforeKiB = rssSum
	}
	c.rssAfterKiB = rssSum // last sample of the run
	if rssSum > c.rssPeakKiB {
		c.rssPeakKiB = rssSum
	}
	if used, ok := readGuestUsedMemory(); ok {
		if len(c.environmentSamples) < 20000 {
			c.environmentSamples = append(c.environmentSamples, environmentMemorySample{now, used})
		} else {
			c.environmentSamplesTruncated = true
		}
	}
}

func (c *resourceCollector) MarkExecutionStart(started time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.executionStarted = started
}

// descendantPids returns root and all its descendants by walking
// /proc/<pid>/task/<pid>/children.  Robust against guest process-group quirks
// (the Kata guest keeps container processes in pgrp 0, so Setpgid and
// pgrp-based filtering are unreliable there).
func descendantPids(root int) []int {
	seen := make(map[int]bool)
	var out []int
	var walk func(int)
	walk = func(pid int) {
		if pid <= 0 || seen[pid] {
			return
		}
		seen[pid] = true
		out = append(out, pid)
		data, err := os.ReadFile(fmt.Sprintf("/proc/%d/task/%d/children", pid, pid))
		if err != nil {
			return
		}
		for _, field := range strings.Fields(string(data)) {
			child, _ := strconv.Atoi(field)
			walk(child)
		}
	}
	walk(root)
	return out
}

// startResourceCollector begins periodic process-tree sampling of the
// execution's process group.  pgid is the process-group id of the execution
// (the /bin/sh pid, since the bridge spawns it with Setpgid).  Call Finish()
// after cmd.Wait() returns.
func startResourceCollector(pgid int, execID, traceDir string, intervalMS int) *resourceCollector {
	path, ok, setupError := tryPerExecCgroup(execID, pgid)
	if !ok {
		path = ""
	}
	return startResourceCollectorPrepared(pgid, execID, traceDir, intervalMS, path, setupError)
}

// startResourceCollectorPrepared starts independent counter sampling after the
// caller has moved a gated child into its exclusive cgroup.  Keeping cgroup
// preparation separate lets the native eBPF helper arm before the child execs.
func startResourceCollectorPrepared(pgid int, execID, traceDir string, intervalMS int, cgroupPath, cgroupSetupError string) *resourceCollector {
	if intervalMS <= 0 {
		intervalMS = 20
	}
	c := &resourceCollector{
		execID:                   execID,
		traceDir:                 traceDir,
		pgid:                     pgid,
		intervalMS:               intervalMS,
		done:                     make(chan struct{}),
		lastUser:                 map[int]int64{},
		lastSys:                  map[int]int64{},
		lastRead:                 map[int]int64{},
		lastWrite:                map[int]int64{},
		cgroupPath:               cgroupPath,
		cgroupOK:                 cgroupPath != "",
		cgroupAttachmentVerified: cgroupPath != "",
		cgroupSetupError:         cgroupSetupError,
	}
	// Take an immediate baseline sample so short commands (>=~1 interval) have
	// a reference point for CPU/IO deltas even if they exit before the first
	// ticker tick.  Single-threaded here, so no lock is needed.
	c.scanProcessTree()
	registerEnvironmentCall(execID)
	go func() {
		ticker := time.NewTicker(time.Duration(c.intervalMS) * time.Millisecond)
		defer ticker.Stop()
		for {
			select {
			case <-ticker.C:
				c.mu.Lock()
				c.scanProcessTree()
				c.mu.Unlock()
			case <-c.done:
				return
			}
		}
	}()
	return c
}

// tryPerExecCgroup creates /sys/fs/cgroup/clawbox-<sanitized-exec-id>, moves
// the execution's process group into it, and returns the cgroup path on
// success.  Any failure (read-only mount, missing perms, ...) returns ok=false
// so the caller falls back to process-tree.  NOTE: the pids written into
// cgroup.procs are exactly the pids in the group at this moment; children
// forked afterwards inherit the cgroup automatically.
//
// The Kata guest mounts cgroup2 read-only (probe-verified: `ro` in
// /proc/mounts), so the bridge first remounts it rw and enables the memory
// controller for the subtree (both best-effort; they need CAP_SYS_ADMIN,
// which the tool container is granted).  Without the memory controller only
// cpu/io are exact and RSS falls back to the process-tree sampler.
func tryPerExecCgroup(execID string, shellPid int) (string, bool, string) {
	remountCgroupRW()
	base := "/sys/fs/cgroup"
	leaf := sanitizeCgroupLeaf(execID)
	if leaf == "" {
		return "", false, "empty sanitized execution id"
	}
	// Create the leaf directly below the container's delegated cgroup root.
	// Kata's guest accepts process migration at this level (the real T1 gate),
	// while an extra intermediate domain can become invalid when controller
	// delegation is unavailable and rejects cgroup.procs with EOPNOTSUPP.
	// Do not mutate subtree_control here. The container's cgroup root contains
	// the bridge/helper processes, so enabling domain controllers can change or
	// invalidate child-domain migration on Kata. The T1-proven guest scope uses
	// a plain direct child and accepts the controllers already delegated by the
	// runtime; missing memory/io files remain explicit component fallbacks.
	path := filepath.Join(base, "clawbox-"+leaf)
	if err := os.MkdirAll(path, 0755); err != nil {
		return "", false, fmt.Sprintf("create execution cgroup: %v", err)
	}
	// Move the execution's shell into the per-exec cgroup; descendants inherit
	// the cgroup at fork, so one write suffices.  Writes the shell pid
	// directly and does NOT rely on the guest honoring process groups (the
	// Kata guest keeps container processes in pgrp 0).
	if err := os.WriteFile(filepath.Join(path, "cgroup.procs"), []byte(strconv.Itoa(shellPid)+"\n"), 0644); err != nil {
		_ = os.RemoveAll(path)
		return "", false, fmt.Sprintf("move execution into cgroup: %v", err)
	}
	// Prove attribution while the child is still blocked at its pre-exec gate.
	// A completed short command may legitimately leave usage_usec and pids at
	// zero; those final values cannot establish whether it joined this cgroup.
	if err := verifyCgroupMembership(path, shellPid); err != nil {
		cleanupCgroup(path)
		return "", false, err.Error()
	}
	return path, true, ""
}

func verifyCgroupMembership(path string, pid int) error {
	data, err := os.ReadFile(filepath.Join(path, "cgroup.procs"))
	if err != nil {
		return fmt.Errorf("verify execution cgroup membership: %w", err)
	}
	for _, value := range strings.Fields(string(data)) {
		if value == strconv.Itoa(pid) {
			return nil
		}
	}
	return fmt.Errorf("execution pid %d is absent from its cgroup before gate release", pid)
}

// remountCgroupRW best-effort remounts the guest cgroup2 tree read-write. A
// normal delegated rw mount needs no remount; avoiding the syscall also
// prevents a degraded host mount helper from delaying every tool execution.
func remountCgroupRW() {
	data, err := os.ReadFile("/proc/mounts")
	if err != nil {
		return
	}
	readOnly := false
	for _, line := range strings.Split(string(data), "\n") {
		fields := strings.Fields(line)
		if len(fields) < 4 || fields[1] != "/sys/fs/cgroup" || fields[2] != "cgroup2" {
			continue
		}
		for _, option := range strings.Split(fields[3], ",") {
			if option == "rw" {
				return
			}
			if option == "ro" {
				readOnly = true
			}
		}
	}
	if !readOnly {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_ = exec.CommandContext(ctx, "mount", "-o", "remount,rw", "/sys/fs/cgroup").Run()
}

func sanitizeCgroupLeaf(value string) string {
	var b strings.Builder
	for _, r := range value {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || r == '-' || r == '_' || r == '.' {
			b.WriteRune(r)
		} else {
			b.WriteRune('_')
		}
	}
	return b.String()
}

// readCgroupCounters reads cpu.stat / memory.peak / io.stat from a per-exec
// cgroup.  Returns (cpuUsageMicro, cpuUserMicro, cpuSysMicro, memPeakBytes,
// readBytes, writeBytes, pids, ok).
func readCgroupCounters(path string) (cpuUsageUs, cpuUserUs, cpuSysUs, memPeak, readBytes, writeBytes int64, pids int, ok bool) {
	cpuData, err := os.ReadFile(filepath.Join(path, "cpu.stat"))
	if err != nil {
		return 0, 0, 0, 0, 0, 0, 0, false
	}
	usagePresent := false
	for _, line := range strings.Split(string(cpuData), "\n") {
		fields := strings.Fields(line)
		if len(fields) != 2 {
			continue
		}
		switch fields[0] {
		case "usage_usec":
			cpuUsageUs, err = strconv.ParseInt(fields[1], 10, 64)
			if err != nil || cpuUsageUs < 0 {
				return 0, 0, 0, 0, 0, 0, 0, false
			}
			usagePresent = true
		case "user_usec":
			cpuUserUs, _ = strconv.ParseInt(fields[1], 10, 64)
		case "system_usec":
			cpuSysUs, _ = strconv.ParseInt(fields[1], 10, 64)
		}
	}
	if !usagePresent {
		return 0, 0, 0, 0, 0, 0, 0, false
	}
	if peak, err := os.ReadFile(filepath.Join(path, "memory.peak")); err == nil {
		memPeak, _ = strconv.ParseInt(strings.TrimSpace(string(peak)), 10, 64)
	}
	if ioData, err := os.ReadFile(filepath.Join(path, "io.stat")); err == nil {
		for _, line := range strings.Split(string(ioData), "\n") {
			fields := strings.Fields(line)
			for _, field := range fields {
				kv := strings.SplitN(field, "=", 2)
				if len(kv) != 2 {
					continue
				}
				switch kv[0] {
				case "rbytes":
					readBytes, _ = strconv.ParseInt(kv[1], 10, 64)
				case "wbytes":
					writeBytes, _ = strconv.ParseInt(kv[1], 10, 64)
				}
			}
		}
	}
	if pidData, err := os.ReadFile(filepath.Join(path, "pids.current")); err == nil {
		pids, _ = strconv.Atoi(strings.TrimSpace(string(pidData)))
	}
	ok = true
	return
}

// Finish stops sampling and returns the final merged stats.  When the
// per-execution cgroup was created, its exact counters replace the sampled
// process-tree values (cpu/mem/io), and the artifact is labelled cgroup-v2.
func (c *resourceCollector) Finish(tsEnd time.Time) resourceStats {
	close(c.done)
	overlapped := finishEnvironmentCall(c.execID)
	c.mu.Lock()
	defer c.mu.Unlock()

	stats := resourceStats{
		CgroupPath:               c.cgroupPath,
		Source:                   "process-tree",
		MonitorSource:            "psutil-process-tree",
		AttributionSource:        "tool-bridge-pgid",
		TsEnd:                    float64(tsEnd.UnixNano()) / 1e9,
		CPUUserSeconds:           c.cpuUserSeconds,
		CPUSystemSeconds:         c.cpuSysSeconds,
		RSSBeforeBytes:           c.rssBeforeKiB * 1024,
		RSSAfterBytes:            c.rssAfterKiB * 1024,
		RSSPeakBytes:             c.rssPeakKiB * 1024,
		ReadBytesDelta:           c.readBytes,
		WriteBytesDelta:          c.writeBytes,
		PidCount:                 c.maxPidCount,
		SamplingIntervalMS:       int64(c.intervalMS),
		SamplingPointCount:       c.pointCount,
		SamplingQuality:          "degraded",
		CPUSource:                "procfs-process-tree",
		MemorySource:             "procfs-process-tree",
		DiskSource:               "procfs-process-tree",
		NetworkSource:            "unavailable",
		FallbackUsed:             true,
		CgroupSetupError:         c.cgroupSetupError,
		CgroupAttachmentVerified: c.cgroupAttachmentVerified,
		CollectorErrors:          []string{},
	}
	if !c.executionStarted.IsZero() {
		stats.TsStart = float64(c.executionStarted.UnixNano()) / 1e9
		stats.DurationMS = tsEnd.Sub(c.executionStarted).Milliseconds()
	}
	stats.MemoryMeasurement = "guest_memtotal_minus_memavailable"
	stats.MemoryEnvironmentID = guestEnvironmentID()
	if overlapped {
		stats.MemoryUnavailableReason = "overlapping_environment_calls"
	} else if c.environmentSamplesTruncated {
		stats.MemoryUnavailableReason = "memory_timeline_truncated"
	} else if c.executionStarted.IsZero() {
		stats.MemoryUnavailableReason = "execution_window_unavailable"
	} else {
		var baseline *environmentMemorySample
		var inside []environmentMemorySample
		previous := c.executionStarted
		gap := false
		for i := range c.environmentSamples {
			sample := &c.environmentSamples[i]
			if !sample.at.After(c.executionStarted) {
				baseline = sample
			} else if !sample.at.After(tsEnd) {
				if sample.at.Before(previous) || sample.at.Sub(previous) > 150*time.Millisecond {
					gap = true
				}
				previous = sample.at
				inside = append(inside, *sample)
			}
		}
		if baseline == nil || c.executionStarted.Sub(baseline.at) > 150*time.Millisecond {
			stats.MemoryUnavailableReason = "stale_memory_baseline"
		} else if len(inside) == 0 {
			stats.MemoryUnavailableReason = "no_in_execution_memory_sample"
		} else if gap || tsEnd.Sub(inside[len(inside)-1].at) > 150*time.Millisecond {
			stats.MemoryUnavailableReason = "memory_sampling_gap"
		} else {
			peak := inside[0].bytes
			for _, sample := range inside[1:] {
				if sample.bytes > peak {
					peak = sample.bytes
				}
			}
			stats.MemoryBaselineBytes = baseline.bytes
			stats.MemoryTotalPeakBytes = peak
			if peak > baseline.bytes {
				stats.MemoryExtraPeakBytes = peak - baseline.bytes
			}
			stats.MemoryEligible = true
			stats.MemoryTimeline = append(stats.MemoryTimeline,
				[2]float64{float64(baseline.at.UnixNano()) / 1e9, float64(baseline.bytes)})
			for _, sample := range inside {
				stats.MemoryTimeline = append(stats.MemoryTimeline,
					[2]float64{float64(sample.at.UnixNano()) / 1e9, float64(sample.bytes)})
			}
		}
	}
	if !c.firstSample.IsZero() && !c.lastSample.IsZero() {
		stats.SamplingCoverageMS = c.lastSample.Sub(c.firstSample).Milliseconds()
	}
	if c.pointCount == 0 || c.maxPidCount == 0 {
		stats.SamplingQuality = "invalid"
	}
	if stats.CgroupSetupError != "" {
		stats.CollectorErrors = append(stats.CollectorErrors, stats.CgroupSetupError)
	}
	stats.CPUTimeSeconds = stats.CPUUserSeconds + stats.CPUSystemSeconds

	if c.cgroupOK && c.cgroupPath != "" {
		if !c.cgroupAttachmentVerified {
			stats.CgroupReadError = "execution cgroup membership was not verified before gate release"
		} else if usageUs, userUs, sysUs, memPeak, rBytes, wBytes, pids, ok := readCgroupCounters(c.cgroupPath); ok {
			// Membership was established before the gated child ran. Preserve
			// observed zero counters; a positive CPU threshold confuses short
			// executions with unused cgroups and caused spurious fallback.
			stats.Source = "cgroup-v2"
			stats.MonitorSource = "cgroup-v2"
			stats.SamplingQuality = "valid"
			stats.CPUSource = "cgroup-v2-cpu.stat"
			stats.DiskSource = "cgroup-v2-io.stat"
			stats.CPUUserSeconds = float64(userUs) / 1e6
			stats.CPUSystemSeconds = float64(sysUs) / 1e6
			stats.CPUTimeSeconds = float64(usageUs) / 1e6
			if memPeak > 0 { // memory.peak may be absent on older guest kernels
				stats.RSSPeakBytes = memPeak
				stats.MemorySource = "cgroup-v2-memory.peak"
				stats.FallbackUsed = false
			}
			stats.ReadBytesDelta = rBytes
			stats.WriteBytesDelta = wBytes
			stats.PidCount = pids
		} else {
			stats.CgroupReadError = "read cgroup cpu.stat failed or usage_usec is missing/invalid"
		}
		if stats.CgroupReadError != "" {
			stats.CollectorErrors = append(stats.CollectorErrors, stats.CgroupReadError)
		}
		cleanupCgroup(c.cgroupPath)
	}
	return stats
}

// cleanupCgroup best-effort moves any lingering pids back to the parent and
// removes the per-exec cgroup.
func cleanupCgroup(path string) {
	parent := filepath.Dir(path)
	if data, err := os.ReadFile(filepath.Join(path, "cgroup.procs")); err == nil {
		for _, pid := range strings.Fields(string(data)) {
			_ = os.WriteFile(filepath.Join(parent, "cgroup.procs"), []byte(pid+"\n"), 0644)
		}
	}
	_ = os.Remove(path)
}

// writeResourceArtifact persists the per-execution resource artifact in the
// ClawTune cgroup_resource_v1 layout: <traceDir>/tool-resource/
// cgroup-resource-<execution_id>.json.
func writeResourceArtifact(execID string, stats resourceStats, traceDir string) {
	artifact := map[string]any{
		"schema":                     "cgroup_resource_v1",
		"execution_id":               execID,
		"tool_call_id":               nil,
		"tool_name":                  "",
		"source":                     stats.Source,
		"monitor_source":             stats.MonitorSource,
		"attribution_source":         stats.AttributionSource,
		"ts_start":                   stats.TsStart,
		"ts_end":                     stats.TsEnd,
		"duration_ms":                stats.DurationMS,
		"cpu_time_s":                 stats.CPUTimeSeconds,
		"cgroup_path":                stats.CgroupPath,
		"cpu_utilization_avg_cores":  cpuUtilization(stats.CPUTimeSeconds, stats.DurationMS),
		"memory_rss_before_bytes":    stats.RSSBeforeBytes,
		"memory_rss_after_bytes":     stats.RSSAfterBytes,
		"memory_rss_peak_bytes":      stats.RSSPeakBytes,
		"disk_read_bytes_delta":      stats.ReadBytesDelta,
		"disk_write_bytes_delta":     stats.WriteBytesDelta,
		"network_rx_bytes_delta":     nil,
		"network_tx_bytes_delta":     nil,
		"sampling_interval_ms":       stats.SamplingIntervalMS,
		"sampling_point_count":       stats.SamplingPointCount,
		"sampling_quality":           stats.SamplingQuality,
		"sampling_coverage_ms":       stats.SamplingCoverageMS,
		"cpu_source":                 stats.CPUSource,
		"memory_source":              stats.MemorySource,
		"memory_baseline_bytes":      stats.MemoryBaselineBytes,
		"memory_total_peak_bytes":    stats.MemoryTotalPeakBytes,
		"memory_extra_peak_bytes":    stats.MemoryExtraPeakBytes,
		"memory_measurement":         stats.MemoryMeasurement,
		"memory_environment_id":      stats.MemoryEnvironmentID,
		"memory_eligible":            stats.MemoryEligible,
		"memory_unavailable_reason":  nilIfEmpty(stats.MemoryUnavailableReason),
		"disk_source":                stats.DiskSource,
		"network_source":             stats.NetworkSource,
		"fallback_used":              stats.FallbackUsed,
		"cgroup_setup_error":         nilIfEmpty(stats.CgroupSetupError),
		"cgroup_read_error":          nilIfEmpty(stats.CgroupReadError),
		"cgroup_attachment_verified": stats.CgroupAttachmentVerified,
		"collector_errors":           stats.CollectorErrors,
		"pmu":                        stats.PMUProfile,
		"independence":               "independent cgroup/procfs resource accounting; not eBPF clause telemetry",
	}
	// The timeline has already been consumed to build the online-learning
	// observation before this artifact is written. Normal runs retain only its
	// aggregates; explicit audit runs can keep the raw per-poll points.
	if os.Getenv("CLAWBOX_RETAIN_RESOURCE_TIMELINES") == "1" {
		artifact["memory_timeline"] = stats.MemoryTimeline
	}
	payload, err := json.Marshal(artifact)
	if err != nil {
		return
	}
	dir := filepath.Join(traceDir, "tool-resource")
	if err := os.MkdirAll(dir, 0700); err != nil {
		return
	}
	path := filepath.Join(dir, fmt.Sprintf("cgroup-resource-%s.json", sanitizeCgroupLeaf(execID)))
	_ = os.WriteFile(path, append(payload, '\n'), 0600)
}

func nilIfEmpty(value string) any {
	if value == "" {
		return nil
	}
	return value
}

func cpuUtilization(cpuSeconds float64, durationMS int64) float64 {
	if durationMS <= 0 {
		return 0
	}
	return cpuSeconds / (float64(durationMS) / 1000.0)
}
