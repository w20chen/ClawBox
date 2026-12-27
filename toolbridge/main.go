package main

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"golang.org/x/crypto/ssh"
)

const version = "0.1.0"

type executionLog struct {
	CollectorTimings        map[string]any   `json:"collector_timings,omitempty"`
	ProgressTimings         []progressTiming `json:"progress_timings,omitempty"`
	ProcessStartSeconds     float64          `json:"process_start_seconds,omitempty"`
	ShellReadySeconds       float64          `json:"shell_ready_seconds,omitempty"`
	CgroupSetupSeconds      float64          `json:"cgroup_setup_seconds,omitempty"`
	ResourceStartSeconds    float64          `json:"resource_start_seconds,omitempty"`
	PMUBeginSeconds         float64          `json:"pmu_begin_seconds,omitempty"`
	CollectorBeginSeconds   float64          `json:"collector_begin_seconds,omitempty"`
	PreCommandSeconds       float64          `json:"pre_command_seconds,omitempty"`
	PayloadWindowSeconds    float64          `json:"payload_window_seconds,omitempty"`
	PMUFinishSeconds        float64          `json:"pmu_finish_seconds,omitempty"`
	CollectorDrainSeconds   float64          `json:"collector_drain_seconds,omitempty"`
	ResourceCollectSeconds  float64          `json:"resource_collect_seconds,omitempty"`
	CollectorFinishSeconds  float64          `json:"collector_finish_seconds,omitempty"`
	ResourceArtifactSeconds float64          `json:"resource_artifact_seconds,omitempty"`
	KBPostSeconds           float64          `json:"kb_post_seconds,omitempty"`
	PostCommandSeconds      float64          `json:"post_command_seconds,omitempty"`
	TelemetryEvidence       map[string]any   `json:"telemetry_evidence,omitempty"`
	KBStatus                string           `json:"kb_status,omitempty"`
	KBGeneration            int64            `json:"kb_generation,omitempty"`
	KBError                 string           `json:"kb_error,omitempty"`
	Timestamp               string           `json:"timestamp"`
	CellID                  string           `json:"cell_id"`
	TaskID                  string           `json:"task_id"`
	ExecutionID             string           `json:"execution_id"`
	ExecutionSource         string           `json:"execution_source"`
	CommandSHA256           string           `json:"command_sha256"`
	CommandBytes            int              `json:"command_bytes"`
	EffectiveSHA256         string           `json:"effective_command_sha256"`
	EffectiveBytes          int              `json:"effective_command_bytes"`
	DurationMS              int64            `json:"duration_ms"`
	ExitCode                int              `json:"exit_code"`
	TimedOut                bool             `json:"timed_out"`
	Cancelled               bool             `json:"cancelled"`
	StdoutBytes             int64            `json:"stdout_bytes"`
	StderrBytes             int64            `json:"stderr_bytes"`
	OutputTruncated         bool             `json:"output_truncated"`
	UserCPUMS               int64            `json:"user_cpu_ms"`
	SystemCPUMS             int64            `json:"system_cpu_ms"`
	MaxRSSKiB               int64            `json:"max_rss_kib"`
	TelemetryState          string           `json:"telemetry_state"`
	TelemetryError          string           `json:"telemetry_error,omitempty"`
	TelemetryArtifact       string           `json:"telemetry_artifact,omitempty"`
	TelemetryEligible       bool             `json:"telemetry_eligible_for_kb"`
	TelemetryQuality        string           `json:"telemetry_quality,omitempty"`
	TelemetryValidity       string           `json:"telemetry_collection_validity,omitempty"`
	TelemetryCleanup        string           `json:"telemetry_cleanup,omitempty"`
	TelemetryLossTotal      int64            `json:"telemetry_loss_total"`
	PMUState                string           `json:"pmu_state,omitempty"`
	PMUQuality              string           `json:"pmu_quality,omitempty"`
	PMUError                string           `json:"pmu_error,omitempty"`
	PMUArtifact             string           `json:"pmu_artifact,omitempty"`
}

var executionLogMu sync.Mutex
var guestCollector guestCollectorAPI
var guestCollectorError string

const cancelCommandPrefix = "__CLAWBOX_CANCEL__ "
const identityCommandV1 = `: __CLAWBOX_IDENTITY_V1__; printf %s "$TASK_ID"`

var activeExecutions sync.Map // execution ID -> cancellation channel

func cancelExecution(executionID string) bool {
	value, ok := activeExecutions.Load(executionID)
	if !ok {
		return false
	}
	select {
	case value.(chan struct{}) <- struct{}{}:
	default:
	}
	return true
}

