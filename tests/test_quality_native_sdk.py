"""Consume one reviewed document through the installed SDK and managed reader."""
import os
import unittest

import test_sdk_host as sdk
from admission import review
from memory_runtime import parse_note


@unittest.skipUnless(os.name == 'nt', 'Uses the installed Windows Basic Memory SDK')
class NativeDelivery(unittest.TestCase):
    def test_sdk_and_mcp_recover_the_same_scoped_approved_exception(self):
        f = sdk.SDKHost()
        self.addCleanup(f.doCleanups)
        f.setUp()

        def call(name, **arguments):
            data = f.owner.execute({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                    'params': {'name': name, 'arguments': arguments}})
            return data['result']['structuredContent']['result']

        scope = 'D:/sdk'
        rule = 'ORBIT 1. ' + 'data ' * 1800
        exception = 'No late credit.'
        body = rule + '\n\n' + 'Pending trial entry.' + '\n\n' + exception
        msg = f.call('write', 'bm_write', {'content': body, 'title': 'Refund', 'directory': 'approved',
                     'metadata': {'scope': scope}, 'project': 'main', 'output_format': 'json'})
        self.assertTrue(f.owner.drain_write())
        saved = f.owner.writes.status(msg['write_id'])
        self.assertTrue(saved['saved'])
        identifier = saved['receipt']['permalink']
        note = f.call('read', 'bm_read', {'identifier': identifier, 'project': 'main',
                                         'output_format': 'json', 'include_history': True})
        path = f.vault / note['file_path'].removeprefix('main/')
        review(f.memory.db, parse_note(path, f.vault), 'accepted', scope, 'Refund exception reviewed',
               {'current_spans': [rule, exception], 'effective_metadata': {'status': 'accepted', 'type': 'preference'}})
        approved = rule + '\n\n' + exception
        args = {'query': 'ORBIT', 'mode': 'text', 'scope': scope}
        public = call('memory_recall', **args)['results'][0]
        self.assertEqual(len(public['excerpt']), len(approved))
        self.assertEqual(public['excerpt'], approved)
        brief = call('memory_recall', compact=True, **args)['results'][0]
        self.assertFalse(brief['excerpt_complete'])
        raw = f.owner.execute({'jsonrpc': '2.0', 'id': 2, 'method': 'engineering/runtime',
                               'params': {'name': 'recall', 'kwargs': args}})
        internal = raw['result']['structuredContent']['result']['results'][0]
        self.assertLess(len(internal['excerpt']), len(approved))
        self.assertEqual(internal['readback'], brief['readback'])

        for module, tool, query in [('ranked_search', 'bm_search', args),
                                    ('context', 'bm_context', {'identifier': identifier, 'scope': scope})]:
            options = {**query, 'project': 'main', 'compact': False, 'output_format': 'json'}
            for client in ('sdk', 'mcp'):
                with self.subTest(tool=tool, client=client):
                    def consume(**changes):
                        request = {**options, **changes}
                        response = f.call(module, tool, request) if client == 'sdk' else call(tool, **request)
                        return [row.get('primary_result', row) for row in response['results']]
                    complete = consume()[0]
                    self.assertEqual(len(complete['content']), len(approved))
                    self.assertEqual(complete['content'], approved)
                    self.assertTrue(complete['content_complete'])
                    self.assertEqual(consume(scope='D:/unrelated'), [])
                    compact = consume(compact=True)[0]
                    self.assertFalse(compact['content_complete'])
                    ref = compact['readback']
                    evidence = call(ref['name'], **ref['arguments'])
                    self.assertEqual(evidence['scope'], scope)
                    self.assertEqual(evidence['admission']['review_id'], compact['governance']['admission']['review_id'])
                    self.assertEqual(evidence['admission']['evidence']['current_spans'], [rule, exception])
