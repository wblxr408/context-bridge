"""One admission boundary for the existing main vault. Reviews are evidence, not metadata claims.

Raw Markdown remains authoritative evidence. A review only authorizes the exact document
version it inspected; no caller-supplied frontmatter can authorize itself.
"""
from contextlib import nullcontext
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import sqlite3
import threading
from urllib.parse import unquote, urlparse
from task_experience import exact_quote, require_outcome
from conclusions import after_revision, has_revision_narrative, live_proof

POLICY='knowledge-admission-v3'
_REVIEW_TABLE = '''CREATE TABLE IF NOT EXISTS admission_reviews(
 id INTEGER PRIMARY KEY,path TEXT,document TEXT,decision TEXT,scope TEXT,reason TEXT,evidence TEXT,reviewed_at TEXT)'''
_REVIEW_INDEX = 'CREATE INDEX IF NOT EXISTS admission_path ON admission_reviews(path,id)'
SCHEMA = f'{_REVIEW_TABLE};\n{_REVIEW_INDEX};'
_REVIEW_SCHEMA_LOCK = threading.Lock()

_DOCUMENT_ENCODER = json.JSONEncoder(ensure_ascii=False, sort_keys=True, default=str)
_ONE_OFF = re.compile(r'这次|本次|此次|这份|本份|这张|这版|临时(?!文件|目录|缓存|表)|暂时|仅限本轮|演示结束|结束后.*(?:还原|恢复)|下次.*再定|this time|for this (?!project\b)|temporary(?! files?| directory)|temporarily', re.I)
_DECISION = re.compile(r'决定|确定|统一采用|后续|今后|以后|长期|默认|必须|不得|we decided|from now on|by default', re.I)
_PREFERENCE = re.compile(r'以后|今后|从现在起|每次|始终|一律|请记住|长期偏好|默认|from now on|always|I prefer|by default', re.I)
_NEGATED = re.compile(r'这次|本次|仅此次|下次.*再定|不是.*长期|不要.*记住|this time|for this task|not.*preference', re.I)
_CONTINUING = re.compile(r'以后|今后|从现在起|始终|长期|每次|一律|所有项目|所有仓库|统一采用|全局默认|(?:本项目|此项目|该项目|这个项目).{0,32}(?:默认|必须|不得)|always|from now on|long.term|(?:in|for|across) (?:this|all) projects?\b', re.I)
_QUESTION = re.compile(r'[?？]|是否|是不是|要不要|会不会|能不能|还是|[吗么呢][。！\s]*$|^(?:should|could|would|can)\s', re.I)
_REQUEST = re.compile(r'^\s*(?:##?\s*My request:|我的(?:要求|请求)[：:]|</(?:document|attachment)>)', re.I)
_REFERENCE = re.compile(r'(?:以下|下面).*(?:文档|原文|示例|引用)|(?:文档|资料|原文|示例)如下|<(?:document|attachment)(?:\s|>)|^# Files mentioned', re.I)
_CONDITION = re.compile(r'但|但是|仅(?:当|限|在|适用)|只有|条件是|除非|except|however|only if', re.I)

def document(note):
    return _DOCUMENT_ENCODER.encode({'meta':note['meta'],'content':note['content']})


def _ensure_review_schema(db):
    with _REVIEW_SCHEMA_LOCK:
        if db.execute("""SELECT 1 FROM main.sqlite_schema WHERE type='index'
                         AND tbl_name='admission_reviews' AND name='admission_path'""").fetchone():
            return
        db.execute(_REVIEW_TABLE)
        db.execute(_REVIEW_INDEX)


def review(db,note,decision,scope,reason,evidence):
    if decision not in {'accepted','candidate','task_record','example','history','rejected','needs_review','reference'}:
        raise ValueError('Invalid admission decision')
    if not reason or not evidence:raise ValueError('Review reason and source evidence are required')
    if isinstance(evidence,dict):
        spans=evidence.get('current_spans',[])
        if any(not isinstance(s,str) or s not in note['content'] for s in spans):raise ValueError('Reviewed projection is not source-bound')
        if any(not isinstance(c.get('value'),str) or c['value'] not in note['content'] for c in evidence.get('claims',[])):
            raise ValueError('Reviewed claim must be an exact original span')
    if decision=='accepted' and (not scope or scope=='unknown'):raise ValueError('Accepted knowledge needs a scope')
    _ensure_review_schema(db)
    values=(note['path'],document(note),decision,scope or 'unknown',reason,json.dumps(evidence,ensure_ascii=False,default=str))
    prior=db.execute('SELECT document,decision,scope,reason,evidence FROM admission_reviews WHERE path=? ORDER BY id DESC LIMIT 1',(note['path'],)).fetchone()
    if prior and tuple(prior)==values[1:]:return False
    with nullcontext() if db.in_transaction else db:
        db.execute('INSERT INTO admission_reviews(path,document,decision,scope,reason,evidence,reviewed_at) VALUES(?,?,?,?,?,?,?)',
                   (*values,datetime.now(timezone.utc).isoformat()))
    return True

