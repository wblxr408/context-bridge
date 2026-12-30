package main

// Shared Codex stdio, for hosts that start in a project directory. The
// existing owner handles authorization, discovery, retrieval and receipts.
// Neither the public namespace nor a tool argument can select a hook route.
import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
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

// Platform-specific launch options are optional for older source builders.
var prepareCompatibility = func(*exec.Cmd) {}

func (opt options) compatibility(bridge, python string, in io.Reader) int {
	args := []string{"-u", bridge, "--bind-project-cwd", "--codex-hook-binding", opt.binding, "--"}
	cmd := exec.Command(python, append(args, opt.fallback...)...)
	prepareCompatibility(cmd)
	cmd.Env = append(os.Environ(), "ENGINEERING_MEMORY_HOME="+opt.home)
	path, pin := "", ""
	if catalog := opt.loadCatalog(python); catalog != nil {
		path, pin = catalog.path, opt.catalogPin
	}
	cmd.Env = append(cmd.Env, "ENGINEERING_CODEX_CATALOG="+path, "ENGINEERING_CODEX_CATALOG_SHA256="+pin)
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

// A startup marker only changes how long to wait before connecting. It
// cannot select a listener, authorize a call or extend a connected RPC.
var startingPID = func(pid int) bool {
	process, err := os.FindProcess(pid)
	if err != nil {
		return false
	}
	defer process.Release()
	return process.Signal(syscall.Signal(0)) == nil
}

func (opt options) starting() bool {
	f, err := os.Open(filepath.Join(opt.home, "listener-starting.json"))
	if err != nil {
		return false
	}
	defer f.Close()
	raw, err := io.ReadAll(io.LimitReader(f, 1025))
	var mark object
	var pid int
	var started float64
	if err != nil || len(raw) > 1024 || json.Unmarshal(raw, &mark) != nil || len(mark) != 2 ||
		json.Unmarshal(mark["pid"], &pid) != nil || pid <= 0 || pid > 2147483647 ||
		json.Unmarshal(mark["started"], &started) != nil {
		return false
	}
	age := float64(time.Now().UnixNano())/1e9 - started
	return age >= 0 && age <= 25 && startingPID(pid)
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
	link                 lease          // exclusively held by the private lane
	catalog              *publicCatalog // only read or changed by the public lane
}

// The installer pins declarations from a real, complete discovery. This file
// contains no endpoint, grants, call results, request IDs or session data.
type publicCatalog struct {
	path        string
	results     map[string]json.RawMessage
	provisional bool
	pendingInit bool
	reload      bool // a different initialize result cannot be accepted mid-session
	liveList    bool
	disabled    bool
	stale       bool
	verified    endpoint
}

func (opt options) loadCatalog(python string) *publicCatalog {
	if len(opt.catalogPin) != sha256.Size*2 {
		return nil
	}
	exe, err := os.Executable()
	if err != nil {
		return nil
	}
	path := filepath.Join(filepath.Dir(exe), "codex-tools.json")
	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	const max = 256 << 10
	data, err := io.ReadAll(io.LimitReader(f, max+1))
	sum := sha256.Sum256(data)
	if err != nil || len(data) > max || hex.EncodeToString(sum[:]) != opt.catalogPin || !utf8.Valid(data) {
		return nil
	}
	var record, init, page, caps, server, capability object
	var tools []object
	if json.Unmarshal(data, &record) != nil || len(record) != 5 || string(record["format"]) != "1" ||
		field(record, "home") != filepath.ToSlash(filepath.Clean(opt.home)) ||
		field(record, "python") != filepath.ToSlash(filepath.Clean(python)) ||
		json.Unmarshal(record["initialize"], &init) != nil || field(init, "protocolVersion") != "2024-11-05" ||
		json.Unmarshal(init["capabilities"], &caps) != nil || json.Unmarshal(caps["tools"], &capability) != nil || capability == nil ||
		json.Unmarshal(init["serverInfo"], &server) != nil || field(server, "name") == "" || field(server, "version") == "" ||
		json.Unmarshal(record["list"], &page) != nil || len(page) != 1 || json.Unmarshal(page["tools"], &tools) != nil {
		return nil
	}
	allowed := map[string]bool{}
	for _, name := range strings.Fields("bm_context bm_delete bm_edit bm_find bm_list bm_man bm_move bm_project bm_read " +
		"bm_schema bm_search bm_write memory_governance memory_knowledge_page memory_recall memory_reflect memory_write_status") {
		allowed[name] = true
	}
	for _, tool := range tools {
		name := field(tool, "name")
		var schema object
		if !allowed[name] || json.Unmarshal(tool["inputSchema"], &schema) != nil || field(schema, "type") != "object" {
			return nil
		}
		delete(allowed, name)
	}
	if len(allowed) != 0 {
		return nil
	}
	return &publicCatalog{path: path, results: map[string]json.RawMessage{
		"initialize": record["initialize"], "tools/list": record["list"]}}
}

func sameDeclaration(a, b json.RawMessage) bool {
	var x, y any
	return json.Unmarshal(a, &x) == nil && json.Unmarshal(b, &y) == nil && reflect.DeepEqual(x, y)
}

func (s *host) declare(p *packet) {
	s.catalog.provisional = true
	s.catalog.verified = endpoint{}
	if p.method == "initialize" {
		s.catalog.pendingInit = true
		s.ready.Store(true)
	} else {
		s.catalog.liveList = false
	}
	s.reply(p, s.catalog.results[p.method], 0)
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
	} else {
		s.unsent(p, "Local memory listener unavailable")
	}
}

