package main

// Shared Codex stdio, for hosts that start in a project directory. The
// existing owner handles authorization, discovery, retrieval and receipts.
// Neither the public namespace nor a tool argument can select a hook route.
import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"
)

type object = map[string]json.RawMessage

// IDs are compared as values. A client may cancel the same string with
// different JSON escaping, and the owner encodes non-ASCII as UTF-8.
func idKey(raw json.RawMessage) string {
	if len(raw) > 0 && raw[0] == '"' {
		var value string
		if json.Unmarshal(raw, &value) == nil {
			return "s:" + value
		}
	}
	return string(raw)
}

func validBinding(value string) bool {
	if len(value) != 37 || !strings.HasPrefix(value, "rail-") || strings.ToLower(value) != value {
		return false
	}
	_, err := hex.DecodeString(value[5:])
	return err == nil
}

func uniqueID() string {
	var data [16]byte
	rand.Read(data[:])
	return hex.EncodeToString(data[:])
}

func inside(dir, root string) bool {
	rel, err := filepath.Rel(root, dir)
	return err == nil && filepath.IsLocal(rel)
}

// Stdio is initially unbound to any request. Only the actual launch directory
// can bind the fast path. Hand special scopes and roots negotiation to the
// existing Python bridge *before* sending initialize or any business request.
func projectDir() string {
	cwd, e := os.Getwd()
	user, f := os.UserHomeDir()
	if e != nil || f != nil || os.Getenv("BRIDGE_SESSION_SCOPE") != "" {
		return ""
	}
	cwd, e = filepath.EvalSymlinks(cwd)
	user, f = filepath.EvalSymlinks(user)
	if e != nil || f != nil || !filepath.IsAbs(cwd) || filepath.Dir(cwd) == cwd ||
		strings.HasPrefix(filepath.ToSlash(cwd), "//") || inside(cwd, user) && inside(user, cwd) ||
		inside(cwd, filepath.Dir(user)) && inside(filepath.Dir(user), cwd) ||
		inside(cwd, filepath.Join(user, "basic-memory")) {
		return ""
	}
	if vault, err := filepath.EvalSymlinks(filepath.Join(user, "basic-memory")); err == nil && inside(cwd, vault) {
		return ""
	}
	return cwd
}

func (opt options) compatibility(bridge, python string, in io.Reader) int {
	args := []string{"-u", bridge, "--bind-project-cwd", "--codex-hook-binding", opt.binding, "--"}
	cmd := exec.Command(python, append(args, opt.fallback...)...)
	cmd.Env = append(os.Environ(), "ENGINEERING_MEMORY_HOME="+opt.home)
	cmd.Stdout = os.Stdout
	pipe, err := cmd.StdinPipe()
	if err != nil || cmd.Start() != nil {
		return 1
	}
	go func() { defer pipe.Close(); io.Copy(pipe, in) }()
	if cmd.Wait() != nil {
		return 1
	}
	return 0
}

type lease struct {
	net.Conn
	owner endpoint
	until time.Time
}

func (l *lease) close() {
	if l.Conn != nil {
		l.Conn.Close()
		l.Conn = nil
	}
}

func dialOwner(ctx context.Context, ep endpoint) (net.Conn, error) {
	d := net.Dialer{Timeout: 250 * time.Millisecond}
	return d.DialContext(ctx, "tcp4", "127.0.0.1:"+strconv.Itoa(ep.Port))
}

func (l *lease) connect(ctx context.Context, ep endpoint) net.Conn {
	if l.Conn != nil {
		conn := l.Conn
		l.Conn = nil
		if ep == l.owner && ep.Channel == 1 && time.Now().Before(l.until) {
			probe, _ := json.Marshal(map[string]any{"token": ep.Token, "probe": 1})
			var ready struct{ Ready bool }
			if conn.SetDeadline(time.Now().Add(100*time.Millisecond)) == nil && send(conn, probe) && receive(conn, 128, &ready) && ready.Ready {
				return conn
			}
		}
		conn.Close()
	}
	// The probe was side effect free. No reconnection after event send.
	conn, _ := dialOwner(ctx, ep)
	return conn
}

type packet struct {
	ctx          context.Context
	cancel       context.CancelFunc
	msg          object
	id           json.RawMessage
	method, name string
	params       object
	replied      bool
}

