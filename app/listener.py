"""Local Codex/Claude transcript listener; native notifications plus reconciliation."""
from __future__ import annotations
import argparse
from collections import OrderedDict
from contextlib import closing
from copy import copy
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
from datetime import datetime
from memory_runtime import MemoryRuntime, runtime_from_config
from memory_integration import capture_claims
from canonical import canonical_path
from capture_sanitizer import sanitize_capture, clean_text, require_safe_identity
from event_identity import SCHEMA as SOURCE_EVENT_SCHEMA, source_identity, admit_event, identity_status, workspace_key
from native_event_stream import SCHEMA as NATIVE_EVENT_SCHEMA, capture_record, list_events, read_event_range, native_timeline, reindex_timeline
from native_event_stream import is_final_message
from capture_policy import SCHEMA as CAPTURE_SCHEMA, claim_owner, delegate_hook, capture_status
from learning_origin import POLICY as ORIGIN_POLICY, project_candidate
from capture_rules import learning_row
import ingest_delivery
import stream_cursor

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE/'vendor'))
DEFAULT_HOME = Path.home() / '.codex/services/engineering-memory'
SIGNAL = re.compile(r'root cause|fixed|verified|regression|workaround|decision|prefer|always|never|lesson|because|failed|passed|根因|修复|验证|踩坑|经验|教训|决定|约定|以后|始终|不要|失败|通过|原因|采用|回退', re.I)
SENSITIVE = re.compile(r'(?i)(?:\b(?:sk-|ghp_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._-]{12,}|(?:api[_-]?key|password|secret|access[_-]?token|refresh[_-]?token)\s*[:=]\s*["\']?[^\s"\',;]{6,})')


def clean(text, limit=4000):
    return clean_text(str(text),limit)


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def atomic_json(path, value):
    path = Path(path)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)


def content_text(content):
    if isinstance(content, str):
        return content
    return '\n'.join(b.get('text', '') for b in (content or [])
                     if isinstance(b, dict) and b.get('type') in ('text', 'input_text', 'output_text'))


def meaningful(user, final):
    from admission import continuing_declaration, reusable_evidence
    text = user + '\n' + final
    explicit = len(user.strip()) >= 12 and bool(re.search(r'以后|今后|始终|约定|偏好|记住|from now on|always|prefer',user,re.I))
    return (explicit or (len(text.strip()) >= 100 and bool(SIGNAL.search(text)))
            or continuing_declaration(user) or reusable_evidence(user) or reusable_evidence(final))


def _end_turn(context):
    for key in ('user','final','turn_id','_native_user_flags','_raw_user_event'):
        context.pop(key,None)


def reduce_record(kind, row, context):
    """Returns at most one completed-turn candidate. Never reads reasoning blocks."""
    candidate = None
    if kind == 'codex':
        p = row.get('payload', {})
        incoming=p.get('turn_id') or row.get('turn_id')
        if row.get('type')=='session_meta' or (incoming and context.get('turn_id') and str(incoming)!=context['turn_id']):
            _end_turn(context)
            context.pop('task_id',None)
        if row.get('type')=='event_msg' and p.get('type') in {'task_aborted','turn_aborted','session_end'}:
            _end_turn(context)
            context.pop('task_id',None)
            return None
        if row.get('type') in {'turn_context','event_msg'} and p.get('task_id'):
            context['task_id']=p['task_id']
        if row.get('type') == 'session_meta':
            context['cwd'] = clean(p.get('cwd', ''), 500)
            context['session'] = str(p.get('id', p.get('session_id', '')))
        if row.get('type')=='turn_context' and p.get('cwd'):
            context['cwd']=clean(p['cwd'],500)
        if incoming:context['turn_id']=str(incoming)
        if row.get('type') == 'response_item' and p.get('type') == 'message':
            role = p.get('role')
            text = content_text(p.get('content'))
            if role == 'user':
                context['user'] = clean(text, None)
                context['_native_user_flags'] = {'is_meta':bool(p.get('isMeta') or row.get('isMeta')), 'is_compact_summary':bool(p.get('isCompactSummary') or row.get('isCompactSummary'))}
            if role == 'assistant' and is_final_message(p):
                context['final'] = clean(text, None)
        if row.get('type') == 'event_msg' and p.get('type') in ('task_complete', 'turn_complete','task_failed'):
            final = clean(p.get('last_agent_message') or context.get('final', ''), None)
            candidate = {'user': context.get('user', ''), 'final': final,
                         'cwd': context.get('cwd', ''), 'marker': str(p.get('turn_id') or row.get('turn_id') or context.get('turn_id',''))}
            context.pop('final', None)
    elif kind == 'claude':
        if row.get('task_id'):
            context['task_id']=row['task_id']
        if row.get('isSidechain'):
            return None
        message = row.get('message', {})
        if not isinstance(message, dict):
            return None
        context['cwd'] = clean(row.get('cwd', context.get('cwd', '')), 500)
        context['session'] = str(row.get('sessionId',context.get('session','')))
        if row.get('type') == 'user':
            text = content_text(message.get('content'))
            if text:
                context.pop('last_task_candidate',None)
                context['user'] = clean(text, None)
                context['_native_user_flags'] = {'is_meta':bool(row.get('isMeta')), 'is_compact_summary':bool(row.get('isCompactSummary'))}
        if row.get('type') == 'assistant':
            text = content_text(message.get('content'))
            mid = message.get('id') or row.get('uuid') or ''
            if context.get('message_id') != mid:
                context['parts'] = []
                context['message_id'] = mid
            if text and text not in context.get('parts', []):
                context.setdefault('parts', []).append(clean(text, None))
            if message.get('stop_reason') in ('end_turn', 'stop_sequence'):
                candidate = {'user': context.get('user', ''),
                             'final': clean('\n'.join(context.get('parts', [])), None),
                             'cwd': context.get('cwd', ''), 'marker': str(mid)}
                context['parts'] = []
        if row.get('type')=='result' and context.get('last_task_candidate'):
            candidate=dict(context.pop('last_task_candidate'))
            if row.get('task_id') and candidate.get('_task_id') and row['task_id']!=candidate['_task_id']:return None
            context['task_id']=row.get('task_id') or context.get('task_id') or candidate['marker']
            candidate.pop('_task_id',None)
    if candidate:
        from task_experience import terminal_case
        candidate["task_case"]=terminal_case(row,context,candidate["marker"])
        for field in ('_native_user_flags','_raw_user_event'):
            if field in context:candidate[field]=context[field]
        if kind=='claude' and row.get('type')=='assistant':
            context['last_task_candidate']={**candidate,'_task_id':context.get('task_id')}
        _end_turn(context)
        if kind=='codex' or row.get('type')=='result':context.pop('task_id',None)
    return candidate


