// Command native-hook forwards one host event to an already running listener.
// Build via deployment.build_native_hook, including both stdio modes.
package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"flag"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"time"
	"unicode/utf8"
)

const (
	maxInput    = 8 << 20
	maxRequest  = 1 << 20 // resource_client.MAX_REQUEST, including the envelope
	maxResponse = 8 << 20
)

type options struct {
	home, client, binding string
	catalogPin            string
	railOnly              bool
	fallback              []string
	mcpReply              func([]byte) bool
}

type endpoint struct {
	Port    int
	Token   string
	Version int `json:"native_hook_version"`
	Channel int `json:"native_channel_version"`
}

type reply struct {
	Output      json.RawMessage
	Ack         *bool
	Fallback    bool
	BrokerError json.RawMessage `json:"broker_error"`
}

func main() {
	var opt options
	var relay bool
	var memoryPython string
	var bridge string
	flags := flag.NewFlagSet("native-hook", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	flags.BoolVar(&relay, "mcp", false, "host-owned stdio hook relay")
	flags.StringVar(&bridge, "codex-stdio", "", "shared Codex stdio with fixed Python compatibility entry")
	flags.StringVar(&opt.catalogPin, "codex-catalog", "", "SHA-256 of the installed Codex public tool declarations")
	flags.StringVar(&memoryPython, "memory-python", "", "installed memory fallback interpreter")
	flags.StringVar(&opt.home, "home", "", "listener home")
	flags.StringVar(&opt.client, "client", "", "codex or claude")
	flags.StringVar(&opt.binding, "binding", "", "pre-registered Rail binding")
	flags.BoolVar(&opt.railOnly, "rail-only", false, "separate memory handler")
	if flags.Parse(os.Args[1:]) != nil || !filepath.IsAbs(opt.home) ||
		(opt.client != "codex" && opt.client != "claude") || (opt.railOnly && opt.binding == "") {
		os.Exit(2)
	}
	opt.fallback = flags.Args()
	if len(opt.fallback) > 0 && (os.Args[len(os.Args)-len(opt.fallback)-1] != "--" ||
		!filepath.IsAbs(opt.fallback[0])) {
		os.Exit(2)
	}

	if opt.catalogPin != "" && bridge == "" {
		os.Exit(2)
	}
	if bridge != "" {
		if relay || opt.client != "codex" || opt.railOnly || !filepath.IsAbs(bridge) || !filepath.IsAbs(memoryPython) || len(opt.fallback) == 0 || !validBinding(opt.binding) {
			os.Exit(2)
		}
		os.Exit(opt.shared(bridge, memoryPython))
	}
	if relay {
		if opt.binding == "" || opt.railOnly || (memoryPython != "" && !filepath.IsAbs(memoryPython)) {
			os.Exit(2)
		}
		os.Exit(opt.serveMCP(memoryPython))
	}

	// Keep the legacy optional budget. Rail's mandatory task packet has its
	// own longer host timeout. One deadline covers split input, RPC and ACK.
	budget := 1750 * time.Millisecond
	if opt.binding != "" {
		budget = 8 * time.Second
	}
	ctx, cancel := context.WithTimeout(context.Background(), budget)
	status := opt.run(ctx)
	cancel()
	os.Exit(status)
}

// Windows anonymous pipes do not support SetReadDeadline. The process exits
// even if the writer leaves a partial event open or stops draining stdout.
func readEvent(ctx context.Context) []byte {
	input := make(chan []byte, 1)
	go func() {
		data, err := io.ReadAll(io.LimitReader(os.Stdin, maxInput+1))
		if err != nil || len(data) > maxInput {
			data = nil
		}
		input <- data
	}()
	select {
	case data := <-input:
		event := bytes.TrimSpace(data)
		if len(event) > 0 && event[0] == '{' && utf8.Valid(data) && json.Valid(data) {
			return data
		}
	case <-ctx.Done():
	}
	return nil
}

func publish(ctx context.Context, output []byte) bool {
	flushed := make(chan bool, 1)
	go func() {
		_, err := os.Stdout.Write(append(output, '\n'))
		flushed <- err == nil
	}()
	select {
	case ok := <-flushed:
		return ok
	case <-ctx.Done():
		return false
	}
}

func (opt options) unavailable() int {
	if opt.binding != "" || opt.mcpReply != nil {
		return 1
	}
	_, _ = os.Stdout.WriteString("{}\n")
	return 0
}

func (opt options) legacy(ctx context.Context, data []byte) int {
	if len(opt.fallback) == 0 || ctx.Err() != nil {
		return opt.unavailable()
	}
	// Only the installed argument vector can select local code. No shell.
	cmd := exec.CommandContext(ctx, opt.fallback[0], opt.fallback[1:]...)
	if opt.mcpReply != nil {
		cmd.Env = append(os.Environ(), "CONTEXTRAIL_MCP_HOOK=1")
		cmd.Stdin = bytes.NewReader(data)
		result, err := cmd.Output()
		result = bytes.TrimSpace(result)
		if err != nil || len(result) == 0 || len(result) > maxResponse || result[0] != '{' || !json.Valid(result) || !opt.mcpReply(result) {
			return 1
		}
		return 0
	}
	cmd.Stdin, cmd.Stdout = bytes.NewReader(data), os.Stdout
	if cmd.Run() != nil {
		return 1
	}
	return 0
}

func (opt options) owner() (endpoint, bool) {
	f, err := os.Open(filepath.Join(opt.home, "resource-endpoint.json"))
	if err != nil {
		return endpoint{}, false
	}
	defer f.Close()
	content, err := io.ReadAll(io.LimitReader(f, 16385))
	var ep endpoint
	if err != nil || len(content) > 16384 || json.Unmarshal(content, &ep) != nil ||
		ep.Port < 1 || ep.Port > 65535 || ep.Token == "" {
		return endpoint{}, false
	}
	return ep, true
}

func (opt options) connect(ctx context.Context, data []byte) (net.Conn, []byte) {
	if len(data) > maxRequest {
		return nil, nil
	}
	ep, ok := opt.owner()
	if !ok || ep.Version != 1 {
		return nil, nil
	}

	params := map[string]any{
		"client": opt.client, "binding": opt.binding, "rail_only": opt.railOnly,
		"payload": json.RawMessage(data),
	}
	var request bytes.Buffer
	if opt.mcpReply != nil {
		params["mcp"] = true
	}
	encoder := json.NewEncoder(&request)
	encoder.SetEscapeHTML(false)
	err := encoder.Encode(map[string]any{
		"token":   ep.Token,
		"message": map[string]any{"method": "engineering/native_hook", "params": params},
	})
	if err != nil || request.Len() > maxRequest {
		return nil, nil
	}
	dialer := net.Dialer{Timeout: 250 * time.Millisecond}
	conn, err := dialer.DialContext(ctx, "tcp4", "127.0.0.1:"+strconv.Itoa(ep.Port))
	if err != nil {
		return nil, nil
	}
	deadline, _ := ctx.Deadline()
	if conn.SetDeadline(deadline) != nil {
		conn.Close()
		return nil, nil
	}
	return conn, request.Bytes()
}

func send(conn net.Conn, message []byte) bool {
	if binary.Write(conn, binary.BigEndian, uint32(len(message))) != nil {
		return false
	}
	_, err := conn.Write(message)
	return err == nil
}

// A closed connection may be a listener restart. A malformed frame is
// always a protocol error, never an invitation to use offline discovery.
func readFrame(conn net.Conn, limit uint32) ([]byte, bool) {
	var size uint32
	if binary.Read(conn, binary.BigEndian, &size) != nil {
		return nil, false
	}
	if size == 0 || size > limit {
		return []byte{}, false
	}
	body := make([]byte, size)
	if _, err := io.ReadFull(conn, body); err != nil {
		return nil, false
	}
	return body, utf8.Valid(body) && json.Valid(body)
}

func receive(conn net.Conn, limit uint32, dst any) bool {
	body, ok := readFrame(conn, limit)
	if !ok {
		return false
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.DisallowUnknownFields()
	return decoder.Decode(dst) == nil
}

func (opt options) run(ctx context.Context) int {
	data := readEvent(ctx)
	if data == nil {
		return opt.unavailable()
	}
	return opt.forward(ctx, data)
}

func (opt options) forward(ctx context.Context, data []byte) int {
	conn, request := opt.connect(ctx, data)
	if conn == nil {
		return opt.legacy(ctx, data)
	}
	defer conn.Close()

	// After the first write an interrupted request has unknown outcome.
	// Only an explicit refusal before dispatch can authorize the fallback.
	var response reply
	if !send(conn, request) || !receive(conn, maxResponse, &response) || response.BrokerError != nil {
		return opt.unavailable()
	}
	if response.Fallback && response.Output == nil && response.Ack == nil {
		conn.Close()
		return opt.legacy(ctx, data)
	}
	if response.Fallback || response.Ack == nil || len(response.Output) == 0 || response.Output[0] != '{' {
		return opt.unavailable()
	}
	deliver := opt.mcpReply
	if deliver == nil {
		deliver = func(output []byte) bool { return publish(ctx, output) }
	}
	if !deliver(response.Output) {
		return 1
	}
	if *response.Ack && send(conn, []byte("{\"flushed\":true}")) {
		// The host already owns the output. A lost confirmation cannot be
		// repaired by publishing it again or invoking the old CLI.
		var ack struct{ Acknowledged bool }
		receive(conn, 4096, &ack)
	}
	return 0
}