def attach(db,notes):
    # Read the latest *decision*, not any old accepted revision resurrected by a revert.
    paths=list(dict.fromkeys(n['path'] for n in notes));rows={}
    for start in range(0,len(paths),128):
        chunk=paths[start:start+128];placeholders=','.join('?' for _ in chunk)
        rows.update((r['path'],r) for r in db.execute(
            f'''SELECT path,id,document,decision,scope,reason,evidence FROM admission_reviews
                WHERE id IN (SELECT max(id) FROM admission_reviews WHERE path IN ({placeholders}) GROUP BY path)''',chunk))
    result=[]
    for note in notes:
        n=dict(note);r=rows.get(n['path'])
        # Nested metadata can change in place. A caller's digest is never proof.
        n.pop('_doc_sha', None)
        same=False
        if r is not None:
            doc=document(n)
            same=r['document']==doc
            n['_doc_sha']=sha256(doc.encode('utf-8')).hexdigest()
        proof=json.loads(r['evidence']) if same else []
        if same and r['decision']=='accepted':
            proof=live_proof(proof,n['content'])
        n['_admission']={'decision':r['decision'] if same else 'candidate',
            'reason':r['reason'] if same else 'Document changed after review' if r else 'No source-bound admission review',
            'review_id':r['id'] if r else None,'evidence':proof}
        n['_effective_meta']=proof.get('effective_metadata',{}) if isinstance(proof,dict) else {}
        if (same and isinstance(proof,dict) and proof.get('event_id') and
            proof.get('basis') in {'verified_reusable_result','clarified_failure'} and not proof.get('task_case')):
            n['_admission'].update(decision='candidate',reason='Historical automatic capture lacks terminal task evidence')
        if same:n['scope']=r['scope']
        result.append(n)
    return result

def current_content(note):
    proof=note.get('_admission',{}).get('evidence',{})
    spans=proof.get('current_spans') if isinstance(proof,dict) else None
    if spans is None:return note['content']
    if not spans or any(not isinstance(s,str) or s not in note['content'] for s in spans):return ''
    return '\n\n'.join(spans)

def scope_from_uri(value: str) -> str:
    """Decode local file roots once. Never discard a remote authority as a drive prefix."""
    if not isinstance(value, str) or any(ord(ch) < 32 for ch in value):
        raise ValueError("Invalid workspace scope")
    text = value.strip()
    if not text.casefold().startswith("file:"):
        return text
    parsed = urlparse(text)
    if parsed.netloc.casefold() not in ("", "localhost") or "?" in text or "#" in text:
        raise ValueError("Expected a local file URI without query or fragment")
    path = unquote(parsed.path, errors="strict").replace("\\", "/")
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("Expected an absolute local path")
    return path[1:] if re.match(r"^/[a-zA-Z]:", path) else path


def canonical_scope(value):
    """Normalize workspace identities without resolving paths on the server's filesystem."""
    try:
        path = scope_from_uri(str(value or "")).replace("\\", "/").casefold()
    except ValueError:
        return "unknown"
    if not path or path.startswith("//") or any(ord(c) < 32 or c in "*?" for c in path):
        return "unknown"
    drive = bool(re.match(r"^[a-z]:", path))
    if drive and path[2:3] != "/":
        return "unknown"
    if not drive and not path.startswith("/"):
        # Bare names and reviewed project identities are logical scopes, not relative paths.
        if "/" in path.rstrip("/") and not path.startswith("project:"):
            return "unknown"
    parts = [part for part in path.split("/") if part and part != "."]
    if not parts or ".." in parts or (drive and any(p.endswith((" ", ".")) for p in parts)):
        return "unknown"
    normalized = ("/" if path.startswith("/") else "") + "/".join(parts)
    if drive and len(parts) == 1:
        return normalized + "/"
    return "unknown" if normalized in {"unknown", "unspecified", "none"} else normalized

