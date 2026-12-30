"""Native client templates for the local, session-bound Hook server."""

SERVER = 'engineering_hook_local'
TOOLS = {'rail': 'rail_event', 'memory': 'memory_event'}
_FIELDS = {
    'SessionStart': ('source',),
    'UserPromptSubmit': ('prompt',),
    'PreToolUse': ('tool_name', 'tool_input'),
    'PostToolUse': ('tool_name', 'tool_input', 'tool_response'),
    'PostToolUseFailure': ('tool_name', 'tool_input', 'error'),
    'PostCompact': (),
}


def handler(client, event, role, timeout, limit=None):
    """Forward only fields the host supplies for this event, never dispatch paths."""
    if client not in ('codex', 'claude') or event not in _FIELDS or role not in TOOLS:
        raise ValueError('Unknown native MCP Hook')
    post = 'PostToolUseFailure' if client == 'claude' else 'PostToolUse'
    if ((role == 'memory' and event not in ('PreToolUse', post)) or
            (role == 'rail' and event == 'PostToolUseFailure')):
        raise ValueError('Unsupported native MCP event')
    if type(timeout) is not int or timeout <= 0:
        raise ValueError('Invalid native MCP timeout')
    fields = ('hook_event_name', 'session_id', 'cwd', 'transcript_path') + _FIELDS[event]
    if client == 'claude':
        fields += ('agent_id',)
    elif event != 'SessionStart':
        # Codex rejects a template when an optional field is absent. The server
        # validates the transport thread identity instead of trusting agent_id.
        fields += ('turn_id',)
        if event == 'PostCompact':
            fields += ('trigger',)
    spec = {'type': 'mcp_tool', 'server': SERVER, 'tool': TOOLS[role],
            'input': {key: '${' + key + '}' for key in fields}, 'timeout': timeout}
    if client == 'codex' and limit is not None:
        if type(limit) is not int or limit <= 0:
            raise ValueError('Invalid native MCP context limit')
        spec['additionalContextLimit'] = min(limit, 10000)
    return spec


def owns_event(client, event, entries, matcher):
    """Recognize an existing user-level handler only at its reviewed scope."""
    servers = (SERVER, 'basic-memory') if client == 'codex' else (SERVER,)
    candidates = [(group, hook) for group in entries for hook in group.get('hooks', [])
                  if hook.get('server') in servers and hook.get('tool') in TOOLS.values()]
    if not candidates:
        return False
    joint = event in ('SessionStart', 'UserPromptSubmit')
    expected = handler(client, event, 'rail' if joint else 'memory', 30 if joint else 3,
                       10000 if joint and client == 'codex' else None)
    group, hook = candidates[0]
    expected['server'] = hook['server']
    if (len(candidates) != 1 or hook != expected or
            {k: v for k, v in group.items() if k != 'hooks'} != matcher or
            (client == 'claude' and event == 'SessionStart')):
        raise ValueError('Conflicting native MCP Hook in ' + event)
    return True