class Store:
    def __init__(self, home):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.home / 'state.sqlite', timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
        PRAGMA journal_mode=WAL;
        PRAGMA temp_store=MEMORY;
        PRAGMA cache_size=-16000;
        CREATE TABLE IF NOT EXISTS cursors(path TEXT PRIMARY KEY, offset INTEGER, context TEXT);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, source TEXT, payload TEXT,
          state TEXT, created REAL, available REAL, attempts INTEGER DEFAULT 0,
          result TEXT, error TEXT, files TEXT);
        CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY, started REAL, tokens INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
        ''')
        self.db.commit()
        self.db.executescript(SOURCE_EVENT_SCHEMA)
        self.db.executescript(NATIVE_EVENT_SCHEMA)
        self.db.executescript(CAPTURE_SCHEMA)
        self.db.executescript(ingest_delivery.SCHEMA)
        self.db.executescript(stream_cursor.SCHEMA)
        from capture_batches import SCHEMA as BATCH_SCHEMA
        self.db.executescript(BATCH_SCHEMA)
        from closure_progress import PROGRESS_INDEXES
        self.db.executescript(PROGRESS_INDEXES)
        self.db.execute('CREATE TABLE IF NOT EXISTS memory_turn_feedback(job TEXT PRIMARY KEY, client TEXT, session TEXT, at REAL, queued REAL)')

    @staticmethod
    def event_workspace(value):
        if not value:
            return ''
        try:
            return workspace_key(canonical_path(value))
        except OSError:
            return workspace_key(os.path.normpath(value))

    def ingest(self,path,kind,baseline=False,history=False,stats=None,*,line_bytes=8*1024*1024):
        return stream_cursor.ingest(self,canonical_path(path),kind,baseline=baseline,history=history,stats=stats,line_bytes=line_bytes)

    def ingest_rotated(self,source,destination,kind):
        logical=canonical_path(Path(source).parent)/Path(source).name
        return stream_cursor.ingest(self,canonical_path(destination),kind,logical_path=logical,rotated=True)

    def stream_status(self,**options):return stream_cursor.status(self,**options)
    def submit_deliveries(self,items):return ingest_delivery.submit(self,items)
    def drain_deliveries(self,**options):return ingest_delivery.drain(self,**options)
    def resolve_deliveries(self,ids,reason):return ingest_delivery.resolve(self,ids,reason)
    def import_sources(self,workspace,**options):
        from history_import import import_sources
        return import_sources(self,workspace,**options)
    def review_imports(self,workspace,ids,decision,reason):
        from history_import import review_imports
        return review_imports(self,workspace,ids,decision,reason)
    def queue_status(self,workspace=None,**options):return ingest_delivery.status(self,workspace,**options)
    def cancel_jobs(self,ids,reason):return ingest_delivery.cancel(self,ids,reason)

    def _deliver_import(self,item):
        from history_import import enqueue
        return enqueue(self,item['source'],item['workspace'],item['event_key'],item['content'],item.get('occurred_at'),item['kind'])

    def _ingest_record(self,kind,record,context,key,start,end,generation,history,stats):
        outcomes=capture_record(self.db,kind,record,context,key,start,end,generation,self.event_workspace)
        if stats is not None:stats['raw_events']=stats.get('raw_events',0)+outcomes.count('inserted')
        c=reduce_record(kind,learning_row(kind,record,context),context)
        if not c or not c['final']:return 0
        if kind=='claude' and record.get('type')=='result':
            # Receipts close an existing message. Even without session/workspace
            # coordinates they must not acquire a second source-position identity.
            binding=c.pop('_binding',None)
            if binding:
                if binding['session']==context.get('session') and binding.get('job'):
                    from task_experience import bind_terminal_outcome
                    bind_terminal_outcome(self.db,binding['event'],binding['job'],c['task_case'])
                return 0
            if not (c.get('cwd') and c.get('marker') and context.get('session')):return 0
        since=self.db.execute("SELECT value FROM meta WHERE key='since'").fetchone()
        if since and not history and record.get('timestamp'):
            try:
                if datetime.fromisoformat(record['timestamp'].replace('Z','+00:00')).timestamp()<float(since[0]):return 0
            except (ValueError,TypeError):pass
        c.update(kind=kind,source=key,offset=start,occurred_at=record.get('timestamp') or datetime.now().astimezone().isoformat())
        require_safe_identity(context.get('session') or Path(key).stem);require_safe_identity(c['marker'])
        processed=sanitize_capture(c,'memory');c=processed.value;c['_capture']=processed.provenance()
        legacy_id=digest(kind+(context.get('session') or Path(key).stem)+c['marker']+c['final'])
        event=source_identity(kind+'/completed-turn',self.event_workspace(c.get('cwd')),context.get('session',''),c['marker'],key,start,generation)
        event['workspace_resolution']='canonical_or_declared_if_unavailable' if c.get('cwd') else 'missing_workspace'
        owner=claim_owner(self.db,event['coordinates']['workspace'],kind,context.get('session',''))
        learning=project_candidate(c,event['id']);c.update(_origin=learning['_origin'],producer='existing_jsonl_listener',capture_owner=owner)
        state='queued' if learning['_origin']['eligible_for_learning'] and meaningful(learning['user'],learning['final']) else 'filtered'
        admitted=admit_event(self.db,event,c,key,legacy_ids=(legacy_id,),state=state,available=time.time()+30,normalize_workspace=self.event_workspace)
        if admitted['outcome'] in {'inserted','duplicate'} and learning['_origin']['eligible_for_learning']:
            if not history and admitted["outcome"]=="inserted":
                from knowledge_feedback import stage_turn
                stage_turn(self.db,admitted["job_id"],kind,context.get("session"),learning)
            from task_experience import retain_turn
            retain_turn(self.db,kind,context.get('session'),event['id'],learning)
            if kind=='claude' and record.get('type')=='assistant':
                context['last_task_candidate']['_binding']={'session':context.get('session'),'event':event['id'],'job':admitted['job_id']}
            if kind=='claude' and record.get('type')=='result' and admitted['outcome']=='duplicate':
                from task_experience import bind_terminal_outcome
                bind_terminal_outcome(self.db,event['id'],admitted['job_id'],learning['task_case'])
        inserted=int(admitted['outcome']=='inserted')
        if stats is not None:
            name=state if inserted else admitted['outcome'];stats[name]=stats.get(name,0)+1
        return inserted

    def backfill(self,path,kind,stats=None):
        """Explicit replay uses a separate cursor and the same event identities and queue."""
        return self.ingest(path,kind,history=True,stats=stats)

    def retry_jobs(self,identities,reason):
        """Explicitly retry selected failures; retain their audit and quota charges."""
        identities=list(dict.fromkeys(identities))
        if not identities or not isinstance(reason,str) or not reason.strip():
            raise ValueError('Recovery requires selected event IDs and a reason')
        count=0
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            rows=[self.db.execute('SELECT * FROM jobs WHERE id=?',(identity,)).fetchone() for identity in identities]
            if any(row is None for row in rows):raise ValueError('Recovery selection contains an unknown event')
            self.db.execute('CREATE TABLE IF NOT EXISTS job_recoveries(id INTEGER PRIMARY KEY,job_id TEXT,prior_state TEXT,prior_attempts INTEGER,prior_error TEXT,recovered_at REAL,reason TEXT)')
            for row in rows:
                if row['state'] not in {'failed','verification_failed'}:continue
                self.db.execute('INSERT INTO job_recoveries(job_id,prior_state,prior_attempts,prior_error,recovered_at,reason) VALUES(?,?,?,?,?,?)',
                    (row['id'],row['state'],row['attempts'],row['error'],time.time(),clean(reason,1000)))
                state='awaiting_index' if row['state']=='verification_failed' else ('ready_to_save' if row['result'] else 'queued')
                self.db.execute('UPDATE jobs SET state=?,attempts=0,available=?,error=NULL WHERE id=?',(state,time.time(),row['id']))
                count+=1
        return count


def resolve_codex(config=None):
    configured=(config or {}).get('codex_executable')
    if configured:return str(configured)
    desktop=Path.home()/'AppData/Local/OpenAI/Codex/bin'
    candidates=sorted(desktop.glob('*/codex.exe'),key=lambda p:p.stat().st_mtime,reverse=True)
    if candidates:return str(candidates[0])
    base = Path.home() / 'AppData/Roaming/npm/node_modules/@openai'
    paths = list(base.rglob('codex.exe'))
    if not paths:
        raise RuntimeError('Installed Codex CLI executable not found')
    return str(paths[0])


def judge(config, home, payload, existing, schema=None, instructions=None, *, contract=None, routing=None):
    if routing is not None:
        from capture_batches import ROUTING_KEYS
        if not isinstance(routing,dict) or set(routing)-ROUTING_KEYS:
            raise ValueError('NO_INFERENCE: invalid frozen model routing')
        config={**config,**routing}
    if isinstance(payload,dict) and 'batch' in payload:
        schema=HERE/'judge-batch-schema.json';instructions=HERE/'judge-batch-instructions.txt'
    if config.get('model_backend','codex')=='otari':
        from otari_gateway import judge as gateway_judge
        return gateway_judge(config,payload,existing,schema or HERE/'judge-schema.json',
                             instructions or HERE/'judge-instructions.txt',contract=contract)
    if config.get('model_backend','codex')!='codex':
        raise ValueError('Unknown memory model backend')
    dispatch={'started':False}
    try:
        if contract is not None:
            from tempfile import TemporaryDirectory
            run=Path(home)/'judge';run.mkdir(parents=True,exist_ok=True)
            with TemporaryDirectory(prefix='contract-',dir=run) as temporary:
                schema=Path(temporary)/'schema.json';instructions=Path(temporary)/'instructions.txt'
                schema.write_text(json.dumps(contract['schema'],ensure_ascii=False),encoding='utf-8')
                instructions.write_text(contract['instructions'],encoding='utf-8')
                return _judge(config,home,payload,existing,schema,instructions,dispatch)
        return _judge(config,home,payload,existing,schema,instructions,dispatch)
    except Exception as exc:
        if not dispatch['started']:raise RuntimeError('NO_INFERENCE: classifier preparation/dispatch failed: '+str(exc)) from exc
        raise


def _judge(config, home, payload, existing, schema, instructions, dispatch):
    run = Path(home) / 'judge'
    run.mkdir(exist_ok=True)
    result_file = run / 'result.json'
    result_file.unlink(missing_ok=True)
    model = config.get('model')
    if not model:
        model = tomllib.loads((Path.home()/'.codex/config.toml').read_text(encoding='utf-8-sig')).get('model')
    cmd = [resolve_codex(config), 'exec', '--ignore-user-config', '--ephemeral', '--skip-git-repo-check',
           '--sandbox', 'read-only', '--json', '--color', 'never', '-C', str(run),
           '--output-schema', str(schema or HERE/'judge-schema.json'), '-o', str(result_file),
           '-c', 'project_doc_max_bytes=1', '-c', 'model_reasoning_effort="low"',
           '-c', 'model_instructions_file='+json.dumps(str(instructions or HERE/'judge-instructions.txt'))]
    if model:
        cmd += ['-m', model]
    for f in ['plugins','hooks','apps','shell_tool','unified_exec','multi_agent','browser_use',
              'computer_use','image_generation','workspace_dependencies','skill_search','code_mode',
              'code_mode_host','goals','request_permissions_tool']:
        cmd += ['--disable', f]
    skills = []
    for root in (Path.home()/'.codex/skills', Path.home()/'.agents/skills'):
        for p in root.rglob('SKILL.md'):
            skills.append('{path='+json.dumps(str(p))+',enabled=false}')
    cmd += ['-c', 'skills.config=['+','.join(skills)+']', '-']
    data = json.dumps({'event': payload, 'existing_notes': existing}, ensure_ascii=False)
    input_file=run/'input.json'
    input_file.write_text(data,encoding='utf-8')
    stdout_file=run/'last-events.jsonl';stderr_file=run/'last-stderr.txt'
    environment=os.environ.copy()
    if config.get('codex_runtime_home'):environment['CODEX_HOME']=str(config['codex_runtime_home'])
    with input_file.open('rb') as stream, stdout_file.open('wb') as stdout, stderr_file.open('wb') as stderr:
        p = subprocess.Popen(cmd, stdin=stream, stdout=stdout, stderr=stderr,
                             env=environment,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        dispatch['started']=True
    try:
        p.wait(timeout=config['judge_timeout_seconds'])
    except subprocess.TimeoutExpired:
        try:
            subprocess.run(['taskkill','/PID',str(p.pid),'/T','/F'],capture_output=True,timeout=10)
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
        out,err=stdout_file.read_bytes(),stderr_file.read_bytes()
        raise TimeoutError('Judge timed out: '+clean((err+out).decode('utf-8',errors='replace')[-800:],800))
    finally:
        input_file.unlink(missing_ok=True)
    out,err=stdout_file.read_bytes(),stderr_file.read_bytes()
    if p.returncode or not result_file.exists():
        message=clean((err+out).decode('utf-8', errors='replace')[-1500:],1500)
        if 'model_not_found' in message or 'not supported when using Codex with a ChatGPT account' in message:
            message='NO_INFERENCE: '+message
        raise RuntimeError(message)
    usage = {}
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get('type') == 'turn.completed':
            usage = event.get('usage', {})
        if event.get('type') == 'item.completed':
            item=event.get('item',{})
            if item.get('type')=='error':
                logging.warning('Classifier diagnostic: %s',clean(item.get('message',''),500))
            elif item.get('type') not in ('agent_message','reasoning'):
                raise RuntimeError('Judge attempted an unexpected tool operation: '+str(item.get('type')))
    result = json.loads(result_file.read_text(encoding='utf-8'))
    atomic_json(run/'last-usage.json', usage)
    return result, usage


def existing_notes(vault, payload, runtime=None):
    owned = runtime is None
    if owned:
        # In-memory lifecycle cache for direct calls; persistent service reuses its own state DB.
        runtime = MemoryRuntime(vault, ':memory:', use_models=False)
    try:
        query = (payload.get('user', '')[-2400:] + '\n' + payload.get('final', '')[-2400:]).strip()
        if not query:
            return []
        result = runtime.recall(query, scope=payload.get('cwd'), limit=6)
        return [{'path':r['path'], 'excerpt':r['excerpt'], 'status':r['status'],
                 'permalink':r['permalink'], 'date':r['date']} for r in result['results']]
    finally:
        if owned:
            runtime.close()


def validate_notes(result, payload, existing):
    if not isinstance(result,dict) or not isinstance(result.get('notes'),list) or len(result['notes']) > 3:
        raise ValueError('Invalid judge response')
    approved=[]
    for note in result['notes']:
        if note.get('kind') not in ('pitfall','decision','preference','pattern'):
            raise ValueError('Invalid kind')
        for field,limit in [('title',120),('scope',600),('lesson',1800),('limitations',600)]:
            if not isinstance(note.get(field),str) or not note[field].strip() or len(note[field])>limit:
                raise ValueError('Invalid '+field)
        for field in ('subject','predicate','value'):
            if field in note and (not isinstance(note[field],str) or not note[field].strip() or len(note[field])>1800):
                raise ValueError('Invalid observation '+field)
        quotes=note.get('evidence',[])
        if not 1 <= len(quotes) <= 3:
            raise ValueError('Missing evidence')
        for q in quotes:
            if q.get('source') not in ('user','final') or not 12<=len(q.get('quote',''))<=1800 or q['quote'] not in payload[q['source']]:
                raise ValueError('Evidence quote not present in source')
        if note['kind']=='preference' and not any(q['source']=='user' for q in quotes):
            raise ValueError('Preference must have explicit user evidence')
        target=note.get('related_path','')
        if target and target not in {x['path'] for x in existing}:
            raise ValueError('Unknown related note')
        if SENSITIVE.search(json.dumps(note,ensure_ascii=False)):
            raise ValueError('Sensitive-looking value rejected')
        from admission import TaskOnly, durable_note, has_revision_narrative, require_reusable_lesson
        durable_note(note,payload)
        require_reusable_lesson(note)
        # These fields also become retrieval keys or fact qualifiers. Removing
        # one could change applicability, so decline the item if it is mixed.
        if any(has_revision_narrative(note.get(field, '')) for field in
               ('title', 'subject', 'predicate', 'scope', 'limitations')):
            raise TaskOnly('Capture fields contain revision history')
        # All submitted evidence has been checked above. Only the independent
        # original paragraph belongs in a retained claim or its source list.
        approved.append({**note, 'lesson': note['value'],
                         'evidence': [q for q in quotes if q['quote'] == note['value']]})
    return approved


def publication_judgment(result, payload, existing):
    """Drop task-only siblings without hiding invalid sources or retrying a paid batch."""
    from admission import TaskOnly
    try:
        kept = validate_notes(result, payload, existing)
    except TaskOnly:
        kept = []
        for note in result['notes']:
            try:
                kept.extend(validate_notes({'notes': [note]}, payload, existing))
            except TaskOnly:
                continue
    if kept == result['notes']:
        return result
    filtered = {**result, 'notes': kept}
    if not kept and result.get('reason') not in {'deferred_output_budget', 'deferred_input_window', 'deferred_review'}:
        filtered['reason'] = 'no_durable_evidence'
    return filtered


def save_notes(config, jid, payload, notes):
    from capture_publication import save
    return save(config,jid,payload,notes)


def verify_files(config, files, session=None, *, deadline=None):
    from resource_client import rpc
    from deferred_writes import result_value,document
    from memory_runtime import parse_note
    for file in files:
        expected=parse_note(Path(file['path']),Path(config['vault']))
        message={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'bm_read','arguments':{
            'identifier':file['permalink'],'project':'main','include_frontmatter':True,'output_format':'json'}}}
        timeout = 120 if deadline is None else deadline - time.monotonic()
        if timeout <= 0:
            raise RuntimeError('NOT_FOUND: initial index visibility window expired')
        response=rpc(Path(config.get('service_home') or DEFAULT_HOME),message,timeout=timeout,session=session)
        value=result_value(response)
        if isinstance(value, dict) and not isinstance(value.get('content'), str) and (
                value.get('code') == 'NOT_FOUND' or value.get('error') == 'NOT_FOUND'):
            raise RuntimeError('NOT_FOUND: native capture is not indexed')
        if not isinstance(value,dict) or not isinstance(value.get('content'),str):raise RuntimeError('Native readback returned no source body')
        actual=document(value['content'])['body'].replace('\r\n','\n').strip()
        wanted=file.get('expected_body',expected['content']).replace('\r\n','\n').strip()
        if value.get('permalink')!=file['permalink'] or actual!=wanted:raise RuntimeError('Native indexed source does not match the full saved capture')
        metadata=value.get('frontmatter')
        if isinstance(metadata,dict) and metadata.get('source_event')!=file.get('expected_event',expected['meta'].get('source_event')):
            raise RuntimeError('Native indexed event identity differs from the saved capture')


class _IdleDeferred(Exception):
    """Cooperatively cancel an idle page and roll back its transaction."""


class Service:
    def __init__(self, home, config):
        self.home=Path(home)
        config['service_home']=str(self.home)
        self.config=config; self.store=Store(home)
        if config.get('resource_manager',{}).get('enabled'):
            # Transcript ingestion shares the WAL, never the foreground
            # reader's page cache. A history scan must not pin 16 MiB here.
            self.store.db.execute('PRAGMA cache_size=-4096')
        self.lock=threading.Lock(); self.events=set(); self.moves=[]; self.wake=threading.Event()
        self.stop=threading.Event(); self.observer=None
        self.memory = runtime_from_config(config, home)
        self.catalog=None;self.catalog_gap=False
        from archive_classification import ArchiveIndex
        self.archive_index=ArchiveIndex(self.home)
        self._archive_vectors={}
        self.catalog_notification_limit=max(1,min(4096,int(config.get('catalog_notification_limit',4096))))
        self._pending_streams=OrderedDict()
        self._last_idle_precompute=0.0
        self._idle_failures = 0
        self._idle_retry_at = 0.0
        self._readback_due = None
        self._governance_worker = None
        self._governance_cancel = threading.Event()
        self._governance_due = False
        self.store.stream_progress=self._stream_progress

    def _release_idle_memory(self):
        """Release bulk scan pages after publication, keeping the online readers hot."""
        def release(db):
            if db.in_transaction:
                return
            try:
                db.execute('PRAGMA shrink_memory')
            except sqlite3.OperationalError as exc:
                logging.debug('Page reclamation deferred: %s', exc)

        release(self.store.db)
        owner = self.catalog
        if owner is None or owner is self.memory or not owner.lock.acquire(blocking=False):
            return
        try:
            if not owner.db.in_transaction:
                # Only this maintenance runtime owns the full-vault scan.
                # The attached broker readers have independent LRU caches.
                release(owner.db)
                if owner.catalog.cache_bytes > 2 * 1024 * 1024:
                    owner.catalog.cache.clear()
                    owner.catalog.cache_bytes = 0
        finally:
            owner.lock.release()

    def _foreground_busy(self, broker=None):
        if broker is not None and (getattr(broker, 'active_method', None) or getattr(broker, 'foreground_waiters', 0)):
            return True
        idle_check = getattr(self.store, 'context_idle', None)
        if idle_check is not None:
            try:
                if not (idle_check() if callable(idle_check) else idle_check.is_set()):
                    return True
            except Exception:
                return True
        return False

    def _queue_is_idle(self, db):
        with self.lock:
            if self.events or self.moves or self.catalog_gap:
                return False
        if self._pending_streams:
            return False
        now = time.time()
        ready_job = db.execute(
            """SELECT 1 FROM jobs
               WHERE state IN ('queued','retry','ready_to_save','awaiting_index','processing')
                 AND (available IS NULL OR available <= ?)
               LIMIT 1""",
            (now,),
        ).fetchone()
        if ready_job is not None:
            return False
        return db.execute(
            "SELECT 1 FROM delivery_inbox WHERE state IN ('queued','retry') AND available<=? LIMIT 1",
            (now,),
        ).fetchone() is None

    def run_idle_precompute(self, *, broker=None, max_seconds=1.5, min_interval_seconds=0.0, force=False):
        """Warm the committed catalog without borrowing either foreground busy timeout."""
        started = time.monotonic()
        deadline = started + max(0.0, min(float(max_seconds), 10.0))

        def skip(reason):
            now = time.monotonic()
            if reason in ('db_contended', 'budget_exceeded'):
                self._idle_retry_at = now + min(300, 2 ** self._idle_failures)
                self._idle_failures = min(9, self._idle_failures + 1)
            return {
                'ran': False, 'reason': reason, 'skipped_reason': reason,
                'retry_after_seconds': max(0.0, self._idle_retry_at - now),
                'fts_optimized': False, 'warmed_pending_index': 0, 'warmed_checkpoints': 0,
                'elapsed_ms': round((now - started) * 1000.0, 3),
            }

        def check():
            if time.monotonic() >= deadline:
                raise _IdleDeferred('budget_exceeded')
            if self._stop_requested():
                raise _IdleDeferred('stop_requested')
            if self._foreground_busy(broker):
                raise _IdleDeferred('busy_foreground')

        interrupted = None

        def interrupt_sql():
            nonlocal interrupted
            if interrupted:
                return False  # Let SQLite complete any rollback.
            if self._foreground_busy(broker):
                interrupted = 'busy_foreground'
            elif self.stop.is_set():
                interrupted = 'stop_requested'
            elif time.monotonic() >= deadline:
                interrupted = 'budget_exceeded'
            return interrupted is not None

        if not force:
            if started < self._idle_retry_at:
                return skip('backoff')
            if min_interval_seconds > 0 and self._last_idle_precompute and started - self._last_idle_precompute < min_interval_seconds:
                return skip('interval_not_elapsed')
        owner = self.catalog if self.catalog is not None else self.memory
        if getattr(owner, 'catalog', None) is None:
            return skip('catalog_unavailable')
        try:
            check()
            # On Windows each SQLite busy sleep can take a full scheduler
            # tick. For short budgets fail immediately instead of sleeping.
            timeout = 0.0 if deadline - time.monotonic() <= .1 else .001
            with closing(sqlite3.connect(owner.state, timeout=timeout)) as db:
                db.row_factory = sqlite3.Row
                # SQLite's busy timeout covers locks, the progress callback covers
                # long statements such as FTS optimize and large queue scans.
                db.set_progress_handler(interrupt_sql, 500)
                if not force and not self._queue_is_idle(db):
                    return skip('queue_not_idle')
                if not owner.lock.acquire(blocking=False):
                    return skip('catalog_busy')
                try:
                    check()
                    catalog = owner.catalog.idle_view(db)
                    pending = db.execute('SELECT count(*) FROM memory_catalog_index_pending').fetchone()[0]
                    if pending:
                        catalog._index_pending(check=check)
                    check()
                    with catalog.transaction():
                        db.execute("INSERT INTO memory_catalog_fts(memory_catalog_fts) VALUES('optimize')")
                        check()

                    # A single snapshot binds the counts to their revision. A
                    # competing commit makes the upgrade to a writer fail safely.
                    with catalog.transaction(deferred=True):
                        check()
                        revision = catalog.revision(check=check)
                        notes = checkpoints = 0
                        for page in catalog.note_pages(check):
                            check()
                            for note in page:
                                kind = str((note.get('meta') or {}).get('type') or '').lower()
                                if (kind in {'checkpoint', 'session_checkpoint', 'handoff', 'codex_session'}
                                        or str(note.get('title') or '').startswith('Codex checkpoint - ')):
                                    checkpoints += 1
                                notes += 1
                        check()
                        summary = {
                            'updated_at': time.time(), 'catalog_revision': revision,
                            'notes': notes, 'checkpoints': checkpoints,
                            'warmed_pending_index': pending, 'fts_optimized': True,
                            'elapsed_ms': round((time.monotonic() - started) * 1000, 3),
                        }
                        db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('idle_precompute_summary',?)",
                                   (json.dumps(summary, ensure_ascii=False),))
                        check()
                finally:
                    owner.lock.release()
        except _IdleDeferred as exc:
            return skip(str(exc))
        except sqlite3.OperationalError as exc:
            code = getattr(exc, 'sqlite_errorcode', 0) & 255
            if interrupted and code == sqlite3.SQLITE_INTERRUPT:
                return skip(interrupted)
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return skip('db_contended')
            if code == sqlite3.SQLITE_INTERRUPT or time.monotonic() >= deadline:
                return skip('budget_exceeded')
            raise

        finished = time.monotonic()
        if finished >= deadline:
            return skip('budget_exceeded')
        self._last_idle_precompute = finished
        self._idle_retry_at = self._idle_failures = 0
        return {
            'ran': True, 'skipped_reason': None, 'fts_optimized': True,
            'warmed_pending_index': pending, 'warmed_checkpoints': checkpoints,
            'catalog_revision': revision, 'notes': notes,
            'elapsed_ms': round((self._last_idle_precompute - started) * 1000.0, 3),
        }

    def _stream_progress(self,path,kind,rotated,more):
        if more:self._pending_streams[path]=(kind,rotated)
        else:self._pending_streams.pop(path,None)

    def _continue_stream(self):
        # One extra transaction per turn. A source with further work rejoins
        # the tail so the normal delivery and capture queues keep getting turns.
        if not self._pending_streams:return
        path,(kind,rotated)=self._pending_streams.popitem(last=False)
        try:
            alias=self.store.db.execute('SELECT logical_key,client FROM stream_aliases WHERE read_path=?',(path,)).fetchone()
            if alias:
                self.store.ingest_rotated(alias['logical_key'],path,alias['client'])
            elif not rotated:
                self.store.ingest(Path(path),kind)
        except (OSError,sqlite3.Error) as exc:
            if getattr(exc,'sqlite_errorcode',0) & 255 in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                self._pending_streams[path]=(kind,rotated)
            else:
                logging.exception('Source continuation deferred to reconciliation')

    def roots(self):
        return [(s['kind'],Path(s['path']).expanduser().resolve()) for s in self.config['sources'] if s.get('enabled',True)]

    def _stop_requested(self):
        signal=getattr(self,'stop',None)
        return (signal is not None and signal.is_set()) or (self.home/'stop').exists()

    def discover(self,baseline=False):
        count=0
        for kind,root in self.roots():
            if not root.exists(): continue
            for path in root.rglob('*.jsonl'):
                if 'subagents' in path.parts: continue
                # Each source commits its own cursor. Leave subsequent files to
                # the next owner, except during the initial history baseline.
                if not baseline and self._stop_requested():return count
                try: count+=self.store.ingest(path,kind,baseline)
                except (OSError,sqlite3.Error): logging.exception('Cannot ingest %s',path.name)
        position=self.store.db.execute("SELECT value FROM meta WHERE key='alias_reconcile_offset'").fetchone()
        offset=int(position[0]) if position else 0
        aliases=self.store.db.execute('SELECT * FROM stream_aliases ORDER BY read_path LIMIT 32 OFFSET ?',(offset,)).fetchall()
        for alias in aliases:
            if not baseline and self._stop_requested():return count
            try:
                if Path(alias['read_path']).is_file():count+=self.store.ingest_rotated(alias['logical_key'],alias['read_path'],alias['client'])
            except (OSError,sqlite3.Error):logging.exception('Rotated source reconciliation deferred')
        with self.store.db:self.store.db.execute("INSERT OR REPLACE INTO meta VALUES('alias_reconcile_offset',?)",(str(offset+len(aliases) if len(aliases)==32 else 0),))
        return count

    def changed(self,path,*,directory=False):
        path=Path(path).absolute()
        if self.catalog:
            try:self.catalog.catalog_notify(path,directory=directory,limit=self.catalog_notification_limit)
            except (OSError,sqlite3.Error):
                with self.lock:self.catalog_gap=True
                logging.exception('Note notification deferred to source reconciliation')
        # Vault notes use the existing shared catalog, not the JSONL cursor queue.
        if not directory and (not self.catalog or not path.is_relative_to(self.catalog.vault) or path.suffix=='.jsonl'):
            with self.lock:self.events.add(str(path))
        self.wake.set()

    def moved(self,source,destination,*,directory=False):
        self.changed(source,directory=directory);self.changed(destination,directory=directory)
        if not directory and (not self.catalog or not Path(source).absolute().is_relative_to(self.catalog.vault) or Path(source).suffix=='.jsonl'):
            with self.lock:self.moves.append((str(source),str(destination)))
        self.wake.set()

    def flush_events(self):
        with self.lock:
            events,self.events=self.events,set()
            moves,self.moves=self.moves,[]
            gap,self.catalog_gap=self.catalog_gap,False
        did_work=bool(events or moves or gap)
        if self.catalog:
            try:
                if gap:self.catalog.catalog_reconcile()
                did_work=self.catalog.catalog_flush() or did_work
            except (OSError,sqlite3.Error):
                with self.lock:self.catalog_gap=True
                logging.exception('Catalog event application deferred; original sources retained')
            self._refresh_archive()
        # Several consecutive renames can arrive in a single notification
        # batch. Only the final destination of each chain can still be read.
        destinations={}
        for source,destination in moves:
            prior=destinations.pop(source,source)
            destinations[destination]=prior
            if not source.endswith('.jsonl'):events.discard(source)
        for destination,source in destinations.items():
            if source==destination:continue
            for kind,root in self.roots():
                if Path(source).is_relative_to(root) and 'subagents' not in Path(source).parts and (source.endswith('.jsonl') or self.store.db.execute('SELECT 1 FROM stream_aliases WHERE read_path=?',(source,)).fetchone()):
                    try:self.store.ingest_rotated(source,destination,kind)
                    except (OSError,sqlite3.Error):logging.exception('Rotated source read deferred')
                    break
        for name in events:
            path=Path(name)
            alias=self.store.db.execute('SELECT * FROM stream_aliases WHERE read_path=?',(str(path.resolve()),)).fetchone()
            if alias:
                try:self.store.ingest_rotated(alias['logical_key'],path,alias['client'])
                except (OSError,sqlite3.Error):logging.exception('Rotated source event deferred')
                continue
            for kind,root in self.roots():
                if path.suffix=='.jsonl' and path.is_relative_to(root) and 'subagents' not in path.parts and path.exists():
                    try: self.store.ingest(path,kind)
                    except (OSError,sqlite3.Error): logging.exception('Event ingestion failed')
                    break
        return did_work

    def _refresh_archive(self, *, reconcile=False):
        try:
            self.archive_index.refresh(self.catalog,reconcile=reconcile)
        except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,RecursionError):
            logging.exception('Archive refresh deferred; prior cards preserved')

    def _confirm_capture(self, job, files):
        # Keep verification in the queued event's workspace. Neither the
        # generated note nor its native readback can supply access authority.
        session={'session_id':'capture-readback:'+job['id'], 'scope':json.loads(job['payload']).get('cwd')}
        # Retry only the idempotent read. Neither publication nor the paid
        # evaluation can re-enter this loop. Later attempts use durable delays.
        delays = iter((.05, .1, .2) if not job['error'] else ())
        deadline = None
        while True:
            try:
                if deadline is None:
                    verify_files(self.config, files, session)
                else:
                    verify_files(self.config, files, session, deadline=deadline)
                return True
            except RuntimeError as exc:
                if not re.search(r'\bNOT_FOUND\b', str(exc)):
                    raise
                delay = next(delays, None)
                if deadline is None:
                    deadline = time.monotonic() + 1
                if delay is None or time.monotonic() + delay >= deadline:
                    raise
                if self._stop_requested() or self.stop.wait(delay) or self._stop_requested():
                    return False
                if ingest_delivery.checkpoint(self.store, job['id'], 'preparing', expected='awaiting_index'):
                    return False

    def process_one(self):
        db=self.store.db; now=time.time()
        from capture_batches import recover_started,drain_receipts,adopt_legacy
        adopt_legacy(self)
        recover_started(self)
        drain_receipts(self)
        from closure_progress import track
        track(self.store)
        if self._stop_requested():return
        from review_work import tick
        tick(self)
        if self._stop_requested():return
        track(self.store)
        from closure_queue import sweep,choose
        sweep(self.store)
        if self._stop_requested():return
        pressure=ingest_delivery.backpressure(self.store,now)
        job=choose(self.store,pressure['judge']['active'],pressure['index']['active'])
        if not job: return
        jid=job['id']; payload=json.loads(job['payload']);callid=None
        try:
            if ingest_delivery.checkpoint(self.store,jid,'preparing',expected=job['state']):return
            processed=sanitize_capture(payload,'memory')
            payload=processed.value
            payload['_capture']=processed.provenance()
            with db: db.execute('UPDATE jobs SET payload=? WHERE id=? AND state=?',(json.dumps(payload,ensure_ascii=False),jid,job['state']))
            if job['state']=='awaiting_index':
                files=json.loads(job['files'])
                from capture_publication import repair
                if repair(self,job,payload,files):return
                if not self._confirm_capture(job, files):return
                with db: db.execute("UPDATE jobs SET state='saved',error=NULL WHERE id=? AND state='awaiting_index'",(jid,))
                return
            learning=project_candidate(payload,payload.get('_event',{}).get('id') or jid)
            from task_experience import task_payload
            learning=task_payload(db,payload.get('_event',{}).get('id') or jid,learning)
            prior_policy=payload.get('_origin',{}).get('learning_policy')
            payload['_origin']=learning['_origin']
            with db:db.execute('UPDATE jobs SET payload=? WHERE id=? AND state=?',(json.dumps(payload,ensure_ascii=False),jid,job['state']))
            if not learning['_origin']['eligible_for_learning'] or not meaningful(learning['user'],learning['final']):
                with db:db.execute("UPDATE jobs SET state='filtered',error=NULL WHERE id=? AND state=?",(jid,job['state']))
                return
            # Old results may quote generated history that is absent from the new
            # learning view. Preserve their audit/charges and rejudge once.
            if job['state']=='ready_to_save' and prior_policy!=ORIGIN_POLICY and any(learning[k]!=payload[k] for k in ('user','final')):
                with db:
                    db.execute('CREATE TABLE IF NOT EXISTS origin_rejudgments(job_id TEXT,prior_result TEXT,rejudged_at REAL)')
                    db.execute('INSERT INTO origin_rejudgments VALUES(?,?,?)',(jid,job['result'],time.time()))
                    db.execute("UPDATE jobs SET state='queued',result=NULL,available=? WHERE id=? AND state='ready_to_save'",(time.time(),jid))
                return
            payload=learning
            if job['state']=='ready_to_save':
                envelope=sanitize_capture(json.loads(job['result']),'memory').value
                from admission import POLICY
                if envelope.get('admission_policy')!=POLICY:
                    with db:
                        db.execute('CREATE TABLE IF NOT EXISTS admission_rejudgments(job_id TEXT,prior_result TEXT,rejudged_at REAL)')
                        db.execute('INSERT INTO admission_rejudgments VALUES(?,?,?)',(jid,job['result'],time.time()))
                        db.execute("UPDATE jobs SET state='queued',result=NULL,available=? WHERE id=? AND state='ready_to_save'",(time.time(),jid))
                    return
                # Also gate judgments queued before this retention change.
                judgment = publication_judgment(envelope['judgment'],payload,envelope['existing'])
                notes = judgment['notes']
                if judgment is not envelope['judgment']:
                    envelope['judgment'] = judgment
                    envelope['capture_outcome'] = {'disposition':'retained' if notes else 'no_durable_evidence',
                                                   'complete':True,'notes':len(notes)}
                with db: db.execute("UPDATE jobs SET result=? WHERE id=? AND state='ready_to_save'",(json.dumps(envelope,ensure_ascii=False),jid))
                if self._stop_requested():return
                if ingest_delivery.checkpoint(self.store,jid,'saving',expected='ready_to_save'):return
                files=save_notes(self.config,jid,payload,notes)
                retained=capture_claims(self.memory,jid,payload,notes)
                from admission import finalize_capture
                finalize_capture(self.config,self.home,jid,payload,notes,files,retained)
                from memory_integration import rebuild_capture
                rebuild_capture(self.memory,payload,notes)
                with db:
                    db.execute("UPDATE jobs SET state=?,files=?,available=?,error=NULL WHERE id=? AND state='ready_to_save'",
                        ('awaiting_index' if files else 'skipped',json.dumps(files),time.time()+.05,jid))
                if files:
                    self._readback_due = time.monotonic() + .05
                return
            from closure_queue import judge_group
            # Inbox, recovery, review and triage have run. Honor a stop raised
            # by maintenance before reserving the next paid batch.
            if getattr(self, '_governance_due', False) and not self._stop_requested():
                self._schedule_governance()
                self._governance_worker.join(timeout=.05)
            if self._stop_requested():return
            if not judge_group(self,job,payload):return
            # Persisted group results are saved on subsequent idle passes, without another call.
            return
        except Exception as exc:
            if callid is not None:
                from model_synthesis import settle_call
                settle_call(db,callid,error=exc)
            attempt=job['attempts']+1
            state='awaiting_index' if job['state']=='awaiting_index' else ('retry' if attempt<3 else 'failed')
            current=db.execute('SELECT state FROM jobs WHERE id=?',(jid,)).fetchone()[0]
            if current=='ready_to_save': state='ready_to_save' if attempt<3 else 'failed'
            transient=isinstance(exc,(TimeoutError,ConnectionError,OSError)) or any(s in str(exc).lower() for s in ('busy','deadline','unavailable','timed out','worker exited','disconnected'))
            if transient:
                state='awaiting_index' if job['state']=='awaiting_index' else 'ready_to_save' if current=='ready_to_save' else 'retry'

            if job['state'] == 'awaiting_index':
                missing = re.search(r'\bNOT_FOUND\b', str(exc))
                reason = 'index_not_visible' if missing else 'index_unavailable' if transient else 'verification_failed'
                # A cold native watcher can still be inside its debounce
                # window. Yield to other jobs between these durable retries.
                early = (1, 2, 4) if missing and getattr(self, 'observer', None) is not None else ()
                long_attempt = attempt - len(early)
                if long_attempt <= 0:
                    delay = early[attempt - 1]
                    self._readback_due = time.monotonic() + delay
                else:
                    delay = min(3600, 300 * 2 ** min(long_attempt - 1, 4))
                    if long_attempt >= 6 and not transient:
                        state = 'verification_failed'
            else:
                delay = min(3600, 300 * attempt)
                reason='resource_unavailable' if transient or any(s in str(exc).lower() for s in ('model metadata','failed to refresh available models')) else 'evaluation_failed'
            failed_at = time.time()
            with db:
                changed=db.execute("UPDATE jobs SET state=?,attempts=?,available=?,error=? WHERE id=? AND state=? AND state!='cancelled'",
                    (state,attempt,failed_at+delay,clean(str(exc),1200),jid,current))
                if not changed.rowcount:return
            shared='index' if job['state'] in {'awaiting_index','ready_to_save'} else 'judge'
            ingest_delivery.defer(self.store,jid,reason,delay,now=failed_at,
                                  shared_stage=shared if reason in {'index_unavailable','resource_unavailable'} else None)
            logging.warning('Job %s %s: %s',jid[:12],state,clean(str(exc),300))

    def status(self):
        db=self.store.db
        from model_synthesis import budget_report
        model_budget=budget_report(db,self.config)
        from closure_progress import report
        closure=report(self.store,self.config,model_budget)
        return {'pid':os.getpid(),'updated':time.time(),'sources':[{'kind':k,'path':str(p),'exists':p.exists()} for k,p in self.roots()],
                'native_observer':bool(self.observer and self.observer.is_alive()),
                'jobs':dict(db.execute('SELECT state,count(*) FROM jobs GROUP BY state').fetchall()),
                'capture_queue':self.store.queue_status(),
                'source_streams':self.store.stream_status(),
                'calls_24h':model_budget['charged_calls'],
                'tokens_24h':model_budget['accounted_tokens'],'model_budget':model_budget,'closure':closure}

    def _schedule_governance(self):
        """Refresh from the reconciled local database, off the capture and broker queues."""
        self._governance_due = False
        if self._governance_worker and self._governance_worker.is_alive():
            return
        budget = min(10., max(.01, float(self.config.get('governance_timeout_seconds', 2.))))
        deadline = time.monotonic() + budget

        def expired():
            return self._governance_cancel.is_set() or time.monotonic() >= deadline

        reader = copy(self.catalog)
        reader.lock = threading.RLock()
        reader._scope_aliases_stamp = None
        reader._selected_cache = OrderedDict()
        reader._selected_bytes = 0
        reader.models = None

        def refresh():
            # A remote refresh would monopolize the broker's single native
            # worker, even after the RPC caller timed out. Governance needs
            # neither inference nor native MCP. Keep its SQLite handle private.
            try:
                with closing(sqlite3.connect(reader.state, timeout=.01)) as db:
                    db.row_factory = sqlite3.Row
                    db.set_progress_handler(expired, 500)
                    reader.db = db
                    reader.catalog = reader.catalog.idle_view(db)
                    if expired():
                        return
                    audit = reader.governance(refresh=True)
                if not expired() and not self._stop_requested():
                    atomic_json(self.home / 'knowledge-governance.json', audit)
            except Exception:
                if not expired():
                    logging.exception('Knowledge governance deferred')

        self._governance_worker = threading.Thread(target=refresh, name='listener-governance', daemon=True)
        self._governance_worker.start()

    def _startup_hint(self, starting):
        # Windows may briefly deny replace/unlink while a client reads the
        # hint. This advisory state must never take down a working broker.
        path=self.home/'listener-starting.json'
        for attempt in range(4):
            try:
                if starting:
                    atomic_json(path,{'pid':os.getpid(),'started':time.time()})
                else:
                    path.unlink(missing_ok=True)
                return
            except OSError:
                if attempt<3:time.sleep(.01)
        logging.warning('Startup hint unavailable; continuing with authenticated endpoint only')

    def run(self):
        # The singleton has been acquired, but there is no endpoint until
        # the initial reconciliation commits. A dead PID is not a lease.
        if not self.config.get('resource_manager',{}).get('enabled'):
            return self._serve()
        try:
            self._startup_hint(True)
            return self._serve()
        finally:
            self._startup_hint(False)

    def _serve(self):
        # The owner's small comparison matrices do not need a separate BLAS
        # thread pool. Use the same numeric limits as the shared model worker.
        from resource_limits import numeric_environment
        os.environ.update(numeric_environment())
        from watchdog.observers import Observer
        from watchdog.events import FileSystemEventHandler
        service=self
        class Handler(FileSystemEventHandler):
            def on_modified(self,e):
                if not e.is_directory:service.changed(e.src_path)
            def on_created(self,e):service.changed(e.src_path,directory=e.is_directory)
            def on_deleted(self,e):service.changed(e.src_path,directory=e.is_directory)
            def on_moved(self,e):service.moved(e.src_path,e.dest_path,directory=e.is_directory)
        self.observer=Observer()
        self.catalog=self.memory if isinstance(self.memory,MemoryRuntime) else MemoryRuntime(
            self.config['vault'],self.home/'state.sqlite',use_models=False,catalog_events=True)
        from knowledge_signals import configure
        configure(self.catalog,self.config)
        roots=sorted({root for _,root in self.roots()}|{self.catalog.vault},key=lambda p:len(p.parts))
        watched=[]
        for root in roots:
            if any(root.is_relative_to(parent) for parent in watched):continue
            if root.exists(): self.observer.schedule(Handler(),str(root),recursive=True)
            watched.append(root)
        broker=None
        observer_started=False
        try:
            from adapter_reconcile import reconcile as reconcile_adapters
            adapters=reconcile_adapters(self.home)
            atomic_json(self.home/'adapter-reconciliation.json',adapters)
            from capture_batches import adopt_legacy
            adopt_legacy(self)
            from closure_recovery import recover
            logging.info('Operational recovery: %s',recover(self.store))
            self.observer.start();observer_started=True
            # Native imports and its independent database can start while
            # the listener reconciles existing documents. Do not publish
            # the endpoint or attach any reader until the commit below.
            if self.config.get('resource_manager',{}).get('enabled') and not self._stop_requested():
                from resource_broker import ResourceBroker
                broker=ResourceBroker(self.home,self.config,worker_env={'ENGINEERING_MEMORY_CATALOG_EVENTS':'1'})
                broker.prewarm()
            self.catalog.catalog_reconcile()
            # Warm only local, read-only resources on the owner. The first
            # foreground deadline must not pay for FTS migration or tokenization.
            self.catalog.catalog._index_pending()
            if self.catalog.knowledge_config.get("tokenizer"):
                from knowledge_packet import estimate
                estimate("knowledge",self.catalog.knowledge_config["tokenizer"])
            if self._stop_requested():return
            self.catalog._catalog_events=True
            # Foreground reads/writes must not wait for transcript reconciliation.
            if broker:
                broker.attach_context(self.catalog)
                self.store.context_idle=broker.context_idle
                broker.start()
                self._startup_hint(False)
            logging.info('Memory access ready; reconciling transcript sources')
            on_ready=getattr(self,'_on_memory_ready',None)
            if on_ready:on_ready()
            # Baseline old files before accepting new capture notifications.
            initialized=self.store.db.execute("SELECT value FROM meta WHERE key='initialized'").fetchone()
            if not initialized:
                with self.store.db:
                    self.store.db.execute("INSERT OR REPLACE INTO meta VALUES('since',?)",(str(time.time()),))
            self.discover(baseline=not bool(initialized))
            with self.store.db:
                self.store.db.execute("INSERT OR REPLACE INTO meta VALUES('initialized','1')")
                self.store.db.execute("UPDATE jobs SET state='retry' WHERE state='processing'")
            if self._stop_requested():return
            self.discover()  # Covers the small baseline-to-watcher gap.
            if broker:self._release_idle_memory()
            # Discover pages ordinary move aliases. Restore pending tails even
            # if their alias falls outside the first reconciliation pages.
            for path,kind in self.store.db.execute("""SELECT a.read_path,a.client FROM stream_aliases a
                    JOIN cursor_generations c USING(logical_key,generation)
                    WHERE c.state='batch_budget_pending' ORDER BY c.updated"""):
                self._stream_progress(path,kind,True,True)
            next_scan=time.monotonic()
            next_topics=next_scan+2

            def check_topic_work():
                if self.stop.is_set() or self._foreground_busy(broker):
                    raise _IdleDeferred('topic maintenance preempted')

            logging.info('Listener started')
            self.wake.set()
            last_status_at=float('-inf')
            status_due=False
            did_work=True  # Publish startup status before the first wait.
            # Finish the current operation, then hand off before admitting more
            # work. The stop marker can arrive during any wait or reconciliation.
            while not self._stop_requested():
                now=time.monotonic()
                # A write notification is a reason to ingest immediately, not
                # to aggregate the whole history per token. Keep the trailing
                # update even if the next turn did no work.
                status_due |= bool(did_work)
                if now-last_status_at >= (1 if status_due else 15):
                    atomic_json(self.home/'status.json',self.status())
                    last_status_at=now
                    status_due=False
                interval=.1 if self._pending_streams else 2
                if self._readback_due is not None:
                    interval = min(interval, max(0., self._readback_due - time.monotonic()))
                self.wake.wait(min(interval,max(0,last_status_at+(1 if status_due else 15)-time.monotonic())))
                self.wake.clear()
                if self._readback_due is not None and time.monotonic() >= self._readback_due:
                    self._readback_due = None
                if self._stop_requested():break
                if not self.observer.is_alive() or any(not emitter.is_alive() for emitter in self.observer.emitters):
                    with self.lock:self.catalog_gap=True
                did_work=self.flush_events()
                if broker:broker.flush_context()
                if self._stop_requested():break
                deliveries=self.store.drain_deliveries(limit=4)
                if deliveries['entries']:did_work=True
                if self._stop_requested():break
                if time.monotonic()>=next_scan:
                    did_work=True
                    self.discover(); next_scan=time.monotonic()+self.config['reconcile_seconds']
                    if self._stop_requested():break
                    try:
                        self.catalog.catalog_reconcile()
                        if self._stop_requested():break
                        from closure_reconcile import reconcile
                        triage=reconcile(self.catalog,limit=64)
                        atomic_json(self.home/'candidate-reconciliation.json',triage)
                        if self._stop_requested():break
                        atomic_json(self.home/'adapter-reconciliation.json',reconcile_adapters(self.home))
                        recover(self.store)
                        if self._stop_requested():break
                        self._governance_due = True
                        from deferred_writes import WriteQueue
                        compacted=(broker.writes if broker else WriteQueue(self.home)).compact()
                        if compacted['archived']:logging.info('Knowledge receipt archive: %s',compacted)
                    except Exception:
                        logging.exception('Knowledge lifecycle reconciliation deferred; sources retained')
                    if self._stop_requested():break
                    try:
                        import project_lifecycle
                        # Broker mode keeps the local SQLite owner on self.catalog.
                        result=project_lifecycle.reconcile_projects(self.catalog,learning_config=self.config,
                            learning_cache=self._archive_vectors,
                            learning_embed=broker.snapshot_embed if broker else None)
                        if self._stop_requested():break
                        result['methods']=project_lifecycle.reconcile_project_methods(self.catalog)
                        self._refresh_archive(reconcile=True)
                        if self._stop_requested():break
                        atomic_json(self.home/'project-lifecycle.json',result)
                    except Exception:
                        logging.exception('Project reconciliation deferred')
                    if self._stop_requested():break
                    if self.config.get('checkpoint_lifecycle_enabled'):
                        try:
                            from checkpoint_lifecycle import from_config
                            result=from_config(self.config,self.home).purge()
                            if result['purged'] or result['blocked']:logging.info('Checkpoint maintenance: %s',result)
                        except Exception:
                            logging.exception('Checkpoint maintenance deferred; originals retained')
                    if broker:self._release_idle_memory()
                if self._stop_requested():break
                if self._pending_streams:did_work=True
                self._continue_stream()
                if self._stop_requested():break
                if self.config.get('memory_models',True) and time.monotonic()>=next_topics:
                    try:
                        with self.catalog.lock:
                            # Share the page-level rollback contract with idle
                            # indexing. A new hook may arrive midway through a page.
                            self.catalog.catalog._index_pending(check=check_topic_work)
                            model=self.config.get("memory_embedding_model")
                            pending=self.catalog.db.execute('''SELECT 1 FROM memory_topic_queue
                                UNION ALL SELECT 1 FROM memory_topic_dirty
                                UNION ALL SELECT 1 WHERE ? IS NOT NULL AND NOT EXISTS
                                (SELECT 1 FROM memory_topic_model WHERE model=?) LIMIT 1''',
                                (model,model)).fetchone()
                        if pending:
                            check_topic_work()
                            self.memory.refresh_topics(12)
                            did_work=True
                        next_topics=time.monotonic()+(2 if pending else 15)
                    except _IdleDeferred:
                        next_topics=time.monotonic()+.5
                    except Exception:
                        next_topics=time.monotonic()+60
                        logging.exception('Deferred topic maintenance; original sources retained')
                if self._stop_requested():break
                # Includes review, recovery, retry and filtered jobs, all of
                # which may complete without process_one returning a result.
                before=self.store.db.total_changes
                processed=self.process_one()
                if processed or self.store.db.total_changes!=before:did_work=True
                if self._governance_due and not self._stop_requested():
                    self._schedule_governance()
                if not did_work and not self._stop_requested():
                    try:
                        self.run_idle_precompute(
                            broker=broker,
                            max_seconds=self.config.get('idle_precompute_max_seconds', 1.5),
                            min_interval_seconds=self.config.get('idle_precompute_interval_seconds', 300.0),
                        )
                    except Exception:
                        logging.exception('Idle precompute deferred; original sources retained')
        finally:
            self._governance_cancel.set()
            if self._governance_worker:
                self._governance_worker.join(timeout=.05)
            if observer_started:self.observer.stop(); self.observer.join(timeout=5)
            if broker:broker.close()
            if self.catalog is not self.memory:self.catalog.close()
            self.catalog=None
            self.memory.close()
            logging.info('Listener stopped')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    queue_commands={'delivery-submit','delivery-drain','delivery-resolve','import-sources','import-review',
                    'queue-status','jobs-cancel','streams-status','batch-status','batch-reconcile'}
    parser.add_argument('command',choices=['watch','status','stop','scan','events','stream','stream-get','capture-hook','capture-status','timeline','timeline-reindex',*sorted(queue_commands)])
    parser.add_argument('--home',default=str(DEFAULT_HOME))
    parser.add_argument('--event-id')
    parser.add_argument('--offset',type=int,default=0)
    parser.add_argument('--limit',type=int,default=20)
    parser.add_argument('--workspace')
    parser.add_argument('--client',choices=['codex','claude'])
    parser.add_argument('--native-session')
    parser.add_argument('--role',choices=['user','assistant','tool','lifecycle'])
    parser.add_argument('--budget',type=int,default=8192)
    parser.add_argument('--start',type=int,default=0)
    parser.add_argument('--end',type=int)
    parser.add_argument('--hook-event',choices=['UserPromptSubmit','PostToolUse','Stop','SessionStart','PreCompact'])
    parser.add_argument('--file')
    parser.add_argument('--error-category')
    parser.add_argument('--since')
    parser.add_argument('--until')
    parser.add_argument('--around')
    parser.add_argument('--input',type=Path)
    parser.add_argument('--ids',help='JSON exact selected IDs')
    parser.add_argument('--reason')
    parser.add_argument('--decision',choices=['reference','rejected'])
    args=parser.parse_args(); home=Path(args.home); home.mkdir(parents=True,exist_ok=True)
    if args.command in queue_commands:
        store=Store(home)
        try:
            if args.command in {'delivery-submit','batch-reconcile'}:
                budget=16*1024*1024 if args.command=='delivery-submit' else 1024*1024
                with args.input.open('rb') if args.input else __import__('contextlib').nullcontext(sys.stdin.buffer) as source:
                    raw=source.read(budget+1)
                if len(raw)>budget:raise ValueError('Capture input exceeds size budget')
                if args.command=='batch-reconcile':
                    from capture_batches import submit_receipt
                    output=submit_receipt(store,**json.loads(raw))
                else:output=store.submit_deliveries(json.loads(raw))
            elif args.command=='batch-status':
                from capture_batches import status as batch_status
                output=batch_status(store,limit=args.limit)
            elif args.command=='delivery-drain':output=store.drain_deliveries(ids=json.loads(args.ids) if args.ids else None,limit=args.limit)
            elif args.command=='delivery-resolve':output=store.resolve_deliveries(json.loads(args.ids),args.reason)
            elif args.command=='import-sources':output=store.import_sources(args.workspace,limit=args.limit,offset=args.offset,source=args.file)
            elif args.command=='import-review':output=store.review_imports(args.workspace,json.loads(args.ids),args.decision,args.reason)
            elif args.command=='jobs-cancel':output=store.cancel_jobs(json.loads(args.ids),args.reason)
            elif args.command=='streams-status':output=store.stream_status(limit=args.limit)
            else:output=store.queue_status(args.workspace,limit=args.limit)
            print(json.dumps(output,ensure_ascii=False))
        except (ValueError,TypeError,OSError,sqlite3.Error):
            print(json.dumps({'error':'capture_operation_rejected'}))
            return 1
        finally:store.db.close()
        return 0
    if args.command in {'timeline','timeline-reindex'}:
        try:
            if args.command=='timeline-reindex':
                store=Store(home);db=store.db
            else:
                db=sqlite3.connect((home/'state.sqlite').resolve().as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
                db.execute('BEGIN')
            try:
                selection=(db,Store.event_workspace(args.workspace),args.client,args.native_session)
                output=reindex_timeline(*selection,limit=args.limit) if args.command=='timeline-reindex' else native_timeline(*selection,offset=args.offset,limit=args.limit,budget=args.budget,file=args.file,role=args.role,error_category=args.error_category,since=args.since,until=args.until,around=args.around)
                print(json.dumps(output,ensure_ascii=False))
            finally:db.close()
        except (ValueError,TypeError,sqlite3.Error):
            print(json.dumps({'error':'timeline_unavailable','message':'Invalid timeline selection or unavailable source index'}));raise SystemExit(1)
        return
    if args.command=='capture-hook':
        try:
            raw=sys.stdin.buffer.read(1048577)
            if len(raw)>1048576:raise ValueError('Hook input exceeds limit')
            data=json.loads(raw)
            if not isinstance(data,dict):raise ValueError('Invalid Hook envelope')
            workspace=Store.event_workspace(data.get('cwd'))
            session=data.get('session_id');event=data.get('turn_id') or data.get('tool_use_id')
            if not workspace or not isinstance(session,str) or not session:raise ValueError('Exact Hook workspace/session required')
            store=Store(home)
            with store.db:
                store.db.execute('BEGIN IMMEDIATE')
                output=delegate_hook(store.db,workspace,args.client,session,args.hook_event,event)
            print(json.dumps(output,ensure_ascii=False))
        except (ValueError,TypeError,sqlite3.Error):
            print(json.dumps({'error':'capture_hook_rejected'}));raise SystemExit(1)
        return
    if args.command=='capture-status':
        db=sqlite3.connect((home/'state.sqlite').resolve().as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
        try:print(json.dumps(capture_status(db,Store.event_workspace(args.workspace),offset=args.offset,limit=args.limit),ensure_ascii=False))
        finally:db.close()
        return
    if args.command in {'stream','stream-get'}:
        try:
            db=sqlite3.connect((home/'state.sqlite').resolve().as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
            try:
                selection=(db,Store.event_workspace(args.workspace),args.client,args.native_session)
                output=list_events(*selection,offset=args.offset,limit=args.limit,budget=args.budget,role=args.role) if args.command=='stream' else read_event_range(*selection,args.event_id,start=args.start,end=args.end)
                print(json.dumps(output,ensure_ascii=False))
            finally:db.close()
        except (ValueError,TypeError,sqlite3.Error):
            print(json.dumps({'error':'native_event_unavailable','message':'Invalid source selection, range or unavailable event evidence'}))
            raise SystemExit(1)
        return
    if args.command=='events':
        db=sqlite3.connect((home/'state.sqlite').resolve().as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
        try: print(json.dumps(identity_status(db,event_id=args.event_id,offset=args.offset,limit=args.limit),ensure_ascii=False))
        finally: db.close()
        return
    if args.command=='stop':
        # Serialize only marker ownership with install.stop_control, never the
        # longer listener lock. Preserve an unrelated operator's marker.
        with (home/'schedule-marker.lock').open('a+b') as guard:
            if os.name=='nt':
                import msvcrt
                guard.seek(0)
                msvcrt.locking(guard.fileno(),msvcrt.LK_LOCK,1)
            stop=home/'stop'
            try:stop.touch(exist_ok=False)
            except FileExistsError:
                try:marker=json.loads((home/'schedule-recovery.json').read_text(encoding='utf-8')).get('marker')
                except FileNotFoundError:return
                if marker and stop.read_bytes()==marker.encode('utf-8'):
                    # An empty stop belongs to the operator and survives recovery.
                    stop.write_bytes(b'')
        return
    if args.command=='status':
        print((home/'status.json').read_text(encoding='utf-8') if (home/'status.json').exists() else '{"running":false}')
        return
    import msvcrt
    handle=(home/'listener.lock').open('a+b'); handle.seek(0)
    try: msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
    except OSError: return
    handler=RotatingFileHandler(home/'listener.log',maxBytes=1000000,backupCount=3,encoding='utf-8')
    logging.basicConfig(level=logging.INFO,handlers=[handler],format='%(asctime)s %(levelname)s %(message)s')
    config=json.loads((home/'config.json').read_text(encoding='utf-8'))
    service=Service(home,config)
    if args.command=='scan': service.discover(); service.process_one(); print(json.dumps(service.status())); return
    if (home/'stop').exists(): return
    service.run()


if __name__=='__main__':
    # Older launch commands share the installed task-capture queue and admission policy.
    target=Path(os.environ.get('ENGINEERING_MEMORY_HOME',Path.home()/'.codex/services/engineering-memory'))/'app'/'listener.py'
    if target.resolve()==Path(__file__).resolve():
        raise SystemExit(main())
    # Windows execv detaches the replacement from the launcher's exit status.
    # Wait for the actual owner and inherit its stdin, stdout and stderr.
    raise SystemExit(subprocess.call([sys.executable,str(target),*sys.argv[1:]]))
