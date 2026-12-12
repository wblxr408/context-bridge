"""Offline answer/review coverage using a real journal, gateway encoder and source snapshots."""
import json
import unittest
from unittest.mock import patch

if __package__:
    from . import test_storage_r11_r12 as research
else:
    import test_storage_r11_r12 as research


RULE = '普通订单允许退款。'
EXCEPTION = '冻结期间禁止退款。'
QUESTION = '普通订单在冻结期间能退款吗？'


def policy(index, length):
    text = ['发票和订单核验通过。', '普通订单按月归档。', '采购记录须登记。'][index]
    body = (text * length)[:length]
    clause = [RULE, EXCEPTION, '补充条款本月生效。'][index]
    middle = length // 2
    return RULE + body[len(RULE):middle] + clause + body[middle+len(clause):]


class ResearchCoverage(unittest.TestCase):
    gateway = research.ResearchLimits.gateway
    response = research.ResearchLimits.response

    def setUp(self):
        research.ResearchLimits.setUp(self)
        self.config['otari']['models']['review'] = 'review'
        self.answer_detail = ''
        self.inputs = []

    def send(self, request, **kwargs):
        # A reviewer only sees the supplied documents. A hidden exception would
        # let an unconditional answer through as well as biasing the first pass.
        body = json.loads(request.data)
        evidence = json.loads(body['messages'][-1]['content'])
        self.inputs.append(evidence)
        self.outbound.append(request.data)
        exception = next((s for s in evidence['sources'] if EXCEPTION in s['excerpt']), None)
        if body['model'] == 'review':
            cited = evidence['candidate']['citations']
            approved = not exception or exception['permalink'] in cited
            result = dict(approved=approved, issues=[] if approved else [EXCEPTION])
        else:
            source = exception or evidence['sources'][0]
            citation = source['permalink']
            quote = EXCEPTION if exception else RULE
            result = dict(status='synthesized', answer=quote+self.answer_detail, citations=[citation],
                          support=[dict(citation=citation, quote=quote)])
        return self.response(dict(choices=[dict(message=dict(content=json.dumps(result)))], usage=self.usage))

    def web(self, texts, **metadata):
        pages = {'https://docs.example.org/'+str(i): dict(url='https://docs.example.org/'+str(i),
                                                         title='条款', text=text, **metadata)
                 for i, text in enumerate(texts)}
        self.records = [dict(type='web_search', status='completed', sources=[dict(url=u) for u in pages])]
        flow = research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway,
                                         source_loader=pages.__getitem__)
        return flow.run(flow.create(QUESTION, web=True)['id'])

    def test_full_originals_can_be_reused_after_a_limit_blocks_an_unmarked_conflict(self):
        originals = [policy(i, 60000) for i in range(3)]
        first = self.web(originals)
        self.assertEqual(first['answer']['status'], 'insufficient_evidence')
        self.assertEqual(len(self.outbound), 0)
        self.assertTrue(first['evidence_budget']['recoverable'])
        self.assertEqual(first['evidence_budget']['role'], 'reflect')
        self.assertGreater(first['evidence_budget']['full_request_bytes'], first['evidence_budget']['limit_bytes'])
        self.assertEqual([s['excerpt'] for s in first['sources']], originals)
        self.config['otari']['max_request_bytes'] = 600000
        workflow = research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        retry = workflow.run(workflow.create(QUESTION, evidence_task_id=first['id'])['id'])
        self.assertEqual(retry['quality']['state'], 'approved')
        self.assertEqual(retry['answer']['citations'], [first['sources'][1]['permalink']])
        self.assertEqual(retry['answer']['support'][0]['quote'], EXCEPTION)
        self.assertEqual(len(self.inputs), 2)
        for evidence in self.inputs:
            self.assertEqual([s['excerpt'] for s in evidence['sources']], originals)

    def test_review_with_too_little_space_cannot_approve_a_shortened_second_document(self):
        self.config['otari']['max_request_bytes'] = 16384
        self.answer_detail = '依据完整审核记录。' * 90
        result = self.web([policy(1, 1400), policy(0, 1400)])
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertEqual(result['answer']['citations'], [])
        self.assertTrue(result['evidence_budget']['recoverable'])
        self.assertEqual(result['evidence_budget']['role'], 'review')
        self.assertEqual(result['steps'][-1]['result']['value']['status'], 'synthesized')

    def test_reducing_json_whitespace_can_preserve_a_borderline_original(self):
        originals = [policy(0, 1800), policy(1, 1800)]
        self.web(originals)
        limit = max(map(len, self.outbound)) - 1
        self.outbound.clear()
        self.inputs.clear()
        self.config['otari']['max_request_bytes'] = limit
        retried = self.web(originals)
        self.assertEqual(retried['answer']['status'], 'synthesized')
        self.assertEqual(len(self.outbound), 2)
        self.assertLessEqual(max(map(len, self.outbound)), limit)
        self.assertTrue(all([s['excerpt'] for s in row['sources']] == originals for row in self.inputs))

    def test_resuming_a_legacy_prepared_window_does_not_replay_partial_evidence(self):
        flow = research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        old = flow.create(QUESTION)
        source = dict(kind='official_web', permalink='web/source/r1', title='订单条款', excerpt=RULE+EXCEPTION+'结束')
        preview = dict(source, excerpt=RULE, end_excerpt='结束', partial=True)
        old.update(status='paused', retrieved=True, observations=[], sources=[source],
                   error=dict(kind='transport_error'),
                   steps=[dict(name='answer', state='prepared', arguments=dict(role='reflect',
                               operation_id='bridge-'+old['id']+'-answer'),
                               messages=[dict(role='user', content=json.dumps(dict(sources=[preview])))])])
        with self.memory.db as db:
            db.execute('UPDATE otari_tasks SET body=? WHERE id=?', (json.dumps(old), old['id']))
        result = flow.run(old['id'])
        self.assertEqual(len(self.inputs), 0)
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertTrue(result['evidence_budget']['recoverable'])
        self.assertEqual(result['sources'], [source])

    def test_remote_invalid_end_coordinate_cannot_become_a_complete_read(self):
        remote = dict(citation='main/orders', title='订单条款', revision='v3', text=RULE, start=0, end=len(RULE)+2)
        self.records = [dict(type='mcp', name='read_source', status='completed', server='published',
                             output=json.dumps(dict(structuredContent=remote)))]
        flow = research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        result = flow.run(flow.create(QUESTION, mcp=True, source_policy='remote_only')['id'])
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertEqual(len(self.inputs), 0)
        self.assertEqual(result['incomplete_sources'][0]['revision'], 'v3')

    def remote_policies(self, bodies):
        self.records = [dict(type='mcp', name='read_source', status='completed', id=str(i), server='published',
                             output=json.dumps(dict(structuredContent=dict(citation=citation, title='退款政策',
                                                                          revision='v3', text=body))))
                        for i, (citation, body) in enumerate(bodies)]
        flow = research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        return flow.run(flow.create(QUESTION, mcp=True, source_policy='remote_only')['id'])

    def test_an_extra_completed_read_cannot_disappear_at_the_remote_record_limit(self):
        docs = [('main/'+str(i), RULE) for i in range(10)] + [('main/freeze', EXCEPTION)]
        result = self.remote_policies(docs)
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertEqual(len(self.inputs), 0)
        self.assertEqual(result['incomplete_sources'][0]['call_id'], '10')

    def test_same_revision_cannot_silently_discard_a_different_second_body(self):
        result = self.remote_policies([('main/orders', RULE), ('main/orders', EXCEPTION)])
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertEqual(len(self.inputs), 0)
        self.assertEqual(result['incomplete_sources'][0]['revision'], 'v3')
        identical = self.remote_policies([('main/orders', EXCEPTION)] * 2)
        self.assertEqual(identical['answer']['status'], 'synthesized')
        self.assertEqual(len(identical['answer']['citations']), 1)
        self.assertEqual(len(identical['sources']), 1)

    def test_unidentifiable_completed_remote_read_blocks_an_unqualified_answer(self):
        result = self.remote_policies([('main/orders', RULE), ('', EXCEPTION)])
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertEqual(len(self.inputs), 0)
        self.assertEqual(result['incomplete_sources'][0]['call_id'], '1')

    def test_over_limit_public_response_blocks_an_answer_from_the_other_page(self):
        class Reply:
            status = 200
            def __init__(self, body):
                self.body = body.encode()
            def getheader(self, key, default=None):
                return {'Content-Type': 'text/plain', 'ETag': 'v3'}.get(key, default)
            def read(self, limit):
                return self.body[:limit]
        urls = ['https://docs.example.org/orders', 'https://docs.example.org/freeze']
        self.records = [dict(type='web_search', status='completed', sources=[dict(url=u) for u in urls])]
        pages = [Reply(RULE), Reply('x' * (512*1024) + EXCEPTION)]
        flow = research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        with patch('otari_sources.socket.getaddrinfo', return_value=[(None,None,None,None,('1.1.1.1',443))]), \
             patch('otari_sources.http.client.HTTPSConnection.request'), \
             patch('otari_sources.http.client.HTTPSConnection.getresponse', side_effect=pages):
            result = flow.run(flow.create(QUESTION, web=True)['id'])
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertEqual(len(self.inputs), 0)
        self.assertEqual(result['incomplete_sources'][0]['url'], urls[1])
        self.assertEqual(result['incomplete_sources'][0]['revision'], 'v3')
        self.assertEqual(result['sources'][0]['excerpt'], RULE)

    def test_web_missing_suffix_disclosed_by_coordinates_blocks_otherwise_plausible_answer(self):
        first = self.web([RULE], start=0, end=len(RULE), source_chars=len(RULE)+len(EXCEPTION),
                         next_offset=len(RULE), revision='v2')
        self.assertEqual(first['answer']['status'], 'insufficient_evidence')
        self.assertEqual(len(self.inputs), 0)
        self.assertEqual(first['incomplete_sources'][0]['revision'], 'v2')
        self.assertEqual(first['incomplete_sources'][0]['next_offset'], len(RULE))

    def test_saved_old_memory_excerpt_cannot_turn_into_an_authoritative_source_on_reuse(self):
        workflow = research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        old = workflow.create(QUESTION)
        old.update(status='completed', retrieved=True, observations=[],
                   sources=[dict(kind='memory', permalink='main/orders', title='旧条款', excerpt=RULE)])
        with self.memory.db as db:
            db.execute('UPDATE otari_tasks SET body=? WHERE id=?', (json.dumps(old), old['id']))
        result = workflow.run(workflow.create(QUESTION, evidence_task_id=old['id'])['id'])
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertEqual(len(self.inputs), 0)
        self.assertEqual(result['incomplete_sources'][0]['permalink'], 'main/orders')

    def test_partial_local_source_with_bad_geometry_cannot_hide_the_earlier_condition(self):
        recall = dict(evidence=dict(observations=[], sources=[
            dict(permalink='main/orders', title='订单条款', excerpt=RULE, excerpt_start=200, excerpt_complete=True)]))
        workflow = research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        with patch.object(self.memory, 'reflect', return_value=recall):
            result = workflow.run(workflow.create(QUESTION)['id'])
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertEqual(len(self.inputs), 0)
        self.assertEqual(result['incomplete_sources'][0]['excerpt_start'], 200)

    def test_a_quote_must_be_contiguous_within_one_authorized_passage(self):
        from otari_workflow import supported_answer
        citation = 'main/orders'
        answer = dict(status='synthesized', answer=RULE, citations=[citation],
                      support=[dict(citation=citation, quote=RULE+'\n'+EXCEPTION)])
        references = [dict(permalink=citation, excerpt=RULE)]
        observations = [dict(current_evidence=[dict(source=citation, quote=EXCEPTION)])]
        with self.assertRaises(ValueError):
            supported_answer(answer, references, observations)
        answer['support'][0]['quote'] = EXCEPTION
        self.assertEqual(supported_answer(answer, references, observations)['citations'], [citation])

    def test_local_authorized_body_includes_the_condition_outside_the_search_preview(self):
        from admission_fixture import admit_note
        body = RULE + '使用业务流水登记。' * 160 + EXCEPTION + '请保留签收记录。' * 100
        path = self.memory.vault / 'orders.md'
        path.write_text(research.markdown({'title': '订单退款', 'scope': 'global', 'permalink': 'main/orders'}, body),
                        encoding='utf-8')
        admit_note(self.memory, path)
        workflow = research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        result = workflow.run(workflow.create(QUESTION)['id'])
        self.assertEqual(result['answer']['status'], 'synthesized')
        self.assertEqual(result['answer']['support'][0]['quote'], EXCEPTION)
        self.assertEqual(len(self.inputs), 2)
        for evidence in self.inputs:
            self.assertEqual(evidence['sources'][0]['excerpt'], body)