func persistExecutionLog(record executionLog) {
	encoded, _ := json.Marshal(record)
	log.Print(string(encoded))
	path := os.Getenv("TOOL_BRIDGE_LOG_PATH")
	if path == "" {
		path = "/testbed/.clawbox/tool-bridge.jsonl"
	}
	executionLogMu.Lock()
	defer executionLogMu.Unlock()
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		log.Printf("tool bridge audit directory failed: %v", err)
		return
	}
	file, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		log.Printf("tool bridge audit open failed: %v", err)
		return
	}
	defer file.Close()
	_, _ = file.Write(append(encoded, '\n'))
}

type limitedStream struct {
	mu        sync.Mutex
	dst       io.Writer
	limit     int64
	total     int64
	written   int64
	truncated bool
}

func (w *limitedStream) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.total += int64(len(p))
	remaining := w.limit - w.written
	if remaining <= 0 {
		w.truncated = true
		return len(p), nil
	}
	part := p
	if int64(len(part)) > remaining {
		part = part[:remaining]
		w.truncated = true
	}
	n, err := w.dst.Write(part)
	w.written += int64(n)
	if err != nil {
		return n, err
	}
	return len(p), nil
}

func envInt(name string, fallback int) int {
	return envIntMin(name, fallback, 1)
}

func envIntMin(name string, fallback, minimum int) int {
	value := strings.TrimSpace(os.Getenv(name))
	if value == "" {
		return fallback
	}
	parsed, err := strconv.Atoi(value)
	if err != nil || parsed < minimum {
		log.Fatalf("invalid %s=%q", name, value)
	}
	return parsed
}

func loadServerConfig(hostKeyPath, authorizedKeysPath string) *ssh.ServerConfig {
	hostPEM, err := os.ReadFile(hostKeyPath)
	if err != nil {
		log.Fatalf("read host key: %v", err)
	}
	signer, err := ssh.ParsePrivateKey(hostPEM)
	if err != nil {
		log.Fatalf("parse host key: %v", err)
	}
	authorized, err := os.ReadFile(authorizedKeysPath)
	if err != nil {
		log.Fatalf("read authorized key: %v", err)
	}
	key, _, _, _, err := ssh.ParseAuthorizedKey(authorized)
	if err != nil {
		log.Fatalf("parse authorized key: %v", err)
	}
	wanted := ssh.FingerprintSHA256(key)
	config := &ssh.ServerConfig{
		NoClientAuth: false,
		PublicKeyCallback: func(metadata ssh.ConnMetadata, candidate ssh.PublicKey) (*ssh.Permissions, error) {
			if metadata.User() != "executor" {
				return nil, errors.New("SSH user must be executor")
			}
			if ssh.FingerprintSHA256(candidate) != wanted {
				return nil, errors.New("public key is not authorized for this task")
			}
			return &ssh.Permissions{Extensions: map[string]string{"fingerprint": wanted}}, nil
		},
	}
	config.AddHostKey(signer)
	return config
}

func decodeSSHString(payload []byte) (string, error) {
	if len(payload) < 4 {
		return "", errors.New("short SSH string")
	}
	size := int(binary.BigEndian.Uint32(payload[:4]))
	if size < 0 || size != len(payload)-4 {
		return "", errors.New("invalid SSH string length")
	}
	return string(payload[4 : 4+size]), nil
}

func randomID() string {
	value := make([]byte, 16)
	if _, err := rand.Read(value); err != nil {
		return fmt.Sprintf("fallback-%d", time.Now().UnixNano())
	}
	return hex.EncodeToString(value)
}

func durationMS(value time.Duration) int64 { return value.Milliseconds() }

// clawboxExecEnvelopePrefix is a single-line marker the ClawTune plugin
// prepends to an exec command (in hook-only mode) so the tool bridge adopts
// the runtime-generated execution_id instead of minting its own.  This gives
// an exact join key between the ClawTune span and the bridge execution record
// (no time-window heuristic).
const clawboxExecEnvelopePrefix = "__CBX_EXEC_1__"

type execEnvelope struct {
	Version           int    `json:"v"`
	ExecutionID       string `json:"execution_id"`
	ProfileCommandB64 string `json:"profile_command_b64"`
}

// parseExecEnvelope splits an optional runtime envelope from the actual shell
// command.  A command that does not carry the envelope prefix is returned
// unchanged with ok=false so the bridge stays fully backward compatible with
// raw commands.  Any malformed envelope also degrades to the raw command.
func parseExecEnvelope(command string) (payload string, executionID string, profileCommand string, ok bool) {
	marker := strings.Index(command, clawboxExecEnvelopePrefix)
	if marker < 0 {
		return command, "", command, false
	}
	rest := command[marker+len(clawboxExecEnvelopePrefix):]
	newline := strings.IndexByte(rest, '\n')
	if newline < 0 {
		return command, "", command, false
	}
	header := strings.TrimSpace(rest[:newline])
	payload = command[:marker] + rest[newline+1:]
	executionID = header
	var envelope execEnvelope
	if strings.HasPrefix(header, "b64:") {
		decoded, err := base64.RawURLEncoding.DecodeString(strings.TrimPrefix(header, "b64:"))
		if err != nil || json.Unmarshal(decoded, &envelope) != nil || envelope.Version != 1 {
			return command, "", command, false
		}
		executionID = envelope.ExecutionID
	} else if strings.HasPrefix(header, "{") {
		if err := json.Unmarshal([]byte(header), &envelope); err != nil || envelope.Version != 1 {
			return command, "", command, false
		}
		executionID = envelope.ExecutionID
	}
	if !validEnvelopeExecutionID(executionID) {
		return command, "", command, false
	}
	profileCommand = payload
	if envelope.ProfileCommandB64 != "" {
		decoded, err := base64.RawURLEncoding.DecodeString(envelope.ProfileCommandB64)
		if err != nil || len(decoded) == 0 {
			return command, "", command, false
		}
		profileCommand = string(decoded)
	}
	return payload, executionID, profileCommand, true
}