func (s *host) unsent(p *packet, reason string) {
	msg := map[string]any{"jsonrpc": "2.0", "id": p.id, "error": map[string]any{
		"code": -32000, "message": reason + "; request not sent"}}
	if data, err := json.Marshal(msg); err == nil {
		s.write(p, data)
	}
}

// Routing, authentication and the actual business request always stay live.
// A probe can expire early, but only a complete response can authorize use.
func (s *host) exchange(p *packet, ep endpoint, conn net.Conn, deadline time.Time) (json.RawMessage, object) {
	defer conn.Close()
	stop := context.AfterFunc(p.ctx, func() { conn.Close() })
	defer stop()
	if conn.SetDeadline(deadline) != nil {
		return nil, nil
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
	if enc.Encode(map[string]any{"token": ep.Token, "message": p.msg, "session": session}) != nil || data.Len() > maxRequest {
		return json.RawMessage{}, nil
	}
	if p.ctx.Err() != nil || !send(conn, data.Bytes()) {
		return nil, nil
	}
	raw, ok := readFrame(conn, maxResponse)
	if !ok {
		return raw, nil
	}
	var response object
	if json.Unmarshal(raw, &response) != nil || response["broker_error"] != nil || response["id"] == nil || idKey(response["id"]) != idKey(p.id) ||
		field(response, "jsonrpc") != "2.0" || (response["error"] == nil) == (response["result"] == nil) {
		return raw, nil
	}
	return raw, response
}

// Never hold an idle business socket while waiting for discovery. The
// listener may take several seconds to start, longer than its frame timeout.
func (s *host) verify(ctx context.Context, ep endpoint, conn net.Conn) net.Conn {
	c := s.catalog
	if c == nil {
		return conn
	}
	if !c.provisional || c.verified == ep {
		return conn
	}
	deadline, _ := ctx.Deadline()
	for _, method := range []string{"initialize", "tools/list"} {
		if method == "tools/list" && c.liveList {
			continue
		}
		id, _ := json.Marshal(uniqueID())
		msg := object{"jsonrpc": json.RawMessage("\"2.0\""), "id": id}
		msg["method"], _ = json.Marshal(method)
		if method == "initialize" {
			msg["params"] = json.RawMessage("{\"protocolVersion\":\"2024-11-05\",\"capabilities\":{},\"clientInfo\":{\"name\":\"Codex local bridge\",\"version\":\"1\"}}")
		}
		_, response := s.exchange(&packet{ctx: ctx, id: id, msg: msg}, ep, conn, deadline)
		if response["result"] == nil || response["error"] != nil {
			return nil
		}
		if !sameDeclaration(response["result"], c.results[method]) {
			c.stale = true
			c.reload = method == "initialize"
			return nil
		}
		// exchange closed the socket. The next checked operation gets a
		// fresh connection to this generation, never a new business retry.
		conn, _ = dialOwner(ctx, ep)
		if conn == nil {
			return nil
		}
	}
	if current, ok := s.opt.owner(); !ok || current != ep {
		conn.Close()
		return nil
	}
	c.pendingInit = false
	c.verified = ep
	return conn
}

func (s *host) public(p *packet) {
	delete(p.msg, "_engineering_session")
	delete(p.msg, "_engineering_write_probe")
	delete(p.msg, "_engineering_discovery_if_ready")
	key, _ := json.Marshal(s.session + ":" + uniqueID())
	p.msg["_engineering_request_key"] = key
	discovery := p.method == "initialize" || p.method == "tools/list"
	firstPage := p.method == "initialize" || p.params["cursor"] == nil || string(p.params["cursor"]) == "null"
	c := s.catalog
	if p.method == "tools/call" && c != nil && (c.stale || c.reload) {
		s.unsent(p, "Local discovery changed")
		return
	}
	probe := discovery && firstPage && c != nil && !c.stale && !c.disabled && !c.reload
	wait := 200 * time.Millisecond
	deadline, _ := p.ctx.Deadline()
	if probe {
		p.msg["_engineering_discovery_if_ready"] = json.RawMessage("true")
		deadline = time.Now().Add(120 * time.Millisecond)
	} else if discovery {
		wait = 350 * time.Millisecond
	}
	start := time.Now()
	var conn net.Conn
	var ep endpoint
	for {
		if p.ctx.Err() != nil {
			return
		}
		var ok bool
		if ep, ok = s.opt.owner(); ok {
			connectDeadline := deadline
			if !discovery {
				connectDeadline = time.Now().Add(80 * time.Millisecond)
			}
			ctx, cancel := context.WithDeadline(p.ctx, connectDeadline)
			conn, _ = dialOwner(ctx, ep)
			cancel()
			if conn != nil {
				break
			}
		}
		if probe {
			s.declare(p)
			return
		}
		if elapsed := time.Since(start); elapsed >= wait &&
			(discovery || elapsed >= 25*time.Second || !s.opt.starting()) {
			s.offline(p)
			return
		}
		select {
		case <-p.ctx.Done():
			return
		case <-time.After(40 * time.Millisecond):
		}
	}
	if p.method == "tools/call" {
		conn = s.verify(p.ctx, ep, conn)
		if conn == nil {
			s.unsent(p, "Local discovery verification failed")
			return
		}
	}
	raw, response := s.exchange(p, ep, conn, deadline)
	if response == nil {
		if probe && raw == nil && p.ctx.Err() == nil {
			s.declare(p)
		} else if probe && raw != nil {
			c.stale = true
		}
		return
	}
	if probe && response["result"] == nil {
		var reason object
		if json.Unmarshal(response["error"], &reason) == nil && len(reason) == 2 &&
			string(reason["code"]) == "-32049" && field(reason, "message") == "Native discovery pending" {
			s.declare(p)
			return
		}
	}
	if discovery && firstPage && c != nil && response["error"] != nil {
		c.stale = true
	}
	if p.method == "initialize" && response["result"] != nil {
		if c != nil && !sameDeclaration(response["result"], c.results[p.method]) {
			s.catalog = nil // negotiated a different live contract
		}
		s.ready.Store(true)
	}
	if p.method == "tools/list" && response["result"] != nil {
		var catalog struct{ Tools []struct{ Name string } }
		if json.Unmarshal(response["result"], &catalog) != nil || catalog.Tools == nil {
			return
		}
		for _, tool := range catalog.Tools {
			if tool.Name == "memory_event" || tool.Name == "rail_event" {
				return
			}
		}
		if firstPage && c != nil {
			// A live page supersedes provisional tools, but cannot confirm
			// server identity for an initialize received during a restart.
			c.disabled = c.disabled || c.stale || !sameDeclaration(response["result"], c.results[p.method])
			c.stale = false
			c.provisional = c.pendingInit
			c.liveList = true
			c.verified = endpoint{}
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
	s := &host{opt: opt, root: root, stop: stop, cwd: cwd, python: python, session: uniqueID(), catalog: opt.loadCatalog(python)}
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
