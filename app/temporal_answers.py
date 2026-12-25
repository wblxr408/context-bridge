"""Cited time queries use current admission and the source state at the requested instant."""
from datetime import datetime, time, timezone
from admission import current_content
from knowledge_lifecycle import build_view, temporal
from memory_runtime import scope_matches, tokens


def cutoff(value):
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value,str) or not value.strip():
        raise ValueError('Expected a calendar date or ISO timestamp with UTC offset')
    stamp=datetime.fromisoformat(value.replace('Z','+00:00'))
    if len(value)==10:
        return datetime.combine(stamp.date(),time.max,timezone.utc)
    if stamp.tzinfo is None:
        raise ValueError('An as-of timestamp requires an explicit UTC offset')
    return stamp.astimezone(timezone.utc)


def recorded_before(note, instant):
    provenance=note.get('time_provenance') or {}
    if provenance.get('state')=='provided':
        return cutoff(provenance['occurred_at'])<=instant
    if provenance.get('state')=='date_only':
        return cutoff(provenance['source_date'])<=instant
    return False


def event_time(raw):
    """Keep source precision; date-only evidence spans the whole calendar day."""
    value = str(raw)
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if len(value) == 10:
        return {'occurred_at': None, 'source_date': value, 'time_precision': 'date_only'}
    if stamp.tzinfo is None:
        return {'occurred_at': None, 'source_date': value, 'time_precision': 'ambiguous_timezone'}
    return {'occurred_at': stamp.astimezone(timezone.utc).isoformat(), 'source_date': value, 'time_precision': 'provided'}


def time_interval(item):
    raw = item.get('source_date') or item.get('occurred_at')
    if item.get('time_precision') == 'ambiguous_timezone' or not raw:
        return datetime.min.replace(tzinfo=timezone.utc), datetime.max.replace(tzinfo=timezone.utc)
    end = cutoff(raw)
    start = datetime.combine(end.date(), time.min, timezone.utc) if item.get('time_precision') == 'date_only' else end
    return start, end


def document_evidence(notes, terms, instant, historical, explicit_time):
    # Exclude future sources before interpreting replacement and conflict edges.
    notes=[n for n in notes if not n['meta'].get('memory_event') and not n['meta'].get('automatic_capture')
           and n['meta'].get('managed_by')!='engineering-memory' and n.get('_admission',{}).get('decision')=='accepted'
           and (not explicit_time or recorded_before(n,instant))]
    states=build_view(notes,now=instant,deduplicate=False)
    result=[]
    for note in notes:
        state=states[note['path']]
        if not (state['usable_as_current'] or state['state']=='disputed'
                or historical and state['state'] in {'superseded','expired','review_due'}):
            continue
        body=current_content(note)
        meta=note['meta']
        if not terms.intersection(tokens(' '.join([note['title'],str(meta.get('subject','')),str(meta.get('predicate','')),body]))):
            continue
        spans=note['_admission']['evidence']
        spans=spans.get('current_spans') if isinstance(spans,dict) else None
        quotes=spans or [body]
        quote=max(quotes,key=lambda q:len(terms.intersection(tokens(q))))
        provenance=note['time_provenance']
        result.append({'source':note['permalink'],'quote':quote,'occurred_at':provenance['occurred_at'],
                       'source_date':provenance['source_date'],'time_precision':provenance['state'],
                       'value':quote,'state':state['state'],'subject':note['title']})
    return result


def answer(memory,query,scope,as_of,history,*,bound_mode=False):
    if type(history) is not bool:
        raise ValueError('history must be boolean')
    instant=cutoff(as_of)
    explicit=history or as_of is not None
    terms=set(tokens(query))
    scope=memory.resolve_scope(scope)
    with memory._catalog_read():
        revision=memory.catalog.revision()
        groups=memory.observations(scope,as_of=instant,include_history=history,bound_mode=bound_mode)
        notes=[n for n in memory.notes() if scope_matches(n['scope'],scope,bound=bound_mode)]
        records=document_evidence(notes,terms,instant,history,explicit)
        for group in groups:
            evidence=group['history'] if history else group.get('conflicting_evidence',group['current_evidence'])
            if not terms.intersection(tokens(group['subject']+' '+group['predicate'])) and not any(
                    terms.intersection(tokens(item['value']+' '+item['quote'])) for item in evidence):
                continue
            for item in evidence:
                if item in group['current_evidence']:
                    state='current'
                elif item in group.get('conflicting_evidence',[]):
                    state='disputed'
                else:
                    status='accepted' if item['role']=='user' and item['authority'] else 'experimental'
                    state=temporal({**item,'type':item['kind'],'date':item['occurred_at'],'status':status},instant)['state']
                    if state=='current':state='superseded'
                records.append({**item,'subject':group['subject'],'predicate':group['predicate'],'state':state})
        conflicts=[r for r in records if r['state']=='disputed']
        if not explicit and not conflicts:
            return None  # Ordinary current answers keep the existing recall/synthesis path.
        if conflicts and not history:records=conflicts
        records.sort(key=lambda r:(r['occurred_at'] or r.get('source_date') or '',r['source']))
        citations=list(dict.fromkeys(r['source'] for r in records))
        bindings=memory.catalog.bindings(citations)
        if (not records or {b['source'] for b in bindings}!=set(citations)
                or not memory.validate_sources(bindings) or memory.catalog.revision()!=revision):
            return {'status':'insufficient_evidence','answer':'没有足够的已审阅来源支持该时间范围。','citations':[]}
    support=[{'citation':r['source'],'quote':r['quote']} for r in records]
    status='historical_evidence' if history else 'conflicting_evidence' if conflicts else 'as_of_evidence'
    text='已审阅来源存在冲突，无法确定该事实。' if status=='conflicting_evidence' else '\n'.join(r['quote'] for r in records)
    return {'status':status,'answer':text,'as_of':instant.isoformat(),'timeline':records,
            'citations':citations,'support':support,'time_basis':'source occurrence; current source admission'}
