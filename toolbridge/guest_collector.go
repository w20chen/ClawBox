package main

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

const guestCollectorProtocolVersion = 1
const pmuCollectorRequestTimeout = 100 * time.Millisecond

func guestCollectorRequestTimeout() time.Duration {
	seconds := envInt("CLAWTUNE_GUEST_COLLECTOR_TIMEOUT_SECONDS", 120)
	return time.Duration(seconds) * time.Second
}

type guestCollectorResponse struct {
	Timings            map[string]any `json:"timings"`
	TelemetryEvidence  map[string]any `json:"telemetry_evidence"`
	Observation        map[string]any `json:"observation"`
	ObservationError   string         `json:"observation_error"`
	OK                 bool           `json:"ok"`
	Version            int            `json:"v"`
	State              string         `json:"state"`
	Error              string         `json:"error"`
	ArtifactPath       string         `json:"artifact_path"`
	EligibleForKB      bool           `json:"eligible_for_kb"`
	TelemetryQuality   string         `json:"telemetry_quality"`
	CollectionValidity string         `json:"collection_validity"`
	Cleanup            string         `json:"cleanup"`
	LossTotal          int64          `json:"loss_total"`
	BPFRuntime         map[string]any `json:"bpf_runtime"`
	PMUProfile         map[string]any `json:"pmu_profile"`
	PMUQuality         string         `json:"pmu_quality"`
}

type guestCollectorAPI interface {
	Begin(executionID, command, executionCommand, mappingCommand string, transparentSupervisor bool, cgroupPath string, trustedRootPID int, repo string) (guestCollectorResponse, error)
	Finish(executionID string, returnCode int) (guestCollectorResponse, error)
	Abort(executionID string) error
	PMUBegin(executionID string, trustedRootPID int) (guestCollectorResponse, error)
	PMUFinish(executionID string) (guestCollectorResponse, error)
	PMUAbort(executionID string) error
}

type guestCollectorClient struct {
	socket  string
	token   string
	timeout time.Duration
}

func (c *guestCollectorClient) request(values map[string]any) (guestCollectorResponse, error) {
	return c.requestWithTimeout(values, c.timeout)
}

func (c *guestCollectorClient) requestWithTimeout(values map[string]any, timeout time.Duration) (guestCollectorResponse, error) {
	values["v"] = guestCollectorProtocolVersion
	values["token"] = c.token
	connection, err := net.DialTimeout("unix", c.socket, timeout)
	if err != nil {
		return guestCollectorResponse{}, err
	}
	defer connection.Close()
	_ = connection.SetDeadline(time.Now().Add(timeout))
	if err := json.NewEncoder(connection).Encode(values); err != nil {
		return guestCollectorResponse{}, err
	}
	line, err := bufio.NewReader(io.LimitReader(connection, 1048576+1)).ReadBytes('\n')
	if err != nil {
		return guestCollectorResponse{}, err
	}
	if len(line) > 1048576 {
		return guestCollectorResponse{}, errors.New("guest collector response too large")
	}
	var response guestCollectorResponse
	if err := json.Unmarshal(line, &response); err != nil {
		return guestCollectorResponse{}, err
	}
	if !response.OK {
		if response.Error == "" {
			response.Error = "guest collector rejected request"
		}
		return response, errors.New(response.Error)
	}
	if response.Version != guestCollectorProtocolVersion {
		return response, fmt.Errorf("guest collector protocol version %d", response.Version)
	}
	return response, nil
}

func (c *guestCollectorClient) Begin(executionID, command, executionCommand, mappingCommand string, transparentSupervisor bool, cgroupPath string, trustedRootPID int, repo string) (guestCollectorResponse, error) {
	return c.request(map[string]any{
		"op":                     "begin",
		"execution_id":           executionID,
		"command":                command,
		"execution_command":      executionCommand,
		"mapping_command":        mappingCommand,
		"transparent_supervisor": transparentSupervisor,
		"cgroup_path":            cgroupPath,
		"trusted_root_pid":       trustedRootPID,
		"repo":                   repo,
	})
}

func (c *guestCollectorClient) Finish(executionID string, returnCode int) (guestCollectorResponse, error) {
	return c.request(map[string]any{
		"retain_artifact": os.Getenv("CLAWBOX_RETAIN_CLAUSE_TELEMETRY") == "1",
		"op":              "finish",
		"execution_id":    executionID,
		"return_code":     returnCode,
	})
}

func (c *guestCollectorClient) Abort(executionID string) error {
	_, err := c.request(map[string]any{"op": "abort", "execution_id": executionID})
	return err
}

func (c *guestCollectorClient) PMUBegin(executionID string, trustedRootPID int) (guestCollectorResponse, error) {
	return c.requestWithTimeout(map[string]any{
		"op": "pmu_begin", "execution_id": executionID,
		"trusted_root_pid": trustedRootPID,
	}, pmuCollectorRequestTimeout)
}

