"""Version-bound evidence from a WikiTrace compilation and a replay of evidence selection."""
from collections import Counter
import json
import org_wikitrace

SCHEMA = """
CREATE TABLE IF NOT EXISTS kn_run_traces (
    team TEXT NOT NULL, rule TEXT NOT NULL, version INTEGER NOT NULL, evidence TEXT NOT NULL,
    member TEXT NOT NULL, compilation TEXT NOT NULL,
    PRIMARY KEY(team,rule,version,evidence),
    FOREIGN KEY(team,rule,version) REFERENCES kn_bundles(team,rule,version)
);
"""


def bind(db, team, member, data):
    import org_knowledge as k
    k.shape(data, 'rule version evidence record', 'raw_turn')
    rule, version = k.text(data['rule']), k.num(data['version'])
    bundle, revision = k.get_bundle(db, team, member, rule, version, 'write')
    evidence = k.text(data['evidence'])
    item = next((item for item in json.loads(bundle['evidence']) if item['id'] == evidence), None)
    if item is None:
        k.fail(400, 'Choose an evidence ID from this frozen version')
    k.quote_from(db, team, member, bundle['scope'], item['source'], item['quote'])
    raw = data['record']
    fields = ('step_id', 'outcome', 'body', 'insight_items')
    if not isinstance(raw, dict) or not set(fields) <= raw.keys():
        k.fail(400, 'Provide a WikiTrace compilation record with insight_items')
    step = k.text(raw['step_id'])
    if not org_wikitrace.STEP.fullmatch(step):
        k.fail(400, 'Unknown compilation step ID')
    insights = []
    for insight in k.seq(raw['insight_items'], 1, 32):
        if not isinstance(insight, dict) or not {'title','guideline','applicability'} <= insight.keys():
            k.fail(400, 'An insight requires its title, guideline and applicability')
        applicability = insight['applicability']
        if not isinstance(applicability,str) or len(applicability)>4000 or '\x00' in applicability:
            k.fail(400,'Invalid applicability text')
        insights.append(dict(title=k.text(insight['title'],4000), guideline=k.text(insight['guideline'],4000),
                             applicability=applicability))
    report = dict(step_id=step, outcome=k.enum(raw['outcome'], {'success','failure'}),
                  body=k.text(raw['body'], 48000), insight_items=insights)
    if 'raw_turn' in data:
        turn = data['raw_turn']
        k.shape(turn,'file line data')
        filename, line = k.text(turn['file']), k.num(turn['line'])
        original = k.source_at(db,team,member,bundle['scope'],item['source'])['body']
        if not org_wikitrace.RAW_FILE.fullmatch(filename) or not org_wikitrace.contains_original(turn['data'],original):
            k.fail(400, 'The cited turn must contain the registered original')
        report['raw_locator'] = dict(path=f'raw/{step}/{filename}',line=line)
    compilation = k.enc(report)
    if revision['author'] != member:
        k.fail(403, 'Only the proposal author may bind a run')
    key = (team, rule, version, evidence)
    previous = db.execute('SELECT compilation FROM kn_run_traces WHERE team=? AND rule=? AND version=? AND evidence=?', key).fetchone()
    if previous:
        if previous[0] != compilation:
            k.fail(409, 'This evidence already has a different compilation')
        return {'recorded':False}
    if revision['status'] != 'proposed':
        k.fail(409, 'Add run bindings before the version is published')
    db.execute('INSERT INTO kn_run_traces VALUES(?,?,?,?,?,?)', (*key, member, compilation))
    db.execute("INSERT OR IGNORE INTO memory_rule_links VALUES(?,?,?,?,?)",(team,bundle['scope'],step,rule,version))
    k.audit(db, team, member, 'knowledge_trace_bind', rule, version, evidence)
    return {'recorded':True}


