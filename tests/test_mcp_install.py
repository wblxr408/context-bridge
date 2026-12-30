"""Upgrading the Bridge must never re-enable a second delivery route."""
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import deployment
from hook_mcp import handler


class McpUpgrade(unittest.TestCase):
    def setUp(self):
        self.service = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.python = Path(sys.executable)

    def upgrade(self, profile, client='codex'):
        return deployment.native_hooks(profile, self.python, self.service, client)

    def submit(self):
        return {'type': 'mcp_tool', 'server': 'engineering_hook_local', 'tool': 'rail_event',
                'input': {'hook_event_name': '${hook_event_name}', 'session_id': '${session_id}',
                          'cwd': '${cwd}', 'transcript_path': '${transcript_path}',
                          'prompt': '${prompt}', 'turn_id': '${turn_id}'},
                'timeout': 30, 'additionalContextLimit': 10000}

    def test_update_keeps_exactly_one_submit_handler(self):
        profile = {'hooks': {'UserPromptSubmit': [{'hooks': [self.submit()]}]}}
        before = deepcopy(profile)
        result = self.upgrade(profile)
        self.assertEqual(result['hooks']['UserPromptSubmit'], before['hooks']['UserPromptSubmit'])
        self.assertEqual(profile, before)
        self.assertEqual(self.upgrade(result), result)

    def test_only_emit_routes_the_local_relay_can_dispatch(self):
        for client, event, role in [('claude', 'PostToolUseFailure', 'rail'),
                                    ('claude', 'PostToolUse', 'memory'),
                                    ('codex', 'PostToolUseFailure', 'memory')]:
            with self.subTest(client=client, event=event, role=role), self.assertRaises(ValueError):
                handler(client, event, role, 3)

    def test_capped_template_preserves_the_codex_upgrade(self):
        submit = handler('codex', 'UserPromptSubmit', 'rail', 30, 12000)
        profile = {'hooks': {'UserPromptSubmit': [{'hooks': [submit]}]}}
        actual = self.upgrade(profile)['hooks']['UserPromptSubmit']
        self.assertEqual(actual, [{'hooks': [self.submit()]}])

    def test_reject_changed_or_double_owners(self):
        legacy = self.upgrade({})['hooks']['UserPromptSubmit'][0]['hooks'][0]
        for hooks in ([self.submit(), legacy], [self.submit(), self.submit()],
                      [{**self.submit(), 'input': {}}], [{**self.submit(), 'timeout': 1}]):
            with self.subTest(hooks=hooks), self.assertRaises(ValueError):
                self.upgrade({'hooks': {'UserPromptSubmit': [{'hooks': hooks}]}})

    def test_preserve_foreign_handlers(self):
        others = [{**self.submit(), 'server': 'foreign'}, {**self.submit(), 'tool': 'other'}]
        result = self.upgrade({'hooks': {'UserPromptSubmit': [{'hooks': others}]}})
        groups = result['hooks']['UserPromptSubmit']
        self.assertEqual(groups[0]['hooks'], others)
        self.assertEqual(groups[1]['hooks'][0]['type'], 'command')

    def test_only_correct_owners_with_the_installed_matcher_are_reused(self):
        for client in ('codex', 'claude'):
            profile = self.upgrade({}, client)
            for event, groups in profile['hooks'].items():
                joint = event in ('SessionStart', 'UserPromptSubmit')
                if client == 'claude' and event == 'SessionStart':
                    continue  # Launch occurs before MCP connection on Claude.
                fields = ['hook_event_name', 'session_id', 'cwd', 'transcript_path']
                if client == 'claude':
                    fields += ['agent_id']
                elif event != 'SessionStart':
                    fields += ['turn_id']
                fields += {'SessionStart': ['source'], 'UserPromptSubmit': ['prompt'],
                           'PreToolUse': ['tool_input', 'tool_name'],
                           'PostToolUse': ['tool_input', 'tool_name', 'tool_response'],
                           'PostToolUseFailure': ['tool_input', 'tool_name', 'error']}[event]
                spec = {'type': 'mcp_tool', 'server': 'engineering_hook_local',
                        'tool': 'rail_event' if joint else 'memory_event',
                        'input': {k: '${' + k + '}' for k in fields}, 'timeout': 30 if joint else 3}
                if joint and client == 'codex':
                    spec['additionalContextLimit'] = 10000
                groups[0]['hooks'] = [spec]
            self.assertEqual(self.upgrade(profile, client), profile)
            wrong = deepcopy(profile)
            wrong['hooks']['PreToolUse'][0]['matcher'] = '^Read$'
            with self.assertRaises(ValueError):
                self.upgrade(wrong, client)
            wrong = deepcopy(profile)
            wrong['hooks']['PreToolUse'][0]['hooks'][0]['tool'] = 'rail_event'
            with self.assertRaises(ValueError):
                self.upgrade(wrong, client)