type host struct {
	opt                  options
	cwd, python, session string
	root                 context.Context
	stop                 context.CancelFunc
	ready                atomic.Bool
	active               sync.Map
	output               sync.Mutex
	link                 lease // exclusively held by the private lane
}

func (s *host) write(p *packet, data []byte) bool {
	s.output.Lock()
	defer s.output.Unlock()
	if p.replied || p.ctx.Err() != nil {
		return false
	}
	p.replied = true
	s.active.CompareAndDelete(idKey(p.id), p)
	if !publish(p.ctx, data) {
		// An interrupted write may have partially reached the host. Never append a
		// second answer or acknowledge the failed response.
		s.stop()
		return false
	}
	return true
}

func (s *host) reply(p *packet, result any, code int) bool {
	msg := map[string]any{"jsonrpc": "2.0", "id": p.id}
	if code != 0 {
		msg["error"] = map[string]any{"code": code, "message": "Local transport unavailable"}
	} else {
		msg["result"] = result
	}
	data, err := json.Marshal(msg)
	return err == nil && s.write(p, data)
}

func (s *host) offline(p *packet) {
	if p.method == "initialize" {
		s.ready.Store(true)
		s.reply(p, map[string]any{"protocolVersion": field(p.params, "protocolVersion"),
			"serverInfo":   map[string]string{"name": "Codex offline hooks", "version": "1"},
			"capabilities": map[string]any{"tools": struct{}{}}}, 0)
	} else if p.method == "tools/list" {
		s.reply(p, map[string]any{"tools": []any{}}, 0)
	}
}

func (s *host) public(p *packet) {
	delete(p.msg, "_engineering_session")
	delete(p.msg, "_engineering_write_probe")
	key, _ := json.Marshal(s.session + ":" + uniqueID())
	p.msg["_engineering_request_key"] = key
	discovery := p.method == "initialize" || p.method == "tools/list"
	wait := 25 * time.Second
	if discovery {
		wait = 350 * time.Millisecond
	}
	until := time.Now().Add(wait)
	var conn net.Conn
	var ep endpoint
	for {
		if p.ctx.Err() != nil {
			return
		}
		var ok bool
		if ep, ok = s.opt.owner(); ok {
			conn, _ = dialOwner(p.ctx, ep)
			if conn != nil {
				break
			}
		}
		if !time.Now().Before(until) {
			s.offline(p)
			return
		}
		select {
		case <-p.ctx.Done():
			return
		case <-time.After(50 * time.Millisecond):
		}
	}
	defer conn.Close()
	deadline, _ := p.ctx.Deadline()
	if conn.SetDeadline(deadline) != nil {
		return
	}
	scope := filepath.ToSlash(s.cwd)
	// Let the owner perform the canonical Unicode case folding itself.
	if len(scope) == utf8.RuneCountInString(scope) {
		scope = strings.ToLower(scope)
	}
	session := map[string]string{"session_id": s.session, "scope": scope}
	var data bytes.Buffer
	enc := json.NewEncoder(&data)
	enc.SetEscapeHTML(false)
	if enc.Encode(map[string]any{"token": ep.Token, "message": p.msg, "session": session}) != nil ||
		data.Len() > maxRequest || p.ctx.Err() != nil || !send(conn, data.Bytes()) {
		return
	}
	var raw json.RawMessage
	if !receive(conn, maxResponse, &raw) {
		return
	}
	var response object
	if json.Unmarshal(raw, &response) != nil || response["broker_error"] != nil || idKey(response["id"]) != idKey(p.id) {
		return
	}
	if p.method == "initialize" && response["result"] != nil {
		s.ready.Store(true)
	}
	if p.method == "tools/list" && response["result"] != nil {
		var catalog struct{ Tools []struct{ Name string } }
		if json.Unmarshal(response["result"], &catalog) != nil {
			return
		}
		for _, tool := range catalog.Tools {
			if tool.Name == "memory_event" || tool.Name == "rail_event" {
				return
			}
		}
	}
	// Forward real response fields, pagination, receipts and errors unchanged.
	var line bytes.Buffer
	if json.Compact(&line, raw) == nil {
		s.write(p, line.Bytes())
	}
}

