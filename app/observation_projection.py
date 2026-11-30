"""One canonical source-derived observation document for publication and validation."""
import json
from uuid import uuid5,NAMESPACE_URL

def document(row):
    from memory_runtime import scope_key,concept_key
    latest=(row['current_evidence'] or row['history'])[-1]
    key=json.dumps([scope_key(row['scope']),concept_key(row['subject']),concept_key(row['predicate']),latest.get('version'),latest.get('applicability')],ensure_ascii=False)
    name=uuid5(NAMESPACE_URL,key).hex
    body=f'# {row["subject"]}：{row["predicate"]}\n\n当前：{row["current"]}\n\n## 历史和出处\n\n'
    body+='\n'.join(f'- [[{h["source"]}]] ({h["occurred_at"]})' for h in row['history'])
    meta={'title':row['subject']+'：'+row['predicate'],'type':'observation','scope':row['scope'],'status':row['status'],
        'proof_count':row['proof_count'],'managed_by':'engineering-memory','knowledge_kind':latest['kind'],'date':latest['occurred_at'],
        'version':latest.get('version'),'applicability':latest.get('applicability'),'review_after':latest.get('review_after'),'verified_at':latest.get('verified_at'),
        'valid_from':latest.get('valid_from'),'valid_until':latest.get('valid_until'),'subject':row['subject'],'predicate':row['predicate'],'value':row['current'],
        'source_event':'observation:'+name,'derived_from':list(dict.fromkeys(h['event_id'] for h in row['history']))[:32],'history_origin':'managed_memory_projection'}
    return name,meta,body

def valid(note,row):
    from knowledge_lifecycle import temporal
    name,meta,body=document(row)
    return (bool(row['current_evidence']) and temporal(meta)['usable_as_current'] and
        note['path']=='engineering/observations/'+name+'.md' and note['meta']==meta and note['content']==body)