def failed_evidence(db, team, member, scope, request, evidence_ids):
    """Read the PhaseAnalyzer task_summaries and member attribution from immutable sources."""
    import org_knowledge as k
    k.shape(request, 'source mapping')
    source = k.source_at(db,team,member,scope,request['source'])
    mapping = request['mapping']
    if not isinstance(mapping,dict) or not 1 <= len(mapping) <= 128 or any(v not in evidence_ids for v in mapping.values()):
        k.fail(400, 'Map observed task IDs to evidence within this rule version')
    try:
        result = json.loads(source['body'])
        tasks = result['stats']['task_summaries']
    except (KeyError,TypeError,ValueError,RecursionError):
        k.fail(400, 'The original must be a PhaseAnalyzer result with task summaries')
    k.seq(tasks,1,512)
    observed = {}
    for task in tasks:
        if not isinstance(task,dict) or not isinstance(task.get('task_id'),str) or type(task.get('is_correct')) is not bool:
            k.fail(400,'Each analysis task needs an ID and a correctness judgement')
        key = task['task_id']
        if key in observed:
            k.fail(400,'The analysis has duplicate task IDs')
        observed[key] = task['is_correct']
    if mapping.keys() - observed.keys():
        k.fail(400,'A mapped task is absent from the source analysis')
    failed = sorted(key for key in mapping if not observed[key])
    return dict(source=source['source_id'],failed_tasks=failed,mapping=mapping), Counter(mapping[key] for key in failed)


def maintenance(db, team, member, data):
    import org_knowledge as k
    from org_rules import iter_impacts
    k.shape(data, 'rule version limit', 'holdout memevolve')
    rule, version = k.text(data['rule']), k.num(data['version'])
    limit = k.num(data['limit'])
    if limit > 32:
        k.fail(400, 'Choose an evidence budget between 1 and 32')
    bundle, revision = k.get_bundle(db, team, member, rule, version, 'read')
    scope = bundle['scope']
    evidence = json.loads(bundle['evidence'])
    cases = json.loads(bundle['cases'])
    ids = [e['id'] for e in evidence]
    for item in evidence:
        source = k.source_at(db, team, member, scope, item['source'])
        item['original'] = source['body']
        item['fact_at'] = source['fact_at']
        trace = db.execute('SELECT compilation FROM kn_run_traces WHERE team=? AND rule=? AND version=? AND evidence=?',
                           (team,rule,version,item['id'])).fetchone()
        item['trace'] = json.loads(trace[0]) if trace else None
    evaluation = cases
    if 'holdout' in data:
        evaluation = []
        seen = set()
        for case in k.seq(data['holdout'], 1, 48):
            k.shape(case, 'id evidence')
            identifier = k.text(case['id'])
            if identifier in seen or case['evidence'] not in ids:
                k.fail(400, 'Holdout case IDs must be distinct and cite registered evidence')
            seen.add(identifier)
            evaluation.append(case)
    frequencies = Counter(case['evidence'] for case in cases)
    candidates = {'registration':ids, 'case_coverage':sorted(ids,key=lambda key: -frequencies[key])}
    analysis = None
    if 'memevolve' in data:
        analysis, failures = failed_evidence(db,team,member,scope,data['memevolve'],ids)
        candidates['observed_failures'] = sorted(ids,key=lambda key: (-failures[key],-frequencies[key]))
    strategies = {}
    for name, order in candidates.items():
        selected = order[:limit]
        strategies[name] = {'evidence':selected,
                            'covered':[c['id'] for c in evaluation if c['evidence'] in selected],
                            'missed':[c['id'] for c in evaluation if c['evidence'] not in selected]}
    preferred = max(strategies, key=lambda name: len(strategies[name]['covered']))
    dependents = [{'task':path[-1][0], 'result':path[-1][1], 'impact':kind,
                   'path':[dict(task=t,result=r) for t,r in path], 'basis_review_id':basis or None}
                  for kind,path,basis,_ in iter_impacts(db,team,rule,version)]
    reviews = [dict(row) for row in db.execute(
        'SELECT id,task,result,status,disposition,note,resolved_against FROM review_cases '
        'WHERE team=? AND scope=? AND rule=? AND version=? ORDER BY id',(team,scope,rule,version))]
    return dict(rule=rule,version=version,status=revision['status'],evidence=evidence,
                dependents=dependents,reviews=reviews,strategies=strategies,recommended=preferred,analysis=analysis,
                evaluation_set='member_holdout' if 'holdout' in data else 'frozen_cases')