func validArgs(a object) bool {
	event := field(a, "hook_event_name")
	for k := range a {
		switch k {
		case "cwd", "session_id", "hook_event_name", "transcript_path":
		case "turn_id":
			if event == "SessionStart" {
				return false
			}
		case "prompt":
			if event != "UserPromptSubmit" {
				return false
			}
		case "tool_name", "tool_input":
			if event != "PreToolUse" && event != "PostToolUse" {
				return false
			}
		case "tool_response":
			if event != "PostToolUse" {
				return false
			}
		case "trigger":
			if event != "PostCompact" {
				return false
			}
		case "source":
			if event != "SessionStart" {
				return false
			}
		default:
			return false
		}
	}
	return true
}

func (s *host) hook(p *packet) {
	if !s.ready.Load() || len(p.params) != 3 {
		return
	}
	var meta, a object
	if json.Unmarshal(p.params["_meta"], &meta) != nil || meta["callId"] != nil ||
		json.Unmarshal(p.params["arguments"], &a) != nil || !validArgs(a) {
		return
	}
	var h hostCall
	h.Params.Name = p.name
	h.Params.Arguments = a
	h.Params.Meta.ThreadID = field(meta, "threadId")
	route, payload, ok := s.opt.event(h, s.python)
	if !ok {
		return
	}
	route.mcpReply = func(output []byte) bool {
		return s.reply(p, map[string]any{"content": []any{map[string]string{"type": "text", "text": string(output)}}}, 0)
	}
	if payload == nil {
		route.mcpReply([]byte("{}"))
		return
	}
	cwd, err := filepath.EvalSymlinks(field(a, "cwd"))
	if err != nil || !inside(cwd, s.cwd) {
		return
	}
	ep, ok := s.opt.owner()
	fallback := func() {
		s.link.close()
		route.legacy(p.ctx, payload)
	}
	if !ok || ep.Version != 1 {
		fallback()
		return
	}
	params := map[string]any{"client": "codex", "binding": route.binding, "mcp": true, "rail_only": false, "payload": json.RawMessage(payload)}
	envelope := map[string]any{"token": ep.Token, "message": map[string]any{"method": "engineering/native_hook", "params": params}}
	if ep.Channel == 1 {
		envelope["native_channel"] = 1
	}
	var wire bytes.Buffer
	encoder := json.NewEncoder(&wire)
	encoder.SetEscapeHTML(false)
	if encoder.Encode(envelope) != nil {
		return
	}
	if wire.Len() > maxRequest {
		fallback()
		return
	}
	conn := s.link.connect(p.ctx, ep)
	if conn == nil {
		fallback()
		return
	}
	defer func() {
		if conn != nil {
			conn.Close()
		}
	}()
	deadline, _ := p.ctx.Deadline()
	var r reply
	if conn.SetDeadline(deadline) != nil || p.ctx.Err() != nil || !send(conn, wire.Bytes()) || !receive(conn, maxResponse, &r) || r.BrokerError != nil {
		return
	}
	if r.Fallback && r.Output == nil && r.Ack == nil {
		conn.Close()
		fallback()
		return
	}
	if r.Fallback || r.Ack == nil || len(r.Output) == 0 || r.Output[0] != '{' || !route.mcpReply(r.Output) {
		return
	}
	if *r.Ack {
		var ack struct{ Acknowledged bool }
		if conn.SetDeadline(time.Now().Add(450*time.Millisecond)) != nil ||
			!send(conn, []byte("{\"flushed\":true}")) || !receive(conn, 4096, &ack) {
			return
		}
	}
	if ep.Channel == 1 {
		var next struct{ Reusable bool }
		if conn.SetDeadline(time.Now().Add(100*time.Millisecond)) == nil && receive(conn, 128, &next) && next.Reusable {
			s.link = lease{conn, ep, time.Now().Add(450 * time.Millisecond)}
			conn = nil
		}
	}
}

func (s *host) consume(q <-chan *packet, private bool) {
	if private {
		defer s.link.close()
	}
	for p := range q {
		if s.root.Err() != nil {
			return
		}
		if p.ctx.Err() == nil {
			if private {
				s.hook(p)
			} else {
				s.public(p)
			}
		}
		if !p.replied {
			if p.ctx.Err() == context.DeadlineExceeded && s.root.Err() == nil {
				errPacket := &packet{ctx: s.root, id: p.id}
				s.reply(errPacket, nil, -32000)
			} else if p.ctx.Err() == nil {
				s.reply(p, nil, -32000)
			}
		}
		s.active.CompareAndDelete(idKey(p.id), p)
		p.cancel()
	}
}