func validEnvelopeExecutionID(value string) bool {
	if value == "" || len(value) > 128 {
		return false
	}
	for _, char := range value {
		if (char >= 'a' && char <= 'z') || (char >= 'A' && char <= 'Z') ||
			(char >= '0' && char <= '9') || strings.ContainsRune("-_.:", char) {
			continue
		}
		return false
	}
	return true
}

func commandExitCode(err error, timedOut bool) int {
	if timedOut {
		return 124
	}
	if err == nil {
		return 0
	}
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		return exitErr.ExitCode()
	}
	return 127
}

type commandCompletion struct {
	err       error
	ended     time.Time
	timedOut  bool
	cancelled bool
}

// Reap and enforce the payload deadline independently of progress delivery.
// The buffered result retains the actual Wait completion time while the
// caller finishes the ordered start/end acknowledgements.
func waitCommand(cmd *exec.Cmd, deadline time.Time, cancelled, aborted <-chan struct{}) commandCompletion {
	done := make(chan commandCompletion, 1)
	go func() {
		err := cmd.Wait()
		done <- commandCompletion{err: err, ended: time.Now()}
	}()
	timer := time.NewTimer(time.Until(deadline))
	defer timer.Stop()
	timedOut, wasCancelled := false, false
	signal := syscall.SIGTERM
	select {
	case result := <-done:
		return result
	case <-timer.C:
		timedOut = true
	case <-cancelled:
		wasCancelled = true
	case <-aborted:
		signal = syscall.SIGKILL
	}
	// If it completed concurrently, avoid signaling an already reaped PID.
	select {
	case result := <-done:
		return result
	default:
	}
	_ = syscall.Kill(-cmd.Process.Pid, signal)
	grace := time.NewTimer(5 * time.Second)
	defer grace.Stop()
	var result commandCompletion
	select {
	case result = <-done:
	case <-grace.C:
		_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		result = <-done
	}
	result.timedOut, result.cancelled = timedOut, wasCancelled
	return result
}

