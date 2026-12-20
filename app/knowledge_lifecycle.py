"""Source-derived lifecycle policy. No independent store, model or observer."""
from collections import Counter
from datetime import datetime, timezone, timedelta
import json
import re
import unicodedata
from hashlib import sha256

from admission import POLICY, canonical_scope, current_content
WITHHELD = {'obsolete','superseded','revoked','rejected','expired','review_due','disputed','needs_review','reference',
            'draft','proposed','reverted','withdrawn','cancelled','deprecated','unknown','experimental','open','pending'}
ACCEPTED = {'accepted','verified','active','confirmed'}
KIND_ALIASES={'config':'configuration','engineering_lesson':'pattern','lesson':'pattern','note':'fact'}


def key(value):
    return unicodedata.normalize('NFKC',str(value or '')).strip().casefold()


def instant(value):
    if value is None or value == '':return None
    result=datetime.fromisoformat(str(value).replace('Z','+00:00'))
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)


def recorded_at(meta):
    raw=meta.get('date') or meta.get('updated') or meta.get('started')
    if raw is None:return None
    text=str(raw)
    try:
        stamp=datetime.fromisoformat(text.replace('Z','+00:00'))
    except ValueError:
        return None
    if len(text)==10:
        return stamp.replace(hour=23,minute=59,second=59,microsecond=999999,tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None


APPLICABILITY_QUALIFIERS=('applicability','version','conditions','exceptions')
TEMPORAL_BOUNDS=('valid_from','valid_until','valid_to')
QUALIFIERS=APPLICABILITY_QUALIFIERS+TEMPORAL_BOUNDS


def applicability(meta):
    return json.dumps([meta.get(k) for k in APPLICABILITY_QUALIFIERS],ensure_ascii=False,sort_keys=True,default=str)


def intervals_overlap(meta_a,meta_b):
    def bounds(m):
        return instant(m.get('valid_from')),instant(m.get('valid_until') or m.get('valid_to'))
    a,b=bounds(meta_a)
    c,d=bounds(meta_b)
    return all(x is None or y is None or x<y for x,y in ((a,b),(c,d),(a,d),(c,b)))


def document_hash(note):
    from admission import document
    return sha256(document(note).encode('utf8')).hexdigest()


def applicable(meta):
    return json.dumps([meta.get(k) for k in QUALIFIERS],ensure_ascii=False,sort_keys=True,default=str)

def duplicate_identity(n):
    body=' '.join(re.sub(r'^#\s+[^\n]*(?:\n|$)','',current_content(n)).split())
    if not body:return None
    meta={**n['meta'],**n.get('_effective_meta',{})}
    concept=json.dumps([meta.get(k) for k in ('subject','predicate','value','fact_key')],
                       ensure_ascii=False,sort_keys=True,default=str)
    return (key(n['scope']),applicable(meta),key(meta.get('type')),concept,sha256(body.encode('utf-8')).hexdigest())

def trust(n):
    meta={**n['meta'],**n.get('_effective_meta',{})}
    return (key(meta.get('status'))=='verified',bool(meta.get('verified_at') or meta.get('last_verified')),str(n.get('date','')),n['path'])

def governance_summary(record):
    """List and excerpt consumers can fetch full review evidence via governance."""
    from copy import deepcopy
    summary = {k:v for k,v in record.items() if not k.startswith('_')}
    if isinstance(record.get('admission'),dict):
        summary['admission'] = {k:v for k,v in record['admission'].items() if k!='evidence'}
    return deepcopy(summary)

def consolidate_rows(rows):
    groups={};result=[]
    for row in rows:
        identity=row.get('_dedup') if isinstance(row,dict) else None
        if identity:groups.setdefault(tuple(identity),[]).append(row)
        else:result.append(row)
    selected=[]
    for group in groups.values():
        winner=max(group,key=lambda r:r['_trust'])
        sources=list(dict.fromkeys(s for r in group for s in r.get('evidence_sources',[])))
        chosen={k:v for k,v in winner.items() if k not in {'_dedup','_trust'}}
        chosen['evidence_sources']=sources
        chosen['governance']={**chosen['governance'],'evidence_sources':sources}
        selected.append((rows.index(winner),chosen))
    # Preserve native relevance order among representatives.
    return [r for _,r in sorted([(rows.index(r),r) for r in result]+selected,key=lambda p:p[0])]


def temporal(meta, now=None):
    now=now or datetime.now(timezone.utc)
    kind=key(meta.get('knowledge_kind') or meta.get('type'))
    kind=KIND_ALIASES.get(kind,kind)
    result={'state':'current','usable_as_current':True,'review_after':None,'freshness':'unknown'}
    try:
        start=instant(meta.get('valid_from'));end=instant(meta.get('valid_until') or meta.get('valid_to'))
        review=instant(meta.get('review_after'))
        if start and end and start>=end:raise ValueError('Empty validity interval')
        recorded=recorded_at(meta)
        if recorded and recorded>now:result.update(state='not_yet_recorded',usable_as_current=False)
        if start and start>now:result.update(state='not_yet_valid',usable_as_current=False)
        if end and end<=now:result.update(state='expired',usable_as_current=False)
        base=instant(meta.get('verified_at') or meta.get('last_verified'))
        # A decision date establishes when it took effect, not technical validation.
        if kind in {'decision','preference','task'} and base is None:
            base=instant(meta.get('accepted_at') or meta.get('decided') or meta.get('date'))
        days=30 if kind in {'configuration','version'} else 90 if kind in {'fact','memory_fact','pattern','pitfall'} else None
        if review is None and base and days:review=base+timedelta(days=days)
        if review:result['review_after']=review.isoformat()
        if result['usable_as_current'] and review and review<=now:result.update(state='review_due',usable_as_current=False)
        if base:result['freshness']='decision_effective_date' if kind in {'decision','preference','task'} and not (meta.get('verified_at') or meta.get('last_verified')) else 'explicitly_verified'
        if days and base is None:result.update(state='needs_review',usable_as_current=False)
    except (TypeError,ValueError,OverflowError):
        result.update(state='invalid_lifecycle',usable_as_current=False)
    status=key(meta.get('status'))
    if status in WITHHELD:result.update(state=status,usable_as_current=False)
    elif status not in ACCEPTED:result.update(state='unknown_status',usable_as_current=False)
    return result


def build_view(notes, now=None, deduplicate=True, project_states=None, tombstones=None):
    """Exact content consolidation and explicitly keyed conflicts; never guess semantics."""
    from checkpoint_lifecycle import is_history
    view={n['path']:{**temporal({**n['meta'],**n.get('_effective_meta',{})},now),'source':n['permalink'],
        'evidence_sources':[n['permalink']],'policy':POLICY} for n in notes}
    identities={}
    for n in notes:
        for identity in (n['path'],n['path'].removesuffix('.md'),n['permalink'],n['title']):
            identities.setdefault(identity,set()).add(n['path'])
        if is_history(n['meta']):view[n['path']].update(state='history',usable_as_current=False)
        admission=n.get('_admission',{})
        view[n['path']].update(admission=admission,scope=n['scope'])
        if admission.get('decision')=='accepted' and not current_content(n):
            view[n['path']].update(state='invalid_projection',usable_as_current=False)
        if admission.get('decision')!='accepted' and (view[n['path']]['usable_as_current'] or view[n['path']]['state'] in {'unknown','unknown_status'}):
            view[n['path']].update(state=admission.get('decision') or 'candidate',usable_as_current=False,
                reason=admission.get('reason') or 'No source-bound admission review')
        if key(n['scope']) in {'unknown',''}:
            view[n['path']].update(state='unknown_scope',usable_as_current=False)
        if any(n['meta'].get(k) is True for k in ('is_example','acceptance_fixture','synthetic','test_fixture')):
            view[n['path']].update(state='example',usable_as_current=False)
        authored_snapshot=n['meta'].get('capture')=='deliberate' and n['meta'].get('agent') in {'codex','claude'} and bool(n['meta'].get('session_id')) and n['title'].startswith('Codex checkpoint - ')
        if n['meta'].get('type') in {'codex_session','coding_session','checkpoint','session_checkpoint','session','handoff'} or authored_snapshot:
            view[n['path']].update(state='session_snapshot',usable_as_current=False,
                reason='Session state is a historical snapshot; use an exact checkpoint to resume.')
        if n['meta'].get('type') in {'task','task_record','worklog','progress','todo'}:
            view[n['path']].update(state='task_record',usable_as_current=False,reason='Task state is not a reusable knowledge assertion.')
        state=(project_states or {}).get(canonical_scope(n['scope']),n.get('_project_state'))
        blocked=n.get('_assertion_state')
        if blocked:
            view[n['path']].update(state=blocked,usable_as_current=False)
        if state in ('completed','retired') and canonical_scope(n['scope'])!='global':
            view[n['path']].update(state='project_'+state,usable_as_current=False)
        if n.get('_retention_state'):
            view[n['path']].update(state=n['_retention_state'],usable_as_current=False)
        if tombstones and (n['permalink'],n.get('document_hash') or document_hash(n)) in tombstones:
            view[n['path']].update(state='tombstoned',usable_as_current=False)
    # Keep the original admission decision when withdrawing a replacement edge.
    # Recomputing only temporal metadata would accidentally revive unreviewed data.
    base_view={p:dict(v) for p,v in view.items()}
    # Resolve edges together: iteration order cannot choose the winner of a cycle.
    edges={n['path']:set() for n in notes};by_path={n['path']:n for n in notes}
    for n in notes:
        if not view[n['path']]['usable_as_current']:continue
        targets=re.findall(r'-\s*(?:supersedes|replaces)\s+\[\[([^\]|]+)',n['content'])
        explicit=n['meta'].get('supersedes',[])
        targets+=explicit if isinstance(explicit,list) else [explicit] if isinstance(explicit,str) else []
        for target in targets:
            matches=identities.get(target,[])
            if len(matches)!=1:continue  # An ambiguous title cannot revoke unrelated knowledge.
            old=by_path[next(iter(matches))]
            if old['path']==n['path'] or key(old['scope'])!=key(n['scope']) or applicable(old['meta'])!=applicable(n['meta']):continue
            edges[n['path']].add(old['path'])
    def reaches(start,target):
        pending=list(edges[start]);seen=set()
        while pending:
            item=pending.pop()
            if item==target:return True
            if item not in seen:seen.add(item);pending.extend(edges[item])
        return False
    cyclic={path for path in edges if reaches(path,path)}
    excluded=set(cyclic);conflicts={}
    for _ in range(len(notes)+1):
        view={p:dict(v) for p,v in base_view.items()}
        for path in excluded:
            view[path].update(state='disputed',usable_as_current=False,
                reason='Cyclic or conflicting replacement requires review.',conflicting_sources=conflicts.get(path,[]))
        for source,targets in edges.items():
            if source in excluded:continue
            for target in targets:
                if target not in excluded and base_view[target]['usable_as_current']:view[target].update(state='superseded',usable_as_current=False,replaced_by=by_path[source]['permalink'])
        groups={}
        for n in notes:
            if not view[n['path']]['usable_as_current']:continue
            meta={**n['meta'],**n.get('_effective_meta',{})};fact=meta.get('fact_key');claims=[]
            if not fact and meta.get('subject') and meta.get('predicate'):fact=[key(meta['subject']),key(meta['predicate'])]
            if fact and meta.get('value') is not None:claims.append((fact,meta['value']))
            proof=n.get('_admission',{}).get('evidence',{})
            if isinstance(proof,dict):
                for claim in proof.get('claims',[]):
                    if all(isinstance(claim.get(k),str) and claim[k] for k in ('subject','predicate','value')):
                        claims.append(([key(claim['subject']),key(claim['predicate'])],claim['value']))
            for fact,value in claims:
                identity=(canonical_scope(n['scope']),applicability(meta),json.dumps(fact,ensure_ascii=False,sort_keys=True))
                from knowledge_dedup import normalize_typed_value, extract_polarity
                text=str(value)
                if meta.get('value') is not None:text+=' '+current_content(n)
                typed=('version',str(value)) if key(meta.get('predicate'))=='version' else normalize_typed_value(value)
                signature=(typed,extract_polarity(text))
                groups.setdefault(identity,[]).append((n,signature,meta))
        found=set()
        for group in groups.values():
            if len({value for _,value,_ in group})<2:continue
            for n,value,meta in group:
                others=[x['permalink'] for x,v,m in group if v!=value and intervals_overlap(meta,m)]
                if others:
                    found.add(n['path'])
                    conflicts[n['path']]=list(dict.fromkeys(others))
        if not found-excluded:break
        excluded.update(found)
    duplicates={}
    for n in notes:
        if not view[n['path']]['usable_as_current']:continue
        identity=duplicate_identity(n)
        if not identity:continue
        duplicates.setdefault(identity,[]).append(n)
    for group in duplicates.values() if deduplicate else []:
        ordered=sorted(group,key=trust,reverse=True)
        representative=ordered[0];sources=[n['permalink'] for n in ordered]
        for n in ordered:
            view[n['path']]['evidence_sources']=sources
            if n is not representative:view[n['path']].update(state='duplicate',usable_as_current=False,canonical=representative['permalink'])
    return view


def report(notes, view):
    rows=[{'path':n['path'],'title':n['title'],**view[n['path']]} for n in notes]
    return {'policy':POLICY,'evaluated_at':datetime.now(timezone.utc).isoformat(),
        'counts':dict(Counter(r['state'] for r in rows)),'notes':len(rows),
        'unstructured':sum(not n['meta'].get('fact_key') and not n['meta'].get('memory_event') and
            not (n['meta'].get('subject') and n['meta'].get('predicate')) for n in notes),
        'freshness_unknown':sum(r['freshness']=='unknown' for r in rows),
        'review_queue':[r for r in rows if r['state'] in {'disputed','review_due','expired','invalid_lifecycle','needs_review'}],
        'verification_backlog':[{**r,'review_reason':'Missing reliable verification date; establish applicability and review horizon.'}
            for r in rows if r['usable_as_current'] and r['freshness']=='unknown'],
        'records':rows,'limits':['Free text without shared fact keys is not automatically contradiction-resolved.',
            'Original evidence is retained; total storage is not hard-capped.']}