func (s *host) enqueue(p *packet, q chan *packet, timeout time.Duration) {
	p.ctx, p.cancel = context.WithTimeout(s.root, timeout)
	if _, exists := s.active.LoadOrStore(idKey(p.id), p); exists {
		s.reply(p, nil, -32600)
		p.cancel()
		return
	}
	select {
	case q <- p:
	default:
		s.reply(p, nil, -32000)
		p.cancel()
	}
}

func (opt options) shared(bridge, python string) int {
	cwd := projectDir()
	if cwd == "" {
		return opt.compatibility(bridge, python, os.Stdin)
	}
	root, stop := context.WithCancel(context.Background())
	defer stop()
	s := &host{opt: opt, root: root, stop: stop, cwd: cwd, python: python, session: uniqueID()}
	commands := make(chan *packet, 8)
	hooks := make(chan *packet, 8)
	done := make(chan struct{})
	go s.consume(commands, false)
	go func() { s.consume(hooks, true); close(done) }()
	// Always use canonical JSON keys. Do not decode untrusted control fields
	// through case-insensitive struct tags. Never expose the internal methods.
	input := bufio.NewReaderSize(os.Stdin, 65536)
	initialized := false
	for {
		line, err := input.ReadSlice('\n')
		if err == bufio.ErrBufferFull {
			// Drain oversized lines without holding an unbounded buffer.
			var full []byte
			for {
				if len(full) <= 2*maxResponse {
					full = append(full, line...)
				}
				if err != bufio.ErrBufferFull {
					break
				}
				line, err = input.ReadSlice('\n')
			}
			line = full
		}
		if err != nil || root.Err() != nil {
			break
		}
		p := &packet{ctx: root, id: json.RawMessage("null")}
		if len(line) > 2*maxResponse || !utf8.Valid(line) || json.Unmarshal(line, &p.msg) != nil || field(p.msg, "jsonrpc") != "2.0" {
			s.reply(p, nil, -32600)
			continue
		}
		p.method = field(p.msg, "method")
		if raw := p.msg["params"]; raw != nil {
			json.Unmarshal(raw, &p.params)
		}
		if p.method == "notifications/cancelled" {
			if active, ok := s.active.Load(idKey(p.params["requestId"])); ok {
				active.(*packet).cancel()
			}
			continue
		}
		id := p.msg["id"]
		if id == nil || p.method == "" {
			continue
		}
		if id[0] != '"' {
			if _, err := strconv.ParseInt(string(id), 10, 64); err != nil {
				s.reply(p, nil, -32600)
				continue
			}
		}
		p.id = id
		p.name = field(p.params, "name")
		private := p.method == "tools/call" && (p.name == "rail_event" || p.name == "memory_event")
		if !private && len(line) > maxRequest {
			s.reply(p, nil, -32600)
			continue
		}
		if p.method == "server/discover" || strings.HasPrefix(p.method, "engineering/") {
			s.reply(p, nil, -32601)
			continue
		}
		if p.method == "initialize" {
			if initialized || field(p.params, "protocolVersion") == "" {
				s.reply(p, nil, -32600)
				continue
			}
			for _, k := range []string{"roots", "rootUri", "rootPath", "workspaceFolders"} {
				if p.params[k] != nil {
					return opt.compatibility(bridge, python, io.MultiReader(bytes.NewReader(line), input))
				}
			}
			initialized = true
		}
		if !initialized {
			s.reply(p, nil, -32600)
			continue
		}
		if private {
			budget := 8 * time.Second
			if p.name == "memory_event" {
				budget = 1750 * time.Millisecond
			}
			s.enqueue(p, hooks, budget)
		} else {
			s.enqueue(p, commands, 145*time.Second)
		}
	}
	stop()
	close(commands)
	close(hooks)
	// A flushed answer may still owe its bounded acknowledgement. Queued
	// messages cannot run after EOF, and slow public reads cannot hold exit.
	select {
	case <-done:
	case <-time.After(600 * time.Millisecond):
	}
	return 0
}
