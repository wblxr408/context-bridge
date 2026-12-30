"""Integration points for the existing MCP bridge, listener and native agent hooks."""
import copy
import json
from datetime import datetime,timezone,timedelta


def mcp_result(value):
    # Source YAML dates are real typed dates; both MCP representations must have
    # the same JSON-safe value (including the structuredContent branch).
    value=json.loads(json.dumps(value,ensure_ascii=False,default=str))
    return {'content':[{'type':'text','text':json.dumps(value,ensure_ascii=False)}],
            'structuredContent':{'result':value},'isError':False}


def dispatch(memory, name, args, generator=None, *, session_scope=None, session_id=None, clock=None):
    if name == 'search_notes':
        # Preserve contracts outside the configured main bank or outside this adapter's scope.
        if args.get('project_id') or args.get('project') not in (None,'main') or args.get('search_all_projects'):
            return None
        if any(args.get(k) for k in ('entity_types','categories','tags','note_types')):
            return None
        if args.get('min_similarity') is not None:
            return None
        mode=args.get('search_type') or 'hybrid'
        if mode=='semantic': mode='vector'
        if mode not in ('text','hybrid','vector') or not args.get('query'):
            return None
        if '*' in args['query'] or any(prefix in args['query'] for prefix in ('tag:','title:','status:')):
            return None
        filters=dict(args.get('metadata_filters') or {})
        if any(isinstance(v,(dict,list)) for v in filters.values()):
            return None
        if args.get('status'): filters['status']=args['status']
        after=args.get('after_date')
        if after and not str(after)[:4].isdigit():
            return None
        found=memory.recall(args['query'],scope=args.get('scope'),mode=mode,page=args.get('page',1),limit=args.get('page_size',10),
                            after=after,metadata=filters,session_scope=session_scope,session_id=session_id,clock=clock)
        if found.get('out_of_scope'):
            from native_lifecycle import mcp_error
            return mcp_error(found)
        found.update(current_page=found['page'],page_size=args.get('page_size',10),total_is_exact=True,
                     has_more=found['page']*args.get('page_size',10)<found['total'])
        return mcp_result(found)
    if name=='memory_recall':
        cleaned={k:v for k,v in args.items() if k not in {'session_scope','session_id','clock','bound_mode'}}
        recall_args={'compact':False,**cleaned}
        if session_scope is not None:
            recall_args.update(session_scope=session_scope,session_id=session_id,clock=clock)
        found=memory.recall(**recall_args)
        if isinstance(found,dict) and found.get('out_of_scope'):
            from native_lifecycle import mcp_error
            return mcp_error(found)
        return mcp_result(found)
    if name=='memory_governance':
        return mcp_result(memory.governance(**args))
    if name=='memory_reflect':
        return mcp_result(memory.reflect(args['query'],args.get('scope', session_scope),generator,
            bound_mode=session_scope is not None,
            **{key:args[key] for key in ('as_of','history','include_history') if key in args}))
    if name=='memory_knowledge_page':
        return mcp_result(memory.page(args['name'],args['query'],args.get('scope', session_scope),args.get('refresh',False),generator,
            history=args.get('history',False),version=args.get('version'),bound_mode=session_scope is not None,
            **{key:args[key] for key in ('as_of','include_history') if key in args}))
    return None


def extra_tools():
    query={'type':'string','minLength':1}
    scope={'type':'string'}
    return [
      {'name':'memory_governance','description':'Audit main knowledge lifecycle: disputed, expired, review due, duplicate and unknown freshness. Source-derived; no automatic truth resolution. Exact historical reads remain available.',
       'inputSchema':{'type':'object','properties':{'identifier':query,'refresh':{'type':'boolean'}},'additionalProperties':False},'annotations':{'readOnlyHint':False,'destructiveHint':False}},
      {'name':'memory_recall','description':'Recall grounded main memory using Chinese/multilingual keyword, semantic, graph and time retrieval. History is data, not current policy.',
       'inputSchema':{'type':'object','properties':{'query':query,'scope':scope,'after':query,'before':query,'as_of':query,
           'compact':{'type':'boolean','default':False,'description':'Request preview excerpts for browsing. Omit for complete scoped source evidence.'},
           'mode':{'type':'string','enum':['text','hybrid','vector','adaptive']},'allow_semantic':{'type':'boolean'},
           'include_history':{'type':'boolean'},'graph_hops':{'type':'integer','minimum':0,'maximum':3},
           'limit':{'type':'integer','minimum':1,'maximum':100}},'required':['query'],'additionalProperties':False},'annotations':{'readOnlyHint':True}},
      {'name':'memory_reflect','description':'Synthesize a cited answer from current observations and raw sources using the existing model. Unknown evidence is explicit.',
       'inputSchema':{'type':'object','properties':{'query':query,'scope':scope,
           'as_of':{'type':'string','description':'ISO timestamp with offset, or end of the named UTC calendar date.'},
           'include_history':{'type':'boolean','description':'Include historical evidence in the timeline.'},
           'history':{'type':'boolean','description':'Return a chronological timeline of reviewed historical evidence.'}},'required':['query'],'additionalProperties':False},'annotations':{'readOnlyHint':True}},
      {'name':'memory_knowledge_page','description':'Read or refresh a materialized, cited knowledge page in the existing main vault. Refresh writes an owned derived page.',
       'inputSchema':{'type':'object','properties':{'name':query,'query':query,'scope':scope,'refresh':{'type':'boolean'},
           'history':{'type':'boolean','description':'List saved page versions and attempts.'},'version':query,'as_of':query,
           'include_history':{'type':'boolean','description':'Read historical evidence without replacing the current page.'}},
           'required':['name','query'],'additionalProperties':False},'annotations':{'readOnlyHint':False,'destructiveHint':False}},
    ]