class TaskOnly(ValueError):
    """Valid source material that does not warrant a long-term write."""


def continuing_declaration(unit):
    # A default in a deliverable or a question is not a standing instruction.
    return bool(_CONTINUING.search(unit) and not _ONE_OFF.search(unit) and not _QUESTION.search(unit))


def require_reusable_lesson(note):
    """Check only the retained paragraph, never the model's own rationale."""
    if note['durability'] not in {'verified_reusable_result', 'clarified_failure'}:
        return
    text = note['value']
    if note['durability_quote'] != text:
        raise ValueError('Technical applicability must be bound to the retained paragraph')
    if not reusable_evidence(text):
        raise TaskOnly('No self-contained trigger, cause, intervention and observed result')


# A lower bound on evidence, not proof of the technical claim. The semantic
# judge still checks whether forgetting this would change a future action.
_LESSON_SIGNALS = tuple(re.compile(pattern, re.I) for pattern in (
    r'每当|再次|重复|复现|重试|并发|遇到|只要|如果|条件下|以后|今后|\b(?:whenever|if|under|reproduc\w*|retries|retry|repeated\w*|concurrent\w*)\b',
    r'根因|原因是|由于|导致|引发|造成|因为|root cause|because|caused by|due to|results? in',
    r'改为|改用|修复|解决|回退|避免|必须|需要|应当|才能|替换|禁止|修正|\b(?:fix\w*|resolv\w*|use|using|avoid|must|require\w*|instead|replac\w*|workaround)\b',
    r'复测|实测|验证|回归|重现|复现|对照|仍然失败|不再|observed|reproduc\w*|verified|validated|tested|passed|failed|regression',
))


def reusable_evidence(text):
    return (12 <= len(text) <= 1800 and not _ONE_OFF.search(text)
            and all(pattern.search(text) for pattern in _LESSON_SIGNALS))


def durable_note(note,payload):
    """Conservative extractive gate. Does not pretend regex proves free-text entailment."""
    evidence=note['evidence'];value=note.get('value')
    if not value or not any(value == q['quote'] for q in evidence):
        raise ValueError('Current observation value must be an exact evidence span; summaries remain candidates')
    basis=note.get('durability');quote=note.get('durability_quote','')
    for item in evidence:
        exact_quote(payload.get(item.get('source')),item.get('quote'))
    if basis in {'verified_reusable_result','clarified_failure'}:
        outcome=require_outcome(payload.get('task_case'))
        if basis=='clarified_failure' and outcome!='failure':
            raise ValueError('A failure lesson requires a failed task')
    if basis not in {'explicit_future_preference','verified_reusable_result','consequential_decision','clarified_failure'}:
        raise ValueError('Missing durable event basis')
    if not quote or not any(quote in q['quote'] for q in evidence):raise ValueError('Durability evidence missing')
    if basis=='explicit_future_preference' and note['kind']!='preference':
        raise ValueError('Only explicit preferences may use preference evidence')
    if _ONE_OFF.search(quote) or _ONE_OFF.search(value):
        raise TaskOnly('One-off event is task history')
    if basis in {'consequential_decision','explicit_future_preference'} and not continuing_declaration(quote):
        raise TaskOnly('No continuing user declaration')
    if basis in {'consequential_decision','explicit_future_preference'} and not any(
            q['source']=='user' and value == q['quote'] for q in evidence):
        raise ValueError('Accepted choice needs direct decision-maker evidence')
    if basis=='consequential_decision' and (note['kind']!='decision' or not _DECISION.search(quote)):
        raise ValueError('A requested action alone does not establish a durable decision')
    if basis in {'consequential_decision','explicit_future_preference'}:
        units=user_units(payload.get('user',''),include_revisions=True)
        if value in units and value not in after_revision(units):
            raise TaskOnly('A later revision requires a new independent declaration')
    if basis=='consequential_decision' and (quote!=value or quote not in user_units(payload.get('user',''))):
        raise ValueError('Decision authority needs a complete independent user declaration')
    if note['kind']=='preference':
        if basis!='explicit_future_preference' or quote not in payload.get('user',''):
            raise ValueError('Long-term preference requires direct user evidence')
        user=payload.get('user','').strip()
        if quote!=value or quote not in user_units(user):
            raise ValueError('Embedded/quoted instructions are reference data; preference needs a standalone user declaration')
        if not _PREFERENCE.search(quote):
            raise ValueError('Preference authority cannot be inferred from a quoted document or reported speech')
        # This rejects known one-off/negated spans; exact extraction prevents a
        # generated universal statement replacing the quoted limited statement.
        if _NEGATED.search(quote):
            raise ValueError('One-off or negated preference is task history')
    if has_revision_narrative(value):
        raise TaskOnly('Keep an independent final conclusion, not a revision narrative')
    return note

