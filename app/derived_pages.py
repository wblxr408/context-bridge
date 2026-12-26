"""Versioned projections in the existing engineering-memory owner and database."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from datetime import datetime,timezone
from uuid import uuid4,uuid5,NAMESPACE_URL

# A source revision alone cannot show whether the generator saw its full text.
PAGE_EVIDENCE = 'complete-scoped-evidence-v1'


def _complete_legacy_projection(memory, previous, scope, *, bound_mode=False):
    """Reuse a proven full, local projection without re-running a model."""
    if ('scoped_inputs' not in previous or
            previous.get('validation',{}).get('coverage')!='exact_evidence_only'):
        return False
    citations=previous.get('citations',[])
    if not citations:return False
    from capture_sanitizer import sanitize_capture
    bodies={}
    with memory._catalog_read():
        for note in memory._selected(scope,None,None,False,None,bound_mode=bound_mode):
            source=note['permalink']
            if source not in citations:continue
            if source in bodies or note['meta'].get('memory_event'):return False
            bodies[source]=sanitize_capture(note['content'],'memory').value
    return (all(bodies.get(source) for source in citations)
            and previous['content']=='\n\n'.join(bodies[source] for source in citations))

TABLES=(
    'CREATE TABLE IF NOT EXISTS memory_page_versions(name TEXT,id TEXT,payload TEXT,created TEXT,PRIMARY KEY(name,id))',
    'CREATE TABLE IF NOT EXISTS memory_page_current(name TEXT PRIMARY KEY,version TEXT,invalid_reason TEXT)',
    'CREATE TABLE IF NOT EXISTS memory_page_attempts(id TEXT PRIMARY KEY,name TEXT,status TEXT,candidate TEXT,report TEXT,created TEXT)',
)


def rule_inputs(state,sources):
    """Read authority from the host-configured registries at the point of use."""
    config=Path(state).parent/'config.json'
    try:
        ledgers=json.loads(config.read_text(encoding="utf-8-sig")).get("org_rule_ledgers",[])
    except FileNotFoundError:
        ledgers=[]
    bindings=[];blocked=False
    for owner in ledgers:
        try:
            with closing(sqlite3.connect(Path(owner["database"]).resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
                db.execute("BEGIN")
                for source in sorted(set(sources)):
                    rows=db.execute("""SELECT rule,scope,version,status FROM rules WHERE team=? AND source IN (?,?)
                        AND status IN ('active','withdrawn','superseded') ORDER BY rule,scope,version""",
                        (owner["team"],source,source[5:] if source.startswith("main/") else "main/"+source))
                    latest={}
                    for rule,scope,version,status in rows:
                        latest[rule,scope]=[source,owner["team"],scope,rule,version,status]
                    bindings.extend(latest.values())
                    blocked |= any(v[-1]!='active' for v in latest.values())
        except (sqlite3.Error,OSError):
            blocked=True
    return {"rules":bindings,"blocked":blocked}


def scoped_inputs(memory, scope, *, bound_mode=False):
    """Conservatively bind all eligible inputs that can affect this scope.

    Semantic recall can make a newly added note relevant without lexical overlap,
    so a same-scope change requires review. Another project's revision does not.
    Review identity is separate from the unchanged Markdown source version.
    """
    with memory._catalog_read():
        notes = memory._selected(scope, None, None, False, None, bound_mode=bound_mode)
        inputs = []
        for note in notes:
            entry = [note['path'], memory.catalog.source_version(note['path']),
                     note['permalink'], note['scope'], note.get('_admission', {}).get('review_id'),
                     sorted(note.get('evidence_sources', []))]
            if note['meta'].get('memory_event'):
                # The active subset of a multi-claim event can change without a file edit.
                entry.append(uuid5(NAMESPACE_URL, note['content']).hex)
            inputs.append(entry)
        return sorted(inputs, key=lambda row: row[0])


def _visible_sources(memory, scope, bound_mode):
    from memory_runtime import scope_matches
    return {(n['permalink'], n['path']) for n in memory.notes()
            if scope_matches(n['scope'], scope, bound=bound_mode)}


def _bindings(value, visible):
    """Only expose catalog fields for authorized path/permalink pairs, never cached extensions."""
    citations = set(value.get('citations', []))
    return [{k: b[k] for k in ('source', 'path', 'version')}
            for b in value.get('source_bindings', [])
            if b['source'] in citations and (b['source'], b['path']) in visible]


def _validation(value, scoped):
    # Residue, rejected quotes and arbitrary nested reports can contain old source text.
    if not scoped or not value:
        return value
    if value.get('coverage') == 'exact_evidence_only':
        return {'coverage': 'exact_evidence_only'}
    return {'accepted': value.get('accepted') is True}


def page(memory,name,query,operation,*,refresh=False,generator=None,history=False,version=None,
         as_of=None,include_history=False):
    from memory_runtime import atomic_text,markdown,parse_note,scope_key
    scope, bound_mode = operation.effective_scope, operation.bound_mode
    scoped = bool(scope or bound_mode)
    # Preserve the admin cache namespace. A strict policy can never read or
    # overwrite inherited evidence, even for the same normalized scope.
    key = [name, scope_key(scope)]
    if bound_mode:
        key.append('bound')
    identity = json.dumps(key, ensure_ascii=False)
    db=memory.db
    if as_of is not None or include_history:
        # Evidence time is independent of page version history. A past query
        # must never publish a historical answer over the current projection.
        result = memory._reflect_authorized(query, operation, as_of=as_of, history=include_history)
        citations = result['citations']
        visible = _visible_sources(memory, scope, bound_mode)
        bindings = _bindings(dict(citations=citations, source_bindings=memory.source_bindings(citations)), visible)
        if {b['source'] for b in bindings} != set(citations) or not memory.validate_sources(bindings):
            raise ValueError('source_changed_during_generation')
        return dict(name=name, query=query, scope=scope or 'global', historical=True, version=None,
                    status=result['status'], as_of=result.get('as_of', as_of), stale=False,
                    content=result['answer'] if citations else None, citations=citations, source_bindings=bindings)
    for statement in TABLES:db.execute(statement)
    current=db.execute('SELECT * FROM memory_page_current WHERE name=?',(identity,)).fetchone()
    legacy=db.execute('SELECT * FROM memory_pages WHERE name=?',(identity,)).fetchone()
    if current is None and legacy:
        revision='legacy-'+uuid4().hex
        payload={'version':revision,'query':legacy['query'],'content':legacy['content'],'citations':json.loads(legacy['citations']),
                 'generation':legacy['generation'],'source_bindings':[],'validation':{'coverage':'legacy_unverified'}}
        with db:
            db.execute('INSERT INTO memory_page_versions VALUES(?,?,?,?)',(identity,revision,json.dumps(payload,ensure_ascii=False),datetime.now(timezone.utc).isoformat()))
            db.execute('INSERT INTO memory_page_current VALUES(?,?,?)',(identity,revision,'legacy_unverified'))
        current=db.execute('SELECT * FROM memory_page_current WHERE name=?',(identity,)).fetchone()
    if history:
        return {'name':name,'scope':scope or 'global','current_version':current['version'] if current else None,
            'versions':[{'version':r['id'],'created':r['created']} for r in db.execute('SELECT id,created FROM memory_page_versions WHERE name=? ORDER BY created DESC LIMIT 20',(identity,))],
            'attempts':[{**dict(r),'candidate':{} if scoped else json.loads(r['candidate']),
                         'report':{} if scoped else json.loads(r['report'])} for r in
                db.execute('SELECT id,status,candidate,report,created FROM memory_page_attempts WHERE name=? ORDER BY created DESC LIMIT 20',(identity,))]}
    if version:
        row=db.execute('SELECT payload FROM memory_page_versions WHERE name=? AND id=?',(identity,version)).fetchone()
        if row is None:raise ValueError('Unknown page version in this scope')
        loaded=json.loads(row[0])
        if scoped:
            bindings = _bindings(loaded, _visible_sources(memory, scope, bound_mode))
            if (not bindings or len(bindings) != len(loaded['source_bindings'])
                    or {b['source'] for b in bindings} != set(loaded['citations'])):
                raise ValueError('Unknown page version in this scope')
            loaded = {k: loaded[k] for k in ('version','query','content','citations')}
            loaded['source_bindings'] = bindings
        return {'name':name,'scope':scope or 'global','historical':True,'stale':True,**loaded}
    previous=None
    if current:
        previous=json.loads(db.execute('SELECT payload FROM memory_page_versions WHERE name=? AND id=?',(identity,current['version'])).fetchone()[0])
    sources_current=not previous or bool(previous.get('source_bindings')) and memory.validate_sources(previous['source_bindings'])
    if previous:
        authority=rule_inputs(memory.state,previous['citations'])
        sources_current=sources_current and not authority["blocked"] and previous.get('rule_bindings',[])==authority["rules"]
        if not sources_current:
            with db:db.execute("UPDATE memory_page_current SET invalid_reason=coalesce(invalid_reason,'source_changed') WHERE name=? AND version=?",
                               (identity,current['version']))
    inputs = scoped_inputs(memory, scope, bound_mode=bound_mode)
    visible = {(entry[2], entry[0]) for entry in inputs}
    # Recall consolidates equivalent proofs into one ranked result. Recheck the
    # extra proof paths independently, including aliases and review scope moves.
    additional = {source for entry in inputs for source in entry[5]} - {entry[2] for entry in inputs}
    if additional:
        visible.update(pair for pair in _visible_sources(memory, scope, bound_mode) if pair[0] in additional)
    if previous:
        allowed = _bindings(previous, visible)
        sources_current = (sources_current and len(allowed) == len(previous['source_bindings'])
                           and {b['source'] for b in allowed} == set(previous['citations']))
    generation=memory._generation()
    input_change = previous and (previous['scoped_inputs'] != inputs if 'scoped_inputs' in previous
                                 else previous['generation'] != generation)
    stale=not previous or not sources_current or bool(current['invalid_reason']) or bool(input_change) or previous['query']!=query
    partial_cache=bool(not stale and previous.get('evidence_policy')!=PAGE_EVIDENCE
                       and not _complete_legacy_projection(memory, previous, scope, bound_mode=bound_mode))
    stale=stale or partial_cache
    stable=uuid5(NAMESPACE_URL,identity).hex
    projection=memory._managed_path('engineering/knowledge-pages',stable+'.md')

    def render(value):
        return markdown({'title':name,'type':'knowledge_page','managed_by':'engineering-memory','source_query':value['query'],
            'scope':scope or 'global','citations':value['citations'],'version':value['version'],
            'current_semantics':'read memory_knowledge_page to validate source versions; file is a cached projection',
            'source_event':'knowledge-page:'+stable,'derived_from':value['citations'][:32],'history_origin':'managed_memory_projection'},
            '# '+name+'\n\n'+value['content']+'\n\n## 来源\n\n'+'\n'.join('- '+c for c in value['citations']))

    def own_projection():
        if projection.is_file() and parse_note(projection,memory.vault)['meta'].get('managed_by')!='engineering-memory':
            raise ValueError('Knowledge page destination contains a human-authored note')

    if refresh or not previous:
        candidate={};attempt=uuid4().hex;failure=None
        try:
            source_versions=memory.source_bindings()
            candidate=memory._reflect_authorized(query,operation,generator)
            if not operation.valid(db):raise ValueError('authorization_changed')
            if not candidate.get('citations'):raise ValueError('insufficient_evidence')
            bindings=_bindings(dict(citations=candidate['citations'],source_bindings=source_versions),visible)
            if set(b['source'] for b in bindings)!=set(candidate['citations']) or not memory.validate_sources(bindings):
                raise ValueError('source_changed_during_generation')
            if scoped_inputs(memory, scope, bound_mode=bound_mode) != inputs:raise ValueError('source_changed_during_generation')
            authority=rule_inputs(memory.state,candidate['citations'])
            if authority["blocked"]:raise ValueError('source_changed_during_generation')
            revision=uuid4().hex
            value={'version':revision,'query':query,'content':candidate['answer'],'citations':candidate['citations'],
                   'generation':generation,'source_bindings':bindings,'scoped_inputs':inputs,'evidence_policy':PAGE_EVIDENCE,
                   'validation':candidate.get('validation',{'coverage':'exact_evidence_only'})}
            own_projection()
            value["rule_bindings"]=authority["rules"]
            archive=memory._managed_path('engineering/knowledge-pages',stable+'/versions/'+revision+'.md')
            atomic_text(archive,render(value))
            # Archive is complete before the original DB pointer is switched. An orphan is never current.
            with db:
                db.execute('BEGIN IMMEDIATE')
                now_current=db.execute('SELECT version FROM memory_page_current WHERE name=?',(identity,)).fetchone()
                if (now_current[0] if now_current else None)!=(current['version'] if current else None):raise ValueError('page_changed_during_generation')
                if not memory.validate_sources(bindings) or scoped_inputs(memory, scope, bound_mode=bound_mode) != inputs or rule_inputs(memory.state,candidate["citations"])!=authority:raise ValueError('source_changed_before_publish')
                if not operation.valid(db):raise ValueError('authorization_changed')
                db.execute('INSERT INTO memory_page_versions VALUES(?,?,?,?)',(identity,revision,json.dumps(value,ensure_ascii=False),datetime.now(timezone.utc).isoformat()))
                db.execute('INSERT OR REPLACE INTO memory_pages VALUES(?,?,?,?,?,?)',(identity,query,scope or 'global',generation,value['content'],json.dumps(value['citations'])))
                db.execute('INSERT OR REPLACE INTO memory_page_current VALUES(?,?,NULL)',(identity,revision))
            previous=value;stale=False
        except Exception as exc:
            # Preserve the rejected candidate when reflect itself rejected it before returning.
            reflection=getattr(exc,'derivation_attempt',None)
            if reflection:
                row=db.execute('SELECT candidate FROM memory_derivation_attempts WHERE id=?',(reflection,)).fetchone()
                if row:candidate=json.loads(row[0])
            failure={'kind':str(exc) if str(exc) in {'source_changed_during_generation','source_changed_before_publish','page_changed_during_generation','insufficient_evidence'} else type(exc).__name__,
                     'validation':getattr(exc,'report',None),'reflection_attempt':reflection}
            with db:
                db.execute('INSERT INTO memory_page_attempts VALUES(?,?,?,?,?,?)',(attempt,identity,'rejected',json.dumps(candidate,ensure_ascii=False),json.dumps(failure,ensure_ascii=False),datetime.now(timezone.utc).isoformat()))
                if current and failure['kind']!='page_changed_during_generation':
                    db.execute('UPDATE memory_page_current SET invalid_reason=? WHERE name=? AND version=?',
                               (failure['kind'],identity,current['version']))
            stale=True
        if failure:
            if scoped:
                failure = {'kind': failure['kind']}
            return {'name':name,'query':query,'scope':scope or 'global','status':'refresh_rejected','stale':True,'content':None,
                'citations':[],'source_bindings':[],'previous_version':previous['version'] if previous else None,'attempt':attempt,'error':failure}
    if not stale and previous:
        # The original DB pointer is authoritative; repair a projection after interrupted publication.
        own_projection()
        expected=render(previous)
        if not projection.is_file() or projection.read_text(encoding='utf-8')!=expected:atomic_text(projection,expected)
    return {'name':name,'query':query,'scope':scope or 'global','status':'stale' if stale else 'current','stale':stale,
        **({'reason':'legacy_evidence_requires_refresh','refresh_required':True} if partial_cache and stale else {}),
        'version':None if stale else previous['version'],'previous_version':previous['version'] if stale and previous else None,
        'content':None if stale else previous['content'],'citations':[] if stale else previous['citations'],
        'source_bindings':[] if stale else _bindings(previous, visible),
        'validation':None if stale else _validation(previous.get('validation'), scoped),
        'source_freshness':'catalog_file_revisions_at_read_not_continuous_monitoring'}