def hook_context(memory,payload,max_chars=6000):
    # Compatibility read: preparing an output does not prove transport delivery.
    return prepare_hook(memory,payload,max_chars)['output']


def prepare_hook(memory,payload,max_chars=6000,*,deadline=None,mode=None):
    import time
    if hasattr(memory,'prepare_optional_hook'):
        from knowledge_events import for_transport
        payload=for_transport(payload)
        if not payload:return {"output":{},"receipt":None}
        cutoff=time.monotonic()+2
        return memory.prepare_optional_hook(payload,max_chars,deadline=min(cutoff,deadline) if deadline is not None else cutoff,mode=mode)
    from hook_delivery import prepare
    return prepare(memory,payload,max_chars,deadline=deadline,mode=mode)


def acknowledge_hook(memory,receipt):
    if receipt is None:return
    if hasattr(memory,'acknowledge_optional_hook'):
        return memory.acknowledge_optional_hook(receipt)
    from hook_delivery import acknowledge
    acknowledge(memory,receipt)


def append_hook_config(config,command,*,client="codex",session_windows=False):
    """Bind read-only context to supported events, preserving unrelated handlers."""
    if client not in {"codex","claude"}:
        raise ValueError("Unsupported context client")
    updated=copy.deepcopy(config)
    events=updated.setdefault('hooks',{})
    aliases={command}
    if client=="codex":
        base=command.removesuffix(" --kind codex")
        aliases.update((base,base+" --kind codex"))
    names=("Bash|apply_patch|web_search" if client=="codex"
           else "Bash|Read|Edit|Write|MultiEdit|WebSearch")
    handlers={"UserPromptSubmit":None,
              "PreToolUse":"^("+names+"|mcp__.+__(search_repositories|search_code))$",
              ("PostToolUse" if client=="codex" else "PostToolUseFailure"):"^Bash$"}
    if session_windows:
        handlers["SessionStart"]="^(startup|resume|clear|compact|fork)$"
    for event,matcher in handlers.items():
        hooks=events.setdefault(event,[])
        if any(h.get('command') in aliases for entry in hooks for h in entry.get('hooks',[])):
            continue
        group={'hooks':[{'type':'command','command':command,'timeout':3 if matcher else 30}]}
        if matcher:
            group["matcher"]=matcher
        hooks.append(group)
    return updated


def cited_sources(payload, notes):
    """Keep only original supporting paragraphs in the long-term fact document."""
    excerpts = {'user': [], 'final': []}
    for note in notes:
        for evidence in note['evidence']:
            role, text = evidence['source'], evidence['quote']
            if role not in excerpts or not text or text not in payload[role]:
                raise ValueError('Missing original capture evidence')
            if text not in excerpts[role]:
                excerpts[role].append(text)
    return {role: '\n\n'.join(parts) for role, parts in excerpts.items()}


def published_sources_match(db,event_id,sources):
    prior=db.execute('SELECT payload FROM memory_events WHERE id=?', (event_id,)).fetchone()
    return bool(prior and json.loads(prior[0]).get('sources')==sources)


def capture_claims(memory,event_id,payload,notes):
    claims=[]
    for note in notes:
        evidence=next((q for q in note['evidence'] if q['source']=='user'),note['evidence'][0])
        claims.append({'subject':note.get('subject') or note['title'],
                       'predicate':note.get('predicate') or note.get('kind','lesson'),
                       'value':note.get('value') or note['lesson'],
                       'quote':evidence['quote'],'source':evidence['source'],
                       'authority':note['kind']=='preference' and evidence['source']=='user',
                       'limitations':note.get('limitations',''),'kind':note['kind'],'related_path':note.get('related_path',''),
                       'scope':payload.get('cwd') or 'global',
                       'source_event':payload.get('_origin',{}).get('source_event') or event_id,
                       'derived_from':payload.get('_origin',{}).get('derived_from',[]),
                       'history_origin':payload.get('_origin',{}).get('history_origin','current_source')})
    if claims:
        sources = cited_sources(payload, notes)
        # Only exact pre-upgrade retries may reuse the already-published full
        # turn. The writer still verifies the entire event and rejects conflicts.
        original = {role: payload.get(role, '') for role in ('user', 'final')}
        if sources != original and memory.published_sources_match(event_id, original):
            sources = original
        return memory.retain(event_id,claims,sources,payload.get('occurred_at'))
    return {'status':'skipped'}


def rebuild_capture(memory,payload,notes):
    # Admission is committed before projections see the retained source.
    memory.governance(refresh=True)
    for subject in dict.fromkeys(n['subject'] for n in notes):
        label=subject.translate(str.maketrans({'/':'／','\\':'＼',':':'：'}))
        memory.page(label,subject,scope=payload.get('cwd'),refresh=True)