func runCommand(channel ssh.Channel, rawCommand, workdir string, timeout time.Duration, outputLimit int64) executionLog {
	started := time.Now()
	command, envelopeExecutionID, profileCommand, enveloped := parseExecEnvelope(rawCommand)
	progress := parseProgressControl(rawCommand)
	receipt := predictionReceipt(rawCommand)
	var finalStats *resourceStats
	var observation map[string]any
	var observationError string
	progressError := ""
	progressPolicyError := false
	executionID := envelopeExecutionID
	if !enveloped || executionID == "" {
		executionID = randomID()
	}
	cancelled := make(chan struct{}, 1)
	activeExecutions.Store(executionID, cancelled)
	defer activeExecutions.Delete(executionID)
	executionSource := "bridge-local"
	if enveloped {
		executionSource = "runtime-envelope"
	}
	digest := sha256.Sum256([]byte(profileCommand))
	effectiveDigest := sha256.Sum256([]byte(command))
	// Execute the exact Runtime payload, but choose its progress observer from
	// the original profile command. Runtime wrappers (env, cd, shell quoting)
	// otherwise hide pytest/curl/wget from command-native adapters.
	gateCommand := progress.wrap(command, profileCommand, executionID)
	record := executionLog{
		Timestamp:       started.UTC().Format(time.RFC3339Nano),
		CellID:          os.Getenv("CELL_ID"),
		TaskID:          os.Getenv("TASK_ID"),
		ExecutionID:     executionID,
		ExecutionSource: executionSource,
		CommandSHA256:   hex.EncodeToString(digest[:]),
		CommandBytes:    len(profileCommand),
		EffectiveSHA256: hex.EncodeToString(effectiveDigest[:]),
		EffectiveBytes:  len(command),
		ExitCode:        127,
		TelemetryState:  "unavailable",
	}

	// The pre-exec gate must stay single-threaded so cgroup.procs can move it
	// into a new domain cgroup on Kata guests. A Go child starts runtime threads
	// before user code and is rejected with EOPNOTSUPP by this guest kernel.
	// Start the login shell before the gate so the image's historical profile
	// environment is preserved. FD 4 is a readiness handshake emitted only
	// after profile hooks finish; collection starts after that byte, preventing
	// helpers such as `mesg n` from racing into exact clause attribution.
	// Keep the synchronization operation inside the shell. Spawning `dd` here
	// creates a first-level process inside the measured cgroup that is not part
	// of the user's command and therefore invalidates exact clause attribution.
	gateScript := "printf '\\n' >&4 || exit 125; IFS= read -r CLAWBOX_GATE_RELEASE <&3 || exit 125; exec /bin/sh -c \"$CLAWBOX_GATE_COMMAND\""
	cmd := exec.Command("/bin/sh", "-lc", gateScript)
	cmd.Dir = workdir
	cmd.Env = append(os.Environ(),
		"CLAWBOX_TOOL_EXECUTION_ID="+executionID,
		"CLAWBOX_GATE_COMMAND="+gateCommand,
	)
	if progress != nil && progress.Signals {
		cmd.Env = append(cmd.Env,
			"CLAWTUNE_SIGNAL_INGRESS="+strings.TrimRight(progress.URL, "/")+"/v1/signals",
			"CLAWTUNE_SIGNAL_UPDATE_TOKEN="+progress.Token,
		)
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	// Use an OS pipe instead of assigning the SSH channel directly to Cmd.Stdin.
	// os/exec does not wait for our copy goroutine, so commands that ignore stdin
	// can finish before the SSH client closes its write side. Commands that need
	// stdin (OpenClaw's tar-based file tools and runtime collection scripts) still
	// receive the complete stream.
	stdinRead, stdinWrite, stdinErr := os.Pipe()
	if stdinErr != nil {
		record.TelemetryError = "stdin pipe: " + stdinErr.Error()
		record.DurationMS = time.Since(started).Milliseconds()
		return record
	}
	cmd.Stdin = stdinRead
	stdout := &limitedStream{dst: channel, limit: outputLimit}
	stderr := &limitedStream{dst: channel.Stderr(), limit: outputLimit}
	cmd.Stdout = stdout
	cmd.Stderr = stderr

	var collector *resourceCollector
	var pmuProfile map[string]any
	gateRead, gateWrite, pipeErr := os.Pipe()
	var err error
	var executionEnded time.Time
	var postCommandStarted time.Time
	var readyRead, readyWrite *os.File
	if pipeErr != nil {
		err = pipeErr
	} else {
		readyRead, readyWrite, err = os.Pipe()
		if err == nil {
			cmd.ExtraFiles = []*os.File{gateRead, readyWrite}
			processStartStarted := time.Now()
			err = cmd.Start()
			record.ProcessStartSeconds = time.Since(processStartStarted).Seconds()
			_ = gateRead.Close()
			_ = readyWrite.Close()
			if err == nil {
				readyTimeout := 30 * time.Second
				if timeout < readyTimeout {
					readyTimeout = timeout
				}
				_ = readyRead.SetReadDeadline(time.Now().Add(readyTimeout))
				ready := make([]byte, 1)
				shellReadyStarted := time.Now()
				if _, readyErr := io.ReadFull(readyRead, ready); readyErr != nil {
					_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
					_ = cmd.Wait()
					err = fmt.Errorf("login shell gate readiness: %w", readyErr)
				}
				record.ShellReadySeconds = time.Since(shellReadyStarted).Seconds()
			}
			_ = readyRead.Close()
		} else {
			_ = gateRead.Close()
		}
	}
	_ = stdinRead.Close()
	if err == nil {
		go func() {
			_, _ = io.Copy(stdinWrite, channel)
			_ = stdinWrite.Close()
		}()
	} else {
		_ = stdinWrite.Close()
	}
	if err == nil {
		cgroupStarted := time.Now()
		cgroupPath, cgroupOK, cgroupError := tryPerExecCgroup(executionID, cmd.Process.Pid)
		record.CgroupSetupSeconds = time.Since(cgroupStarted).Seconds()
		if !cgroupOK {
			cgroupPath = ""
		}
		resourceStartStarted := time.Now()
		collector = startResourceCollectorPrepared(
			cmd.Process.Pid, executionID, resourceTraceDir(),
			envInt("CLAWBOX_COLLECT_INTERVAL_MS", 20), cgroupPath, cgroupError,
		)
		record.ResourceStartSeconds = time.Since(resourceStartStarted).Seconds()
		pmuBegun := false
		if guestCollector == nil {
			record.PMUState = "unavailable"
			record.PMUError = guestCollectorError
		} else {
			pmuBeginStarted := time.Now()
			response, pmuErr := guestCollector.PMUBegin(executionID, cmd.Process.Pid)
			record.PMUBeginSeconds = time.Since(pmuBeginStarted).Seconds()
			if pmuErr != nil {
				record.PMUState = "unavailable"
				record.PMUError = pmuErr.Error()
				go func() { _ = guestCollector.PMUAbort(executionID) }()
			} else {
				pmuBegun = true
				record.PMUState = response.State
				pmuProfile = response.PMUProfile
			}
		}
		telemetryBegun := false
		if guestCollector == nil {
			record.TelemetryError = guestCollectorError
			if record.TelemetryError == "" {
				record.TelemetryError = "guest collector helper is not configured"
			}
		} else if !cgroupOK {
			record.TelemetryError = "exclusive cgroup unavailable: " + cgroupError
		} else {
			repo := os.Getenv("CLAWBOX_REPOSITORY")
			if repo == "" {
				repo = os.Getenv("TASK_ID")
			}
			collectorBeginStarted := time.Now()
			response, beginErr := guestCollector.Begin(
				executionID, profileCommand, gateCommand, command,
				progress != nil && progress.Signals, cgroupPath, cmd.Process.Pid, repo,
			)
			record.CollectorBeginSeconds = time.Since(collectorBeginStarted).Seconds()
			if beginErr != nil {
				record.TelemetryState = "failed"
				record.TelemetryError = "begin: " + beginErr.Error()
				// A timed-out request can still complete inside the guest collector
				// after the client is gone. Abort by identity so late completion
				// cannot strand the collector's active slot.
				go func() { _ = guestCollector.Abort(executionID) }()
			} else {
				telemetryBegun = true
				record.TelemetryState = "observing"
				record.TelemetryArtifact = response.ArtifactPath
			}
		}
		executionStarted := time.Now()
		collector.MarkExecutionStart(executionStarted)
		aborted := make(chan struct{}, 1)
		completed := make(chan commandCompletion, 1)
		go func() {
			completed <- waitCommand(cmd, executionStarted.Add(timeout), cancelled, aborted)
		}()
		record.PreCommandSeconds = time.Since(started).Seconds()
		if _, releaseErr := gateWrite.Write([]byte{'\n'}); releaseErr != nil {
			err = releaseErr
			aborted <- struct{}{}
		}
		_ = gateWrite.Close()
		if progressErr := progress.report("start"); progressErr != nil {
			progressError = progressErr.Error()
			if !isProgressDeliveryError(progressErr) {
				progressPolicyError = true
				select {
				case aborted <- struct{}{}:
				default:
				}
			}
		}
		completion := <-completed
		postCommandStarted = time.Now()
		err, executionEnded = completion.err, completion.ended
		record.PayloadWindowSeconds = executionEnded.Sub(executionStarted).Seconds()
		record.TimedOut, record.Cancelled = completion.timedOut, completion.cancelled
		_ = stdinWrite.Close()
		record.ExitCode = commandExitCode(err, record.TimedOut)
		if record.Cancelled {
			record.ExitCode = 130
		}
		if progressErr := progress.report("end"); progressErr != nil {
			progressError = progressErr.Error()
			if !isProgressDeliveryError(progressErr) {
				progressPolicyError = true
			}
		}
		// Read counting FDs immediately at the authoritative process exit. This
		// is independent of the eBPF drain below; its local RPC is bounded and
		// failure never changes the tool result.
		if pmuBegun {
			pmuFinishStarted := time.Now()
			response, pmuErr := guestCollector.PMUFinish(executionID)
			record.PMUFinishSeconds = time.Since(pmuFinishStarted).Seconds()
			if pmuErr != nil {
				record.PMUState = "unavailable"
				record.PMUError = pmuErr.Error()
				go func() { _ = guestCollector.PMUAbort(executionID) }()
			} else {
				record.PMUState = response.State
				record.PMUQuality = response.PMUQuality
				record.PMUArtifact = response.ArtifactPath
				pmuProfile = response.PMUProfile
			}
		}
		if telemetryBegun {
			// The guest collector consumes kernel events asynchronously.  In
			// particular, a short command can exit before the collector's poll
			// loop has drained the exec event that was emitted after Begin.
			// Keep validation fail-closed, but give that already-emitted event a
			// bounded drain window before asking the collector to finalize.
			drainMS := envIntMin("CLAWBOX_GUEST_COLLECTOR_DRAIN_MS", 50, 0)
			if drainMS > 0 {
				drainStarted := time.Now()
				time.Sleep(time.Duration(drainMS) * time.Millisecond)
				record.CollectorDrainSeconds = time.Since(drainStarted).Seconds()
			}
			var response guestCollectorResponse
			var finishErr error
			if receipt != "" && collector != nil {
				resourceCollectStarted := time.Now()
				stats := collector.Finish(executionEnded)
				record.ResourceCollectSeconds = time.Since(resourceCollectStarted).Seconds()
				stats.PMUProfile = pmuProfile
				finalStats = &stats
				if extended, ok := guestCollector.(interface {
					FinishWithResources(string, int, string, resourceStats, bool, bool, string) (guestCollectorResponse, error)
				}); ok {
					collectorFinishStarted := time.Now()
					response, finishErr = extended.FinishWithResources(executionID, record.ExitCode, receipt, stats, record.TimedOut, record.Cancelled, envelopeField(rawCommand, "tool_name"))
					record.CollectorFinishSeconds = time.Since(collectorFinishStarted).Seconds()
				} else {
					finishErr = fmt.Errorf("guest collector lacks host KB protocol")
				}
			} else {
				collectorFinishStarted := time.Now()
				response, finishErr = guestCollector.Finish(executionID, record.ExitCode)
				record.CollectorFinishSeconds = time.Since(collectorFinishStarted).Seconds()
			}
			if finishErr != nil {
				record.TelemetryState = "failed"
				record.TelemetryError = "finish: " + finishErr.Error()
				_ = guestCollector.Abort(executionID)
			} else {
				observation = response.Observation
				observationError = response.ObservationError
				record.CollectorTimings = response.Timings
				record.TelemetryEvidence = response.TelemetryEvidence
				record.TelemetryState = "complete"
				record.TelemetryArtifact = response.ArtifactPath
				record.TelemetryEligible = response.EligibleForKB
				record.TelemetryQuality = response.TelemetryQuality
				record.TelemetryValidity = response.CollectionValidity
				record.TelemetryCleanup = response.Cleanup
				record.TelemetryLossTotal = response.LossTotal
			}
		}
	} else {
		if gateRead != nil {
			_ = gateRead.Close()
		}
		if gateWrite != nil {
			_ = gateWrite.Close()
		}
	}
	ended := executionEnded
	if ended.IsZero() {
		ended = time.Now()
	}
	record.DurationMS = durationMS(ended.Sub(started))
	record.StdoutBytes = stdout.total
	record.StderrBytes = stderr.total
	record.OutputTruncated = stdout.truncated || stderr.truncated
	if progressError != "" {
		if record.TelemetryError == "" {
			record.TelemetryError = progressError
		} else {
			record.TelemetryError += "; progress: " + progressError
		}
		if progressPolicyError {
			record.ExitCode = 125
		}
	}
	if progress != nil {
		record.ProgressTimings = progress.Timings
	}
	if cmd.Process == nil {
		record.ExitCode = commandExitCode(err, record.TimedOut)
	}
	// Prefer the real per-execution numbers from the process-tree/cgroup
	// collector over the direct-child (shell) rusage that the old code read.
	if collector != nil {
		var stats resourceStats
		if finalStats != nil {
			stats = *finalStats
		} else {
			resourceCollectStarted := time.Now()
			stats = collector.Finish(ended)
			record.ResourceCollectSeconds = time.Since(resourceCollectStarted).Seconds()
		}
		stats.PMUProfile = pmuProfile
		record.UserCPUMS = int64(stats.CPUUserSeconds * 1000)
		record.SystemCPUMS = int64(stats.CPUSystemSeconds * 1000)
		record.MaxRSSKiB = stats.RSSPeakBytes / 1024
		artifactStarted := time.Now()
		writeResourceArtifact(executionID, stats, resourceTraceDir())
		record.ResourceArtifactSeconds = time.Since(artifactStarted).Seconds()
	} else if cmd.ProcessState != nil {
		record.UserCPUMS = durationMS(cmd.ProcessState.UserTime())
		record.SystemCPUMS = durationMS(cmd.ProcessState.SystemTime())
		if usage, ok := cmd.ProcessState.SysUsage().(*syscall.Rusage); ok {
			record.MaxRSSKiB = usage.Maxrss
		}
	}
	if receipt != "" {
		if observation == nil {
			record.KBStatus, record.KBError = "degraded", "compact Tool observation unavailable"
			if observationError != "" {
				record.KBError += fmt.Sprintf(": %.256s", observationError)
			}
		} else {
			postStarted := time.Now()
			status, generation, updateErr := postKnowledge(observation)
			record.KBPostSeconds = time.Since(postStarted).Seconds()
			if updateErr != nil {
				record.KBStatus, record.KBError = "degraded", updateErr.Error()
			} else {
				record.KBStatus, record.KBGeneration = status, generation
			}
		}
	}
	if !postCommandStarted.IsZero() {
		record.PostCommandSeconds = time.Since(postCommandStarted).Seconds()
	}
	return record
}

// stdioChannel adapts the existing execution/collector path to a one-shot
// process invoked through CubeSandbox's commands API. It deliberately does
// not open an SSH listener or add another transport.
type stdioChannel struct{}

func (stdioChannel) Read(p []byte) (int, error)                     { return os.Stdin.Read(p) }
func (stdioChannel) Write(p []byte) (int, error)                    { return os.Stdout.Write(p) }
func (stdioChannel) Close() error                                   { return nil }
func (stdioChannel) CloseWrite() error                              { return nil }
func (stdioChannel) SendRequest(string, bool, []byte) (bool, error) { return false, nil }
func (stdioChannel) Stderr() io.ReadWriter                          { return os.Stderr }

func connectExistingGuestCollector() guestCollectorAPI {
	socket := os.Getenv("CLAWTUNE_GUEST_COLLECTOR_SOCKET")
	if socket == "" {
		socket = "/run/clawtune/guest-collector.sock"
	}
	tokenPath := os.Getenv("CLAWTUNE_GUEST_COLLECTOR_TOKEN_FILE")
	if tokenPath == "" {
		tokenPath = "/run/clawtune/guest-collector.token"
	}
	deadline := time.Now().Add(10 * time.Second)
	var lastError error
	unavailablePath := "/var/log/clawtune-guest-collector.unavailable"
	if reason, err := os.ReadFile(unavailablePath); err == nil {
		guestCollectorError = "guest collector unavailable: " + strings.TrimSpace(string(reason))
		return nil
	}
	for time.Now().Before(deadline) {
		token, err := os.ReadFile(tokenPath)
		if err == nil && strings.TrimSpace(string(token)) != "" {
			client := &guestCollectorClient{
				socket: socket, token: strings.TrimSpace(string(token)),
				timeout: guestCollectorRequestTimeout(),
			}
			response, healthErr := client.request(map[string]any{"op": "health"})
			if healthErr == nil && response.State == "ready" {
				return client
			}
			lastError = healthErr
		} else {
			lastError = err
		}
		time.Sleep(100 * time.Millisecond)
	}
	if lastError != nil {
		guestCollectorError = "guest collector unavailable: " + lastError.Error()
	} else {
		guestCollectorError = "guest collector unavailable: readiness timeout"
	}
	return nil
}

func runOneShot(encoded string) int {
	raw, err := base64.StdEncoding.DecodeString(encoded)
	if err != nil {
		fmt.Fprintln(os.Stderr, "invalid --execute-base64 payload")
		return 125
	}
	workdir := os.Getenv("TOOL_BRIDGE_WORKDIR")
	if workdir == "" {
		workdir = "/workspace"
	}
	guestCollector = connectExistingGuestCollector()
	record := runCommand(
		stdioChannel{}, string(raw), workdir,
		time.Duration(envInt("TOOL_EXEC_TIMEOUT_SECONDS", 300))*time.Second,
		int64(envInt("TOOL_OUTPUT_LIMIT_BYTES", 4*1024*1024)),
	)
	persistExecutionLog(record)
	encodedRecord, _ := json.Marshal(record)
	fmt.Fprintf(os.Stderr, "\nCLAWBOX_TELEMETRY_RECORD=%s\n", encodedRecord)
	return record.ExitCode
}

func respondIdentity(channel ssh.Channel) executionLog {
	started := time.Now()
	digest := sha256.Sum256([]byte(identityCommandV1))
	record := executionLog{
		Timestamp: started.UTC().Format(time.RFC3339Nano), CellID: os.Getenv("CELL_ID"),
		TaskID: os.Getenv("TASK_ID"), ExecutionID: randomID(), ExecutionSource: "ssh-identity-v1",
		CommandSHA256: hex.EncodeToString(digest[:]), CommandBytes: len(identityCommandV1),
		TelemetryState: "control", ExitCode: 1,
	}
	if record.TaskID != "" {
		written, err := io.WriteString(channel, record.TaskID)
		record.StdoutBytes = int64(written)
		if err == nil && written == len(record.TaskID) {
			record.ExitCode = 0
		}
	}
	record.DurationMS = durationMS(time.Since(started))
	return record
}

func handleSession(channel ssh.Channel, requests <-chan *ssh.Request, workdir string, timeout time.Duration, outputLimit int64, semaphore chan struct{}) {
	defer channel.Close()
	for request := range requests {
		if request.Type != "exec" {
			_ = request.Reply(false, nil)
			continue
		}
		command, err := decodeSSHString(request.Payload)
		if err != nil || strings.TrimSpace(command) == "" {
			_ = request.Reply(false, nil)
			return
		}
		_ = request.Reply(true, nil)
		if strings.HasPrefix(command, cancelCommandPrefix) {
			status := uint32(1)
			if cancelExecution(strings.TrimPrefix(command, cancelCommandPrefix)) {
				status = 0
			}
			_, _ = channel.SendRequest("exit-status", false, ssh.Marshal(struct{ Status uint32 }{status}))
			return
		}
		var record executionLog
		if command == identityCommandV1 {
			record = respondIdentity(channel)
		} else {
			semaphore <- struct{}{}
			defer func() { <-semaphore }()
			record = runCommand(channel, command, workdir, timeout, outputLimit)
		}
		persistExecutionLog(record)
		_, _ = channel.SendRequest("exit-status", false, ssh.Marshal(struct{ Status uint32 }{uint32(record.ExitCode)}))
		return
	}
}

func handleConnection(raw net.Conn, config *ssh.ServerConfig, workdir string, timeout time.Duration, outputLimit int64, semaphore chan struct{}) {
	defer raw.Close()
	_ = raw.SetDeadline(time.Now().Add(30 * time.Second))
	connection, channels, requests, err := ssh.NewServerConn(raw, config)
	if err != nil {
		log.Printf("ssh handshake failed remote=%s error=%q", raw.RemoteAddr(), err)
		return
	}
	// The Runtime may reuse this authenticated SSH connection. The handshake
	// deadline must not become the lifetime of later commands; arm a fresh
	// bounded deadline for every accepted session channel instead.
	if err := raw.SetDeadline(time.Time{}); err != nil {
		log.Printf("ssh handshake deadline clear failed remote=%s error=%q", raw.RemoteAddr(), err)
		return
	}
	defer connection.Close()
	go ssh.DiscardRequests(requests)
	for incoming := range channels {
		if incoming.ChannelType() != "session" {
			_ = incoming.Reject(ssh.UnknownChannelType, "only session channels are supported")
			continue
		}
		if err := raw.SetDeadline(time.Now().Add(timeout + 30*time.Second)); err != nil {
			log.Printf("ssh command deadline failed remote=%s error=%q", raw.RemoteAddr(), err)
			_ = incoming.Reject(ssh.ConnectionFailed, "command deadline unavailable")
			return
		}
		channel, channelRequests, err := incoming.Accept()
		if err != nil {
			continue
		}
		// Commands in one Tool VM queue for workspace semantics. Each Agent has
		// its own bridge/semaphore, so a long command never serializes unrelated
		// Agents.
		go func() {
			handleSession(channel, channelRequests, workdir, timeout, outputLimit, semaphore)
		}()
	}
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--self-test" {
		fmt.Printf("{\"name\":\"clawbox-tool-bridge\",\"version\":%q,\"arch\":%q,\"progress_events\":true,\"tool_progress_signals\":true,\"collector_drain_zero\":true,\"kb_async_ack\":true,\"ssh_identity_v1\":true}\n", version, runtime.GOARCH)
		if runtime.GOARCH != "arm64" {
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--prepare-collector" {
		if err := ensureTracefs(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 3 && os.Args[1] == "--execute-base64" {
		os.Exit(runOneShot(os.Args[2]))
	}
	address := os.Getenv("TOOL_BRIDGE_LISTEN")
	if address == "" {
		address = "0.0.0.0:2222"
	}
	workdir := os.Getenv("TOOL_BRIDGE_WORKDIR")
	if workdir == "" {
		workdir = "/testbed"
	}
	if info, err := os.Stat(workdir); err != nil || !info.IsDir() {
		log.Fatalf("task workdir is unavailable: %s", workdir)
	}
	hostKey := os.Getenv("TOOL_BRIDGE_HOST_KEY")
	if hostKey == "" {
		hostKey = "/var/run/secrets/tool-ssh/ssh_host_ed25519_key"
	}
	authorizedKey := os.Getenv("TOOL_BRIDGE_AUTHORIZED_KEY")
	if authorizedKey == "" {
		authorizedKey = "/var/run/secrets/tool-ssh/id_ed25519.pub"
	}
	config := loadServerConfig(hostKey, authorizedKey)
	if _, err := os.Stat("/run/clawtune/prewarmed"); err == nil {
		guestCollector = connectExistingGuestCollector()
		if guestCollector == nil {
			log.Fatalf("prewarmed %s", guestCollectorError)
		}
		log.Printf("guest collector ready (restored resident process)")
	} else {
		collectorProcess, collectorErr := startGuestCollectorProcess()
		if collectorErr != nil {
			guestCollectorError = collectorErr.Error()
			log.Printf("guest collector unavailable: %v", collectorErr)
		} else if collectorProcess != nil {
			guestCollector = collectorProcess.client
			defer collectorProcess.Stop()
			log.Printf("guest collector ready")
		}
	}
	timeout := time.Duration(envInt("TOOL_EXEC_TIMEOUT_SECONDS", 300)) * time.Second
	outputLimit := int64(envInt("TOOL_OUTPUT_LIMIT_BYTES", 4*1024*1024))
	semaphore := make(chan struct{}, envInt("TOOL_MAX_CONCURRENCY", 4))
	listener, err := net.Listen("tcp", address)
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("tool bridge ready address=%s workdir=%s arch=%s", address, workdir, runtime.GOARCH)
	for {
		connection, err := listener.Accept()
		if err != nil {
			log.Printf("accept failed: %v", err)
			continue
		}
		go handleConnection(connection, config, workdir, timeout, outputLimit, semaphore)
	}
}