def user_units(user, *, include_revisions=False):
    """Whole independent paragraphs; retain negation/conditions and skip quoted data."""
    units=[];fenced=False;buffer=[];reference=False
    for line in user.splitlines()+['']:
        if _REQUEST.search(line):reference=False;buffer=[];continue
        if _REFERENCE.search(line):reference=True;buffer=[]
        if reference:continue
        if line.lstrip().startswith(('```','~~~')):
            fenced=not fenced;buffer=[];continue
        if fenced:continue
        if not line.strip():
            unit='\n'.join(buffer).strip();buffer=[]
            if unit and len(unit)<=1800 and not any(marker in unit for marker in ('<attachment','<document','> ','# Files mentioned','“','”','文档写','文档要求','示例：','manual says')):
                if units and _CONDITION.match(unit):
                    prior=units.pop();combined=prior+'\n\n'+unit
                    if len(combined)<=1800:units.append(combined)
                else:units.append(unit)
        else:buffer.append(line)
    return units if include_revisions else after_revision(units)

def preference_scope(quote,cwd):
    limited=re.search(r'仅|只(?:在|限|适用)|本项目|(?:不要|不应|无需|不是|并非|不能|不得).{0,12}(?:所有项目|全局)|除.{0,40}外|不包括|不适用|not.*all projects|only|except',quote,re.I)
    global_declaration=re.search(r'所有项目(?:中)?(?:都|一律|默认|均)|全局(?:默认|统一)|(?:for|across|in) all projects',quote,re.I)
    return 'global' if global_declaration and not limited else cwd or 'unknown'

def finalize_capture(config,home,event_id,payload,notes,files,retained=None):
    """Only called after the existing listener validates an owned completed-turn job.

    These internal records are not exposed by the runtime tool method allowlist.
    Hypotheses remain experimental reference even when worth preserving.
    """
    from pathlib import Path
    from memory_runtime import parse_note
    vault=Path(config['vault']).resolve()
    db=sqlite3.connect(Path(home)/'state.sqlite',timeout=15);db.row_factory=sqlite3.Row
    try:
        for item,note in zip(files,notes):
            durable_note(note,payload)
            original=parse_note(Path(item['path']),vault)
            scope=payload.get('cwd') or 'unknown'
            if note['kind']=='preference':scope=preference_scope(note['durability_quote'],scope)
            accepted=original['status'] in {'accepted','verified'}
            review(db,original,'accepted' if accepted else 'candidate',scope,
                'Existing listener: exact evidence span and durable event; technical efficacy not inferred from assistant prose',
                {'event_id':event_id,'source':payload.get('source'),'offset':payload.get('offset'),
                 'basis':note['durability'],'task_case':payload.get('task_case'),'quotes':note['evidence'],'claims':[{'subject':note['subject'],'predicate':note['predicate'],'value':note['value']}],
                 'current_spans':[note['value']]})
            from task_experience import retain_claim
            with db:
                retain_claim(db,payload.get('_event',{}).get('id') or event_id,note,original['permalink'])
        if retained and retained.get('source'):
            original=parse_note(Path(retained['source']),vault)
            eligible=all(n['kind']=='preference' for n in notes)
            fact_scope=payload.get('cwd') or 'unknown'
            if eligible and all(preference_scope(n['durability_quote'],fact_scope)=='global' for n in notes):fact_scope='global'
            review(db,original,'accepted' if eligible else 'candidate',fact_scope,
                'Listener-owned extractive observation; source event preserved',{'event_id':event_id,'source':payload.get('source'),'notes':notes,
                    'current_spans':list(dict.fromkeys(n['value'] for n in notes))})
    finally:db.close()
