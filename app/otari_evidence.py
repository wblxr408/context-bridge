"""Version-bound source windows and exact on-wire sizing for the research workflow."""
import json

from otari_gateway import encode_gateway_request


def bounded_document(text,source_ref,*,revision=None,start=0,limit=60000):
    if (type(start) is not int or not 0<=start<=len(text)
            or type(limit) is not int or not 1<=limit<=60000):
        raise ValueError('Invalid source character range')
    end=min(start+limit,len(text))
    excerpt=text[start:end]
    return {'text':excerpt, 'source_ref':source_ref, 'revision':revision,
            'source_chars':len(text), 'source_bytes':len(text.encode('utf-8')),
            'retained_bytes':len(excerpt.encode('utf-8')), 'start':start, 'end':end,
            'range_unit':'unicode_characters', 'truncated':start!=0 or end<len(text),
            'next_offset':end if end<len(text) else None}


def mcp_document(task,record):
    """Reject incomplete reads even when the transport reports a successful tool execution."""
    try:
        raw=record.get('output','')
        envelope=json.loads(raw) if isinstance(raw,str) else raw
    except (ValueError,TypeError):
        envelope={}
    if not isinstance(envelope,dict):envelope={}
    source=envelope.get('structuredContent',envelope)
    if not isinstance(source,dict):source={}
    text=source.get('text')
    if (record.get('truncated') or envelope.get('truncated') or source.get('truncated')
            or source.get('start',0)!=0 or source.get('next_offset') is not None
            or not isinstance(text,str) or not text.strip() or len(text)>60000
            or source.get('source_chars',len(text))!=len(text)
            or source.get('source_bytes',len(text.encode()))!=len(text.encode())
            or source.get('retained_bytes',len(text.encode()))!=len(text.encode())):
        marker={'kind':'remote_mcp','server':record.get('server'),'call_id':record.get('id'),
                'recovery':'read_source','truncated':True}
        for key in ('citation','revision','source_ref','source_bytes','source_chars',
                    'retained_bytes','start','end','range_unit','next_offset'):
            value=source.get(key,record.get(key))
            if isinstance(value,(int,str)):marker[key]=value
        task.setdefault('incomplete_sources',[]).append(marker)
        task['source_warnings'].append('远程资料未完整读取，请按登记的来源和版本重新获取。')
        return None
    return source


def insufficient(task):
    task['answer']={'status':'insufficient_evidence','citations':[],'support':[],
                    'answer':'完整证据尚不可用。请按来源版本补齐原文，或调整请求容量后沿用已保存的完整来源。'}


def _required_sources(payload):
    mandatory={item.get('citation') for item in payload.get('candidate',{}).get('support',[])}
    for row in payload.get('observations',[]):
        conflicts=row.get('conflicting_evidence') or []
        if conflicts or row.get('status') in ('disputed','conflicting','conflict'):
            refs=[entry.get('source') for key in ('conflicting_evidence','current_evidence','history')
                  for entry in (row.get(key) or []) if isinstance(entry,dict) and entry.get('source')]
            if not refs:
                # Without coordinates we cannot determine which documents are involved.
                return {s['permalink'] for s in payload['sources']}
            mandatory.update(refs)
    for source in payload['sources']:
        if (source.get('status') in ('disputed','conflicting','conflict') or
                any(source.get(k) for k in ('conflicts','conflict','conflicting_evidence','disputed'))):
            mandatory.add(source['permalink'])
    return mandatory


def _window(source,cap,protected):
    text=source['excerpt']
    if source['permalink'] in protected or len(text)<=cap:return source
    first=cap//2
    last=len(text)-(cap-first)
    # Keep both endpoints as distinct contiguous quotes. Never join across an omitted interval.
    return dict(source,excerpt=text[:first],end_excerpt=text[last:],source_chars=len(text),
                excerpt_ranges=[[0,first],[last,len(text)]],partial=True)


def check_visible_support(answer,payload):
    sources={s['permalink']:s for s in payload['sources'] if s.get('partial')}
    for item in answer.get('support',[]):
        source=sources.get(item['citation'])
        if source and not any(item['quote'] in section for section in (source['excerpt'],source['end_excerpt'])):
            raise ValueError('Evidence outside the transmitted windows cannot support an answer')


def fit_request(task,payload,*,role,instructions,schema):
    """Preserve the full journal. Size only the current answer/review wire representation."""
    settings=task['gateway']
    maximum=int(settings.get('max_request_bytes',512*1024))
    model=str(settings.get('models',{}).get(role,'')).strip()
    def bundle(sources):
        data=dict(payload,sources=sources)
        messages=[{'role':'system','content':instructions},
                  {'role':'user','content':json.dumps(data,ensure_ascii=False,allow_nan=False)}]
        encoded,_=encode_gateway_request(settings,model,messages,role=role,schema=schema)
        return len(encoded),messages,data

    sources=payload['sources']
    size,messages,data=bundle(sources)
    if size<=maximum:return messages,data
    protected=_required_sources(payload)
    best=None
    # Individual sources must fit intact. A missing or irreducible conflict cannot
    # be hidden by dropping a citation or truncating the supporting evidence.
    if len(sources)>1 and all(bundle([s])[0]<=maximum for s in sources):
        low,high=256,max(len(s['excerpt']) for s in sources)
        while low<=high:
            cap=(low+high)//2
            count,trial,parts=bundle([_window(s,cap,protected) for s in sources])
            if count<=maximum:
                best=(count,trial,parts)
                low=cap+1
            else:
                high=cap-1
    task['evidence_budget']={'role':role,'limit_bytes':maximum,'full_request_bytes':size,
                             'recoverable':best is None,'source_count':len(sources),
                             'source_refs':[s['permalink'] for s in sources]}
    if best is None:
        task['evidence_budget']['reason']='required_evidence_exceeds_request'
        task['source_warnings'].append('请求容量无法容纳必要证据。完整来源仍可回读，请扩大容量或限定问题范围。')
        insufficient(task)
        return None,None
    task['evidence_budget'].update(request_bytes=best[0],partial_sources=[
        s['permalink'] for s in best[2]['sources'] if s.get('partial')])
    return best[1],best[2]
