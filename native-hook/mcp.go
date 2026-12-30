package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"time"
	"unicode/utf8"
)

// A host owns these pipes. No network listener, subprocess per request, public
// model tools, dynamic registry, or tool that can acknowledge arbitrary receipts.
type hostCall struct {
	ID      json.RawMessage
	JSONRPC string
	Method  string
	Params  struct {
		Name            string
		Arguments       map[string]json.RawMessage
		ProtocolVersion string
		Meta            struct{ ThreadID string } `json:"_meta"`
	}
}

func (h hostCall) reply(ctx context.Context, result any, code int) bool {
	msg := map[string]any{"jsonrpc": "2.0", "id": h.ID}
	if code != 0 {
		msg["error"] = map[string]any{"code": code, "message": "Local hook unavailable"}
	} else {
		msg["result"] = result
	}
	data, err := json.Marshal(msg)
	return err == nil && publish(ctx, data)
}

func field(args map[string]json.RawMessage, name string) string {
	var s string
	json.Unmarshal(args[name], &s)
	return s
}

func (opt options) event(h hostCall, memoryPython string) (options, []byte, bool) {
	a := h.Params.Arguments
	event := field(a, "hook_event_name")
	session := field(a, "session_id")
	if session == "" || !filepath.IsAbs(field(a, "cwd")) {
		return opt, nil, false
	}
	switch h.Params.Name {
	case "memory_event":
		if event != "PreToolUse" && !(opt.client == "codex" && event == "PostToolUse") && !(opt.client == "claude" && event == "PostToolUseFailure") {
			return opt, nil, false
		}
		opt.binding = ""
		opt.fallback = nil
		if memoryPython != "" {
			opt.fallback = []string{memoryPython, filepath.Join(opt.home, "app", "memory_cli.py"), "hook", "--home", opt.home, "--kind", opt.client}
		}
	case "rail_event":
		switch event {
		case "UserPromptSubmit", "SessionStart", "PreToolUse", "PostToolUse", "PostCompact":
		default:
			return opt, nil, false
		}
	default:
		return opt, nil, false
	}
	// Host templates only carry event data. Transport secrets, authorization,
	// command lines, and the binding never come from a tool argument.
	for k := range a {
		switch k {
		case "hook_event_name", "cwd", "session_id", "turn_id", "prompt", "tool_input", "tool_response", "tool_name", "transcript_path", "source", "trigger", "error":
		case "agent_id":
			if opt.client != "claude" {
				return opt, nil, false
			}
		default:
			return opt, nil, false
		}
	}
	if opt.client == "codex" {
		// Codex omits agent_id on the main thread; the host populates
		// _meta.threadId from the owning thread on *both* paths.
		thread := h.Params.Meta.ThreadID
		if thread == "" {
			return opt, nil, false
		}
		if thread != session {
			return opt, nil, true
		}
		a["agent_id"], _ = json.Marshal(thread)
	} else {
		// Claude interpolates absent fields as empty strings, and interpolates
		// structured tool arguments as serialized JSON.
		if agent := field(a, "agent_id"); agent != "" && agent != session {
			return opt, nil, true
		}
		if raw, ok := a["agent_id"]; ok && !bytes.Equal(raw, []byte("null")) && (len(raw) == 0 || raw[0] != '"') {
			return opt, nil, false
		}
		if field(a, "agent_id") == "" {
			delete(a, "agent_id")
		}
		if field(a, "transcript_path") == "" {
			delete(a, "transcript_path")
		}
		for _, key := range []string{"tool_input", "tool_response"} {
			if s := field(a, key); len(s) > 0 && (s[0] == '{' || s[0] == '[') && json.Valid([]byte(s)) {
				a[key] = json.RawMessage(s)
			}
		}
	}
	data, err := json.Marshal(a)
	return opt, data, err == nil && len(data) <= maxInput
}

func (opt options) serveMCP(memoryPython string) int {
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 65536), maxInput*2)
	ready := false
	for scanner.Scan() {
		var h hostCall
		raw := scanner.Bytes()
		if !utf8.Valid(raw) || json.Unmarshal(raw, &h) != nil || h.JSONRPC != "2.0" {
			return 1
		}
		if len(h.ID) == 0 {
			continue
		}
		// Preserve wire order through the broker's flush confirmation. A lost
		// ACK after stdout has been written must never produce a second answer.
		ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
		sent := false
		switch {
		case h.Method == "initialize" && !ready && h.Params.ProtocolVersion != "":
			ready = true
			sent = h.reply(ctx, map[string]any{"protocolVersion": h.Params.ProtocolVersion,
				"capabilities": map[string]any{"tools": struct{}{}},
				"serverInfo":   map[string]string{"name": "engineering_hook_local", "version": "1.0.0"}}, 0)
		case ready && h.Method == "tools/list":
			sent = h.reply(ctx, map[string]any{"tools": []any{}}, 0)
		case ready && h.Method == "ping":
			sent = h.reply(ctx, struct{}{}, 0)
		case ready && h.Method == "tools/call":
			route, payload, valid := opt.event(h, memoryPython)
			if !valid {
				sent = h.reply(ctx, nil, -32602)
				break
			}
			if route.binding == "" {
				cancel()
				ctx, cancel = context.WithTimeout(context.Background(), 1750*time.Millisecond)
			}
			attempted := false
			route.mcpReply = func(output []byte) bool {
				attempted = true
				sent = h.reply(ctx, map[string]any{"content": []any{map[string]string{"type": "text", "text": string(output)}}}, 0)
				return sent
			}
			if payload == nil {
				route.mcpReply([]byte("{}"))
			} else {
				route.forward(ctx, payload)
			}
			if !attempted {
				// Only report the failure. No second attempt after a send.
				failure, done := context.WithTimeout(context.Background(), time.Second)
				sent = h.reply(failure, nil, -32000)
				done()
			}
		default:
			sent = h.reply(ctx, nil, -32601)
		}
		cancel()
		if !sent {
			return 1
		}
	}
	if scanner.Err() != nil {
		return 1
	}
	return 0
}
