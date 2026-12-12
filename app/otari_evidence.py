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


def complete_document(source,text):
    """Validate every declared coordinate, including legacy responses with no flag."""
    if (not isinstance(text,str) or not text.strip() or source.get('truncated')
            or source.get('partial') or source.get('excerpt_complete',True) is not True
            or source.get('next_offset') is not None):
        return False
    size=len(text.encode('utf-8'))
    expected={'start':0,'excerpt_start':0,'end':len(text),'source_chars':len(text),
              'source_bytes':size,'retained_bytes':size}
    return all(key not in source or (type(source[key]) is int and source[key]==value)
               for key,value in expected.items())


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
    if (record.get('truncated') or envelope.get('truncated')
            or any(not isinstance(source.get(key),str) or not source[key].strip()
                   for key in ('citation','title','revision'))
            or not complete_document(source,text) or len(text)>60000):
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


def validate_snapshots(task):
    """Do not promote previews or replay a legacy request built from shortened excerpts."""
    sources=task['sources']
    for source in sources:
        if (complete_document(source,source.get('excerpt')) and
                (source.get('kind')!='memory' or source.get('excerpt_complete') is True)):
            continue
        marker={key:source[key] for key in ('kind','permalink','revision','source_chars',
                'excerpt_start','source_bytes','next_offset') if key in source}
        marker.update(truncated=True,recovery='retrieve_complete_source')
        if marker not in task.setdefault('incomplete_sources',[]):
            task['incomplete_sources'].append(marker)
            task['source_warnings'].append('已存资料未确认包含完整正文，请重新检索授权来源。')
    if task.get('incomplete_sources'):
        return False

    # The journal reuses exact prepared requests and completed results on retry.
    # Never rewrite an old operation in place or accept its partial evidence.
    def matches(payload):
        return (isinstance(payload,dict) and payload.get('sources')==sources
                and payload.get('observations',[])==task.get('observations',[]))

    valid=not task.get('answer_context') or matches(task['answer_context'])
    for step in task['steps']:
        if step['name'] not in ('answer','answer_revision','review','review_revision'):
            continue
        try:
            payload=json.loads(step['messages'][-1]['content'])
        except (IndexError,KeyError,TypeError,ValueError):
            payload=None
        if not matches(payload):
            valid=False
            break
    if not valid:
        task['evidence_budget']={'reason':'incomplete_saved_request','recoverable':True,
                                 'source_refs':[s['permalink'] for s in sources]}
        task['source_warnings'].append('旧请求缺少完整证据。请沿用已保存的完整来源创建新任务。')
    return valid


def oversize_limit(config, gateway):
    """An explicit, reviewed research exception. The shared gateway limit stays in force elsewhere."""
    value = config.get('research', {}).get('oversize_max_request_bytes', 0)
    ordinary = int(gateway.get('max_request_bytes', 512 * 1024))
    if type(value) is not int or (value and not 128 <= ordinary < value <= 4 * 1024 * 1024):
        raise ValueError('Set oversize_max_request_bytes to 0 or above the ordinary limit, up to 4 MiB')
    return value


def fit_request(task, payload, *, role, instructions, schema, prepared=None):
    """Size real gateway messages without rewriting an already prepared operation."""
    settings = task['gateway']
    ordinary = int(settings.get('max_request_bytes', 512 * 1024))
    model = str(settings.get('models', {}).get(role, '')).strip()
    reviewer = settings.get('models', {}).get('review')
    reviewed = task.get('review_required') and isinstance(reviewer, str) and reviewer.strip()
    ceiling = task.get('oversize_max_request_bytes', 0) if reviewed else 0

    def encode(separators=None):
        if prepared is None:
            content = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=separators)
            messages = [{'role': 'system', 'content': instructions}, {'role': 'user', 'content': content}]
        else:
            messages = prepared['messages']
        data, _ = encode_gateway_request(settings, model, messages, role=role, schema=schema)
        return len(data), messages

    size, messages = encode()
    if size <= ordinary:
        return messages, dict(name='standard', limit_bytes=ordinary, request_bytes=size)
    compact = size
    if prepared is None:
        compact, messages = encode((',', ':'))
    maximum = max(ordinary, ceiling) if compact > ordinary else ordinary
    sources = payload['sources']
    task['evidence_budget'] = dict(role=role, limit_bytes=maximum, standard_limit_bytes=ordinary,
        full_request_bytes=size, compact_request_bytes=compact, recoverable=compact > maximum,
        source_count=len(sources), source_refs=[s['permalink'] for s in sources])
    if compact > maximum:
        task['evidence_budget']['reason'] = 'required_evidence_exceeds_request'
        task['source_warnings'].append('请求容量无法容纳全部证据。请扩大容量后沿用已保存的完整来源重新提问。')
        insufficient(task)
        return None, None
    name = 'oversize' if compact > ordinary else 'standard'
    task['evidence_budget'].update(request_bytes=compact, partial_sources=[], route=name)
    return messages, dict(name=name, limit_bytes=maximum, request_bytes=compact)