func (c *guestCollectorClient) PMUFinish(executionID string) (guestCollectorResponse, error) {
	return c.requestWithTimeout(
		map[string]any{"op": "pmu_finish", "execution_id": executionID},
		pmuCollectorRequestTimeout,
	)
}

func (c *guestCollectorClient) PMUAbort(executionID string) error {
	_, err := c.requestWithTimeout(
		map[string]any{"op": "pmu_abort", "execution_id": executionID},
		pmuCollectorRequestTimeout,
	)
	return err
}

type guestCollectorProcess struct {
	client *guestCollectorClient
	cmd    *exec.Cmd
	done   chan error
	once   sync.Once
}

func randomCollectorToken() (string, error) {
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		return "", err
	}
	return hex.EncodeToString(raw), nil
}

// ensureTracefs mounts the Cube guest tracefs before BCC starts. The minimal
// guest kernel supports tracefs, but does not mount it by default. BCC can
// compile its tracepoint program in that state and then fails at attach time
// because the tracepoint id files do not exist. Tool pods carry SYS_ADMIN
// inside their VM specifically for guest-local cgroup/eBPF setup.
func ensureTracefs() error {
	const tracefs = "/sys/kernel/tracing"
	eventID := filepath.Join(tracefs, "events/sched/sched_process_exit/id")
	if _, err := os.Stat(eventID); err == nil {
		return nil
	}
	if err := os.MkdirAll(tracefs, 0755); err != nil {
		return fmt.Errorf("create tracefs mountpoint: %w", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	output, mountErr := exec.CommandContext(
		ctx, "mount", "-t", "tracefs", "tracefs", tracefs,
	).CombinedOutput()
	if _, err := os.Stat(eventID); err == nil {
		return nil
	}
	if mountErr != nil {
		return fmt.Errorf("mount tracefs: %w: %s", mountErr, strings.TrimSpace(string(output)))
	}
	return fmt.Errorf("tracefs mounted without sched_process_exit tracepoint: %s", eventID)
}

func startGuestCollectorProcess() (*guestCollectorProcess, error) {
	helper := os.Getenv("CLAWTUNE_GUEST_COLLECTOR_HELPER")
	if helper == "" {
		return nil, nil
	}
	if err := ensureTracefs(); err != nil {
		return nil, err
	}
	python := os.Getenv("CLAWTUNE_GUEST_COLLECTOR_PYTHON")
	if python == "" {
		python = "/opt/clawtune/venv/bin/python"
	}
	socket := os.Getenv("CLAWTUNE_GUEST_COLLECTOR_SOCKET")
	if socket == "" {
		socket = "/run/clawtune/guest-collector.sock"
	}
	artifactRoot := os.Getenv("CLAWTUNE_GUEST_ARTIFACT_ROOT")
	if artifactRoot == "" {
		artifactRoot = resourceTraceDir() + "/tool-resource"
	}
	token, err := randomCollectorToken()
	if err != nil {
		return nil, err
	}
	cmd := exec.Command(python, helper,
		"--socket", socket,
		"--artifact-root", artifactRoot,
		"--max-active", strconv.Itoa(envInt("TOOL_MAX_CONCURRENCY", 4)),
	)
	cmd.Env = append(os.Environ(), "CLAWTUNE_GUEST_COLLECTOR_TOKEN="+token)
	cmd.Stdout = os.Stderr
	cmd.Stderr = os.Stderr
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	process := &guestCollectorProcess{
		client: &guestCollectorClient{
			socket: socket, token: token, timeout: guestCollectorRequestTimeout(),
		},
		cmd:  cmd,
		done: make(chan error, 1),
	}
	go func() { process.done <- cmd.Wait() }()
	deadline := time.Now().Add(time.Duration(envInt("CLAWTUNE_GUEST_STARTUP_TIMEOUT_SECONDS", 30)) * time.Second)
	for time.Now().Before(deadline) {
		response, healthErr := process.client.request(map[string]any{"op": "health"})
		if healthErr == nil && response.State == "ready" {
			return process, nil
		}
		select {
		case processErr := <-process.done:
			return nil, fmt.Errorf("guest collector helper exited: %w", processErr)
		default:
		}
		time.Sleep(100 * time.Millisecond)
	}
	process.Stop()
	return nil, errors.New("guest collector helper did not become ready")
}

func (p *guestCollectorProcess) Stop() {
	if p == nil {
		return
	}
	p.once.Do(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		connection, err := (&net.Dialer{}).DialContext(ctx, "unix", p.client.socket)
		if err == nil {
			_ = json.NewEncoder(connection).Encode(map[string]any{
				"v": guestCollectorProtocolVersion, "token": p.client.token, "op": "shutdown",
			})
			_ = connection.Close()
		}
		select {
		case <-p.done:
		case <-time.After(3 * time.Second):
			_ = p.cmd.Process.Kill()
			<-p.done
		}
	})
}
