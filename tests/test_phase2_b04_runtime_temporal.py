"""Consumer regressions for BRIDGE-AUD-05, -07 and -13."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from admission_fixture import admit_note
from memory_integration import dispatch
from memory_runtime import MemoryRuntime, markdown, parse_note
from session_scope import issue_scope_grant, revoke_scope_grant


HOME = 'd:/sandbox'
TARGET = 'd:/other'
CHILD = HOME + '/sub'
SESSION = 'b04-session'


@pytest.fixture
def memory(tmp_path):
    vault = tmp_path / 'vault'
    vault.mkdir()
    runtime = MemoryRuntime(vault, tmp_path / 'state.sqlite', use_models=False)
    try:
        yield runtime
    finally:
        runtime.close()


def document(memory, name, scope, body, **meta):
    path = memory.vault / (name + '.md')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(markdown(dict(title=name, scope=scope, permalink='main/' + name, **meta), body),
                    encoding='utf-8')
    admit_note(memory, path)
    return path


def retain(memory, event, value, recorded, **fields):
    quote = f'The recorded quota rule is {value}.'
    claim = dict(subject='quota', predicate='rule', value=value, quote=quote, scope=TARGET,
                 source='user', kind='fact', authority=True, verified_at=recorded, **fields)
    result = memory.retain(event, [claim], {'user': quote}, recorded)
    path = Path(result['source'])
    admit_note(memory, path)
    return parse_note(path, memory.vault)['permalink']


def grant(memory, now, mode='once'):
    memory.session_scope = HOME
    memory.session_id = SESSION
    return issue_scope_grant(memory.db, TARGET, grant_mode=mode, duration_minutes=5, now=now,
                             bound_scope=HOME, session_id=SESSION, reason='review quota')['grant_id']


def assert_single_use(memory, grant_id, tool):
    row = memory.db.execute('SELECT used_count, uses_remaining FROM scope_grants WHERE grant_id=?',
                            (grant_id,)).fetchone()
    assert tuple(row) == (1, 0)
    events = memory.db.execute(
        "SELECT tool_name, operation_id FROM scope_audit_log WHERE consumed=1 AND grant_id=?",
        (grant_id,)).fetchall()
    assert len(events) == 1 and events[0]['tool_name'] == tool and events[0]['operation_id']
    assert not memory.db.execute("SELECT 1 FROM scope_audit_log WHERE reason='grant_exhausted'").fetchall()


@pytest.mark.parametrize('tool', ['memory_reflect', 'memory_knowledge_page'])
@pytest.mark.parametrize('temporal', [False, True])
def test_one_use_covers_nested_evidence_but_not_the_next_operation(memory, tool, temporal):
    now = datetime.now(timezone.utc)
    source = retain(memory, 'quota', '500 req/min', (now - timedelta(days=1)).isoformat())
    grant_id = grant(memory, now)
    args = dict(query='quota', scope=TARGET)
    if temporal:
        args['as_of'] = now.isoformat()
    if tool == 'memory_knowledge_page':
        args.update(name='Quota', refresh=True)
    result = dispatch(memory, tool, args)['structuredContent']['result']
    assert result['citations'] == [source], result
    assert '500 req/min' in (result.get('answer') or result['content'])
    assert_single_use(memory, grant_id, tool)
    denied = memory.reflect('quota', TARGET)
    assert denied['reason'] == 'grant_exhausted' and denied['citations'] == []


@pytest.mark.parametrize('change', ['revoke', 'expire'])
@pytest.mark.parametrize('page', [False, True])
def test_authority_must_survive_generation(memory, change, page):
    body = 'ORBIT delivery requires a signed receipt.'
    document(memory, 'private', TARGET, body)
    clock = [datetime.now(timezone.utc)]
    memory.clock = lambda: clock[0]
    grant_id = grant(memory, clock[0])
    generated = []

    def generate(evidence):
        generated.append(evidence['sources'][0]['excerpt'])
        if change == 'revoke':
            revoke_scope_grant(memory.db, grant_id)
        else:
            clock[0] += timedelta(minutes=6)
        return dict(answer=body, citations=['main/private'],
                    support=[dict(citation='main/private', quote=body)])

    result = (memory.page('Policy', 'ORBIT', TARGET, True, generate) if page
              else memory.reflect('ORBIT', TARGET, generate))
    assert generated == [body]
    assert result['out_of_scope'] and result['citations'] == []
    assert body not in json.dumps(result) and 'main/private' not in json.dumps(result)
    assert_single_use(memory, grant_id, 'memory_knowledge_page' if page else 'memory_reflect')
    if page:
        assert memory.page('Policy', 'ORBIT', TARGET, history=True)['out_of_scope']
        grant(memory, clock[0])
        assert memory.page('Policy', 'ORBIT', TARGET, history=True)['versions'] == []


@pytest.mark.parametrize('api', ['reflect', 'recall', 'observations'])
def test_even_multi_use_grants_block_delivery_after_revocation(memory, monkeypatch, api):
    now = datetime.now(timezone.utc)
    retain(memory, 'protected', '500 req/min', (now - timedelta(days=1)).isoformat())
    grant_id = grant(memory, now, mode='multi')
    revoked = []
    # Revoke on the way back from an actual evidence read, after authorization.
    method = '_observations' if api == 'observations' else '_recall'
    original = getattr(memory, method)

    def revoke_after_read(*args, **kwargs):
        result = original(*args, **kwargs)
        if not revoked:
            revoked.append(revoke_scope_grant(memory.db, grant_id))
        return result

    monkeypatch.setattr(memory, method, revoke_after_read)
    if api == 'observations':
        assert memory.observations(TARGET) == []
    else:
        result = getattr(memory, api)('quota', scope=TARGET)
        assert result.get('out_of_scope') and '500 req/min' not in json.dumps(result)
    assert revoked
    assert memory.db.execute('SELECT used_count FROM scope_grants WHERE grant_id=?', (grant_id,)).fetchone()[0] == 1


def test_strict_page_policy_has_independent_versions_and_no_parent_bindings(memory):
    document(memory, 'parent/parent-record', HOME, 'ORBIT parent-only evidence.')
    document(memory, 'child/record', CHILD, 'ORBIT child evidence.')
    broad = memory.page('Rules', 'ORBIT', CHILD, refresh=True)
    assert 'main/parent/parent-record' in broad['citations']
    memory.session_scope = CHILD
    strict = memory.page('Rules', 'ORBIT')
    assert 'parent-record' not in json.dumps(strict)
    assert strict['citations'] == ['main/child/record']
    assert [b['path'] for b in strict['source_bindings']] == ['child/record.md']
    assert strict['version'] != broad['version']
    assert [r['version'] for r in memory.page('Rules', 'ORBIT', history=True)['versions']] == [strict['version']]
    with pytest.raises(ValueError):
        memory.page('Rules', 'ORBIT', version=broad['version'])
    memory.session_scope = None
    assert memory.page('Rules', 'ORBIT', CHILD)['version'] == broad['version']


def test_stale_page_and_attempts_do_not_reveal_reassigned_source(memory):
    body = 'ORBIT restricted procedure.'
    source = 'main/parent/parent-record'
    path = document(memory, 'parent/parent-record', CHILD, body)
    memory.session_scope = CHILD

    def generate(evidence):
        return dict(answer=body, citations=[source], support=[dict(citation=source, quote=body)])

    page = memory.page('Rules', 'ORBIT', refresh=True, generator=generate)
    assert page['status'] == 'current'
    rejected = memory.page('Rules', 'ORBIT', refresh=True, generator=lambda _: dict(
        answer=body, citations=[source], support=[dict(citation=source, quote='unsubstantiated')]))
    assert rejected['status'] == 'refresh_rejected'
    admit_note(memory, path, scope=HOME)
    stale = memory.page('Rules', 'ORBIT')
    assert stale['stale'] and stale['content'] is None and stale['citations'] == []
    assert stale['source_bindings'] == []
    for result in (stale, memory.page('Rules', 'ORBIT', history=True)):
        assert 'parent-record' not in json.dumps(result) and body not in json.dumps(result)
    with pytest.raises(ValueError):
        memory.page('Rules', 'ORBIT', version=page['version'])


@pytest.mark.parametrize('include_history', [False, True])
def test_empty_recall_does_not_count_foreign_documents(memory, include_history):
    memory.session_scope = HOME
    before = memory.recall('ORBIT', mode='text', include_history=include_history)
    for i in range(4):
        document(memory, f'outside/{i}', TARGET, 'ORBIT confidential')
    after = memory.recall('ORBIT', mode='text', include_history=include_history)
    assert after == before


@pytest.fixture
def times():
    now = datetime.now(timezone.utc)
    return [(now - timedelta(days=d)).isoformat() for d in (5, 3, 1)]


@pytest.mark.parametrize('edge', ['valid_to', 'invalidated_by', 'both'])
@pytest.mark.parametrize('api', ['observations', 'memory_recall', 'memory_reflect', 'memory_knowledge_page'])
def test_effective_quota_is_shared_across_reads(memory, times, edge, api):
    old, between, switch = times
    fields = {}
    if edge != 'invalidated_by':
        fields['valid_to'] = switch
    if edge != 'valid_to':
        fields['invalidated_by'] = 'quota-2'
    first = retain(memory, 'quota-1', '100 req/min', old, valid_from=old, **fields)
    # The replacement was recorded before it became effective.
    last = retain(memory, 'quota-2', '500 req/min', between, valid_from=switch)

    def read(**options):
        if api == 'observations':
            return memory.observations(TARGET, **options)
        args = dict(query='quota', scope=TARGET, **options)
        if api == 'memory_knowledge_page':
            args['name'] = 'Rates'
        return dispatch(memory, api, args)['structuredContent']['result']

    current = read()
    assert '500 req/min' in json.dumps(current) and '100 req/min' not in json.dumps(current)
    assert first not in json.dumps(current) and last in json.dumps(current)
    past = read(as_of=between)
    assert '100 req/min' in json.dumps(past) and '500 req/min' not in json.dumps(past)
    assert '100 req/min' not in json.dumps(read(as_of=switch))
    history = read(include_history=True)
    assert '100 req/min' in json.dumps(history) and '500 req/min' in json.dumps(history)
    if api == 'observations':
        group, = history
        assert group['current'] == '500 req/min'
        original, replacement = group['history']
        assert original['valid_from'] == old and replacement['valid_from'] == switch
        for key, value in fields.items():
            assert original[key] == value
    if api == 'memory_recall':
        assert {r['source_event']: r['temporal_state'] for r in history['results']} == {
            'quota-1': 'historical', 'quota-2': 'current'}
    if api == 'memory_knowledge_page':
        assert read()['version'] == current['version']


def test_document_edge_precedes_conflict_detection_and_page_selection(memory, times):
    old, between, switch = times
    for name, value, stamp, extra in [('old', '100', old, dict(invalidated_by='main/new')),
                                      ('new', '500', switch, {})]:
        document(memory, name, TARGET, f'Quota is {value} req/min.', date=stamp, valid_from=stamp,
                 fact_key='quota', value=value, **extra)
    assert [r['permalink'] for r in memory.recall('quota', scope=TARGET)['results']] == ['main/new']
    assert memory.page('Rates', 'quota', TARGET)['citations'] == ['main/new']
    assert [r['permalink'] for r in memory.recall('quota', scope=TARGET, as_of=between)['results']] == ['main/old']
    assert memory.reflect('quota', TARGET, as_of=between)['citations'] == ['main/old']


def test_page_preserves_independent_in_scope_proofs_after_recall_consolidation(memory, times):
    old, _, recent = times
    first = retain(memory, 'proof-one', '500 req/min', old)
    second = retain(memory, 'proof-two', '500 req/min', recent)
    memory.session_scope = TARGET
    current = memory.page('Rates', 'quota')
    assert set(current['citations']) == {first, second}
    assert {b['source'] for b in current['source_bindings']} == {first, second}
    assert memory.page('Rates', 'quota')['status'] == 'current'
    admit_note(memory, memory._event_path('proof-one'), scope=HOME)
    stale = memory.page('Rates', 'quota')
    assert stale['stale'] and first not in json.dumps(stale)


def test_page_drops_old_claim_when_one_source_crosses_a_time_boundary(memory, times, monkeypatch):
    old = times[0]
    moment = [datetime.now(timezone.utc)]
    switch = (moment[0] + timedelta(days=1)).isoformat()
    claims = [dict(subject='quota', predicate='rule', value=value, quote=f'Quota is {value}.',
                   source='user', scope=TARGET, kind='fact', verified_at=old, **fields)
              for value, fields in [('100 req/min', dict(valid_from=old, valid_to=switch)),
                                    ('500 req/min', dict(valid_from=switch))]]
    result = memory.retain('scheduled', claims, {'user': ' '.join(c['quote'] for c in claims)}, old)
    admit_note(memory, Path(result['source']))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment[0]

    monkeypatch.setattr('note_catalog.utcnow', Clock.now)
    monkeypatch.setattr('knowledge_lifecycle.datetime', Clock)
    monkeypatch.setattr('temporal_answers.datetime', Clock)
    assert memory.observations(TARGET)[0]['current'] == '100 req/min'
    assert '100 req/min' in memory.reflect('quota', TARGET)['answer']
    assert [r['source_event'] for r in memory.recall('quota', scope=TARGET)['results']] == ['scheduled']
    page = memory.page('Rates', 'quota', TARGET)
    assert page['status'] == 'current', page.get('error')
    assert '100 req/min' in page['content'] and '500 req/min' not in page['content']
    moment[0] = datetime.fromisoformat(switch)
    assert '500 req/min' in memory.recall('quota', scope=TARGET)['results'][0]['excerpt']
    stale = memory.page('Rates', 'quota', TARGET)
    assert stale['stale'] and stale['content'] is None and stale['source_bindings'] == []
    current = memory.page('Rates', 'quota', TARGET, refresh=True)
    assert '500 req/min' in current['content'] and '100 req/min' not in current['content']
