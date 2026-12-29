"""Foreground memory tools and native hook adapter; no extra observer process."""
import time
import argparse
import json
from pathlib import Path
import sys
import os


def _native_path(value):
    """Normalize only unambiguous Windows drive spellings from a native hook."""
    if os.name != 'nt' or not isinstance(value, str):
        return value
    path = value.replace('/', '\\')
    if path.startswith('\\\\?\\'):
        drive = path[4:]
        if (len(drive) < 3 or not drive[0].isascii() or not drive[0].isalpha()
                or drive[1:3] != ':\\' or any(part.endswith((' ', '.')) or ':' in part
                                               for part in drive[3:].split('\\'))):
            return None
        path = drive
    # The workspace scope matcher is hierarchical. Never let a lexical
    # prefix before a parent step choose another project's evidence.
    if path.startswith('\\\\.\\') or '..' in path.split('\\'):
        return None
    return path


def _empty_tool_event():
    """Fast exit for irrelevant tool calls already waiting in the Windows pipe.

    Do not read from the pipe here. A slow writer, large response, incomplete
    JSON or unfamiliar transport must still use the deadline-protected worker.
    """
    if os.name != 'nt':
        return False
    try:
        import ctypes
        from ctypes import wintypes
        import msvcrt
        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetFileType.argtypes = [wintypes.HANDLE]
        if kernel.GetFileType(handle) != 3:  # FILE_TYPE_PIPE
            return False
        peek = kernel.PeekNamedPipe
        peek.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                         ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                         ctypes.POINTER(wintypes.DWORD)]
        data = ctypes.create_string_buffer(32768)
        count, available = wintypes.DWORD(), wintypes.DWORD()
        if not peek(handle, data, len(data), ctypes.byref(count), ctypes.byref(available), None):
            return False
        if not count.value or count.value != available.value or count.value == len(data):
            return False
        payload = json.loads(data.raw[:count.value].decode('utf-8'))
        if not isinstance(payload, dict):
            return False
        from knowledge_events import request, TOOL_EVENTS
        # Both clients use the worker's extraction rules, including Claude's
        # PostToolUseFailure. Session and prompt events always need the worker.
        return payload.get('hook_event_name') in TOOL_EVENTS and not request(payload)[0]
    except (OSError, ValueError, TypeError, AttributeError, ImportError, OverflowError, RecursionError):
        return False


def _run_hook(home, deadline, kind='codex'):
    # The caller owns stdout and the acknowledgement. The preparation process
    # may block on stdin, SQLite, local inference, or an unavailable listener.
    empty={'output':{},'receipt':None}
    if _empty_tool_event():
        return empty
    import subprocess
    command=[sys.executable,'-X','utf8',str(Path(__file__).resolve()),'hook','--home',str(home),
             '--prepare-until',str(deadline-.08),'--kind',kind]
    flags=getattr(subprocess,'CREATE_NO_WINDOW',0)
    env=os.environ.copy()
    job=None
    process=None
    try:
        input_data=None
        try:sys.stdin.fileno();source=sys.stdin
        except (AttributeError,OSError):
            source=subprocess.PIPE
            input_data=sys.stdin.read().encode('utf-8')
        if os.name=='nt':
            from resource_limits import JobBudget,resume_process
            job=JobBudget()
            env['ENGINEERING_HOOK_JOB']=job.name
            flags|=4  # Assign the suspended launcher and all descendants before it runs.
        process=subprocess.Popen(command,stdin=source,stdout=subprocess.PIPE,env=env,creationflags=flags)
        if job:
            job.assign(process)
            resume_process(process)
        try:
            data,_=process.communicate(input_data,timeout=max(0,deadline-time.monotonic()))
        except subprocess.TimeoutExpired:
            return empty
        if time.monotonic()>=deadline or process.returncode:
            return empty
        return json.loads(data)
    finally:
        if job:job.close(wait=False)
        if process:
            if process.poll() is None:process.kill()
            process.wait()
            if process.stdin:process.stdin.close()
            process.stdout.close()


def _project_cli(argv):
    from memory_runtime import MemoryRuntime
    import project_lifecycle as projects
    from knowledge_dedup import scan_duplicates

    parser=argparse.ArgumentParser()
    parser.add_argument('--home',default=str(Path.home()/'.codex/services/engineering-memory'))
    commands=parser.add_subparsers(dest='action',required=True)
    transitions={'project-complete':projects.complete_project,'project-retire':projects.retire_project,
                 'project-reopen':projects.reopen_project}
    for name in (*transitions,'project-status','project-triage','project-archive','project-quarantine',
                 'project-reconcile','project-restore','project-purge','dedup-scan',
                 'project-coverage','project-learning','project-condense','project-revoke-evidence'):
        cmd=commands.add_parser(name)
        cmd.add_argument('--home',default=argparse.SUPPRESS)
        if name not in ('project-reconcile','project-restore','project-purge','project-coverage','project-learning'):
            cmd.add_argument('--scope',required=name not in ('project-status','dedup-scan'))
        if name in ('project-coverage','project-learning'):cmd.add_argument('--detail',action='store_true')
        if name in ('project-condense','project-revoke-evidence'):
            cmd.add_argument('--review-id',type=int,required=True)
        if name=='project-condense':
            cmd.add_argument('--discard-paragraphs',type=int,nargs='+',required=True)
            cmd.add_argument('--apply',action='store_true')
        if name in transitions or name=='project-quarantine':
            cmd.add_argument('--expected-revision',type=int)
        if name in transitions:cmd.add_argument('--reason',required=True)
        if name=='project-quarantine':
            cmd.add_argument('--grace-days',type=int,default=30)
            cmd.add_argument('--dry-run',action='store_true')
        if name=='project-restore':cmd.add_argument('identifier')
    args=parser.parse_args(argv)
    home=Path(args.home)
    config=json.loads((home/'config.json').read_text(encoding='utf8'))
    if args.action in ('project-coverage','project-learning'):
        from archive_coverage import report
        from contextlib import closing
        from types import SimpleNamespace
        import sqlite3, threading
        state=(home/'state.sqlite').resolve()
        with closing(sqlite3.connect(state.as_uri()+'?mode=ro',uri=True)) as db:
            db.execute('BEGIN')
            owner=SimpleNamespace(db=db,state=state,vault=Path(config['vault']).resolve(),
                                  lock=threading.RLock(),session_scope=None)
            if args.action=='project-learning':
                from snapshot_learning import learn
                result=learn(owner, config, detail=args.detail)
            else:
                result=report(owner,detail=args.detail)
            print(json.dumps(result,ensure_ascii=False))
        return
    memory=MemoryRuntime(config['vault'],home/'state.sqlite',use_models=False)
    try:
        action=args.action
        scope=memory.resolve_scope(getattr(args,'scope',None))
        if action in ('project-complete','project-retire'):
            result=projects.close_project(memory,scope,retire=action=='project-retire',
                                          reason=args.reason,expected_revision=args.expected_revision)
        elif action in transitions:
            result=transitions[action](memory.db,scope,reason=args.reason,expected_revision=args.expected_revision)
            result["cross_project"]=projects.reconcile_project_methods(memory)
        elif action=='project-status':result=projects.project_status(memory.db,scope)
        elif action=='project-triage':result=projects.triage_project(memory,scope)
        elif action=='project-reconcile':
            result=projects.reconcile_projects(memory)
            result["cross_project"]=projects.reconcile_project_methods(memory)
        elif action=='project-archive':
            result=projects.archive_project_history(memory,scope)
            projects.reconcile_project_methods(memory)
        elif action=='project-quarantine':
            result=projects.quarantine_eligible(memory,scope,grace_days=args.grace_days,
                dry_run=args.dry_run,expected_revision=args.expected_revision)
        elif action=='project-condense':
            result=projects.quarantine_eligible(memory,scope,compact=True,selected_review=args.review_id,
                discard_numbers=args.discard_paragraphs,dry_run=not args.apply)
        elif action=='project-revoke-evidence':
            result=projects.revoke_compact(memory,scope,args.review_id)
        elif action=='project-restore':result=projects.restore_quarantined(memory,args.identifier)
        elif action=='project-purge':result=projects.purge_expired(memory)
        else:result=scan_duplicates(memory,scope=scope)
        print(json.dumps(result,ensure_ascii=False))
    finally:memory.close()


def _scope_cli(argv):
    import sqlite3
    from contextlib import closing
    from session_scope import (
        ensure_scope_schema,
        issue_scope_grant,
        list_scope_grants,
        read_scope_audit,
        revoke_scope_grant,
    )

    parser = argparse.ArgumentParser(prog='memory_cli.py')
    parser.add_argument('--home', default=str(Path.home()/'.codex/services/engineering-memory'))
    commands = parser.add_subparsers(dest='action', required=True)

    p_grant = commands.add_parser('scope-grant')
    p_grant.add_argument('--home', default=argparse.SUPPRESS)
    p_grant.add_argument('--target', required=True)
    p_grant.add_argument('--minutes', type=float, default=None)
    p_grant.add_argument('--expires-at', default=None)
    p_grant.add_argument('--mode', '--grant-mode', dest='grant_mode', choices=['once', 'multi'], default='once')
    p_grant.add_argument('--reason', required=True)
    p_grant.add_argument('--issued-by', default=os.environ.get('USERNAME') or os.environ.get('USER') or 'user')
    p_grant.add_argument('--session-id', default=None)
    p_grant.add_argument('--bound-scope', default=None)

    p_list = commands.add_parser('scope-grants')
    p_list.add_argument('--home', default=argparse.SUPPRESS)
    p_list.add_argument('--active-only', action='store_true')
    p_list.add_argument('--session-id', default=None)

    p_revoke = commands.add_parser('scope-revoke')
    p_revoke.add_argument('--home', default=argparse.SUPPRESS)
    p_revoke.add_argument('grant_id')

    p_audit = commands.add_parser('scope-audit')
    p_audit.add_argument('--home', default=argparse.SUPPRESS)
    p_audit.add_argument('--limit', type=int, default=100)
    p_audit.add_argument('--decision', choices=['denied', 'allowed_via_grant'], default=None)
    p_audit.add_argument('--bound-scope', default=None)

    args = parser.parse_args(argv)
    home = Path(args.home)
    state_db = home / 'state.sqlite'
    state_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(state_db, timeout=30)) as db:
        ensure_scope_schema(db)
        if args.action == 'scope-grant':
            duration = args.minutes if args.expires_at is None else None
            if duration is None and args.expires_at is None:
                duration = 30.0
            result = issue_scope_grant(
                db,
                args.target,
                expires_at=args.expires_at,
                duration_minutes=duration,
                issued_by=args.issued_by,
                reason=args.reason,
                session_id=args.session_id,
                bound_scope=args.bound_scope,
                grant_mode=args.grant_mode,
            )
        elif args.action == 'scope-grants':
            result = {'grants': list_scope_grants(db, active_only=args.active_only, session_id=args.session_id)}
        elif args.action == 'scope-revoke':
            result = revoke_scope_grant(db, args.grant_id)
        else:
            result = {'entries': read_scope_audit(db, limit=args.limit, decision=args.decision, bound_scope=args.bound_scope)}
    print(json.dumps(result, ensure_ascii=False))


def _verify_receipt_cli(argv):
    from receipt_verifier import verify_bridge_receipt

    parser = argparse.ArgumentParser(prog='memory_cli.py verify-receipt')
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--scope', required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--snapshot-id', required=True)
    parser.add_argument('--verify-mode', choices=['structural', 'machine'], default='machine')
    parser.add_argument('--home', type=Path, default=Path.home() / '.codex/services/engineering-memory')
    parser.add_argument('--offline', action='store_true')
    args = parser.parse_args(argv)

    memory = None
    try:
        if args.verify_mode == 'machine' and not args.offline:
            cfg_path = args.home / 'config.json'
            if cfg_path.is_file():
                from memory_runtime import runtime_from_config
                config = json.loads(cfg_path.read_text(encoding='utf-8'))
                memory = runtime_from_config(config, args.home)
        result = verify_bridge_receipt(
            args.bundle,
            args.scope,
            args.receipt,
            args.snapshot_id,
            memory=memory,
            verify_mode=args.verify_mode,
        )
        print(json.dumps(result, ensure_ascii=False))
        if args.verify_mode == 'machine' and result.get('status') != 'machine_verified':
            raise SystemExit({'machine_unsupported': 2, 'machine_unavailable': 3}.get(result.get('status'), 1))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
    finally:
        if memory is not None:
            memory.close()


def main():
    if len(sys.argv)>1 and sys.argv[1].startswith('scope-'):
        return _scope_cli(sys.argv[1:])
    if sys.argv[1:2] == ['verify-receipt']:
        return _verify_receipt_cli(sys.argv[2:])
    if sys.argv[1:2] == ['compact-vectors']:
        import sqlite3
        from contextlib import closing
        from memory_runtime import compact_vectors
        parser = argparse.ArgumentParser(prog='memory_cli.py compact-vectors')
        parser.add_argument('--home', type=Path, default=Path.home()/'.codex/services/engineering-memory')
        parser.add_argument('--batch-size', type=int, default=200)
        args = parser.parse_args(sys.argv[2:])
        if args.batch_size < 1:
            parser.error('--batch-size must be positive')
        uri = (args.home/'state.sqlite').resolve().as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
            print(json.dumps(compact_vectors(db, args.batch_size)))
        return
    if len(sys.argv)>1 and (sys.argv[1].startswith('project-') or sys.argv[1]=='dedup-scan'):
        return _project_cli(sys.argv[1:])
    if sys.argv[1:2]==["context-index"]:
        from knowledge_index import cli
        return cli(sys.argv[2:])
    if sys.argv[1:2] in (["context-report"],["context-feedback"]):
        from knowledge_feedback import cli
        return cli(sys.argv[1:])
    if sys.argv[1:2] == ['study-example']:
        from org_study_example import cli
        raise SystemExit(cli(sys.argv[2:]))
    if sys.argv[1:2] == ['study']:
        from org_study import cli
        raise SystemExit(cli(sys.argv[2:]))
    if sys.argv[1:2] == ['org']:
        from org_rules import cli
        raise SystemExit(cli(sys.argv[2:]))
    # Reserve time for Python process entry, transport flush and shutdown.
    deadline=time.monotonic()+1.75
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['recall','reflect','page','hook','backfill','retry-failed','import-document','import-git','checkpoint-plan','checkpoint-apply','checkpoint-purge','checkpoint-restore','checkpoint-release'])
    parser.add_argument('query',nargs='?')
    parser.add_argument('--name')
    parser.add_argument('--scope')
    parser.add_argument('--as-of')
    parser.add_argument('--history',action='store_true')
    parser.add_argument('--home',default=str(Path.home()/'.codex/services/engineering-memory'))
    parser.add_argument('--source')
    parser.add_argument('--kind',choices=['codex','claude'])
    parser.add_argument('--limit',type=int,default=50)
    parser.add_argument('--after')
    parser.add_argument('--job',action='append')
    parser.add_argument('--reason')
    parser.add_argument('--review')
    parser.add_argument('--drafts')
    parser.add_argument('--fraction',type=float,default=.8)
    parser.add_argument('--lane',choices=['ordinary','fast','count'],default='ordinary')
    parser.add_argument('--owner-operation')
    parser.add_argument('--active-session',action='append',default=[])
    parser.add_argument('--prepare-until',type=float,help=argparse.SUPPRESS)
    args=parser.parse_args()
    if args.action=='hook':
        # The launcher, child and native host all exchange UTF-8 JSON even
        # when the Windows pipe defaults to the user's legacy code page.
        for stream in (sys.stdin, sys.stdout):
            if hasattr(stream, 'reconfigure'):
                stream.reconfigure(encoding='utf-8', errors='strict')
    if args.action=='hook' and args.prepare_until is None:
        prepared=_run_hook(args.home,deadline,args.kind or 'codex')
        print(json.dumps(prepared['output'],ensure_ascii=False),flush=True)
        if prepared['receipt']:
            from resource_client import RemoteRuntime
            RemoteRuntime(args.home).acknowledge_optional_hook(prepared['receipt'],deadline=deadline)
        return
    if args.action=='hook' and os.environ.get('ENGINEERING_HOOK_JOB'):
        from resource_limits import join_worker_budget
        join_worker_budget(os.environ['ENGINEERING_HOOK_JOB'])
    if args.action=='hook':
        payload=json.load(sys.stdin)
        payload.pop("_context_hint",None)
        for field in ('cwd', 'transcript_path'):
            if field in payload:
                value = _native_path(payload[field])
                if value is None and field == 'cwd':
                    print(json.dumps({"output": {}, "receipt": None}), flush=True)
                    return
                if value is not None:
                    payload[field] = value
        if payload.get("hook_event_name")=="SessionStart":
            import sqlite3
            from native_event_stream import begin_hook_window
            try:
                begin_hook_window(args.home,args.kind or "codex",payload)
            except (OSError,sqlite3.Error):
                # Optional memory never blocks startup. The transcript can still
                # establish a generation if the listener was busy here.
                pass
            print(json.dumps({"output":{},"receipt":None}),flush=True)
            return
        from knowledge_events import TOOL_EVENTS,request
        if payload.get("hook_event_name") in TOOL_EVENTS and not request(payload)[0]:
            print(json.dumps({"output":{},"receipt":None}),flush=True)
            return
    from memory_runtime import runtime_from_config
    from canonical import canonical_path
    home=Path(args.home);config=json.loads((home/'config.json').read_text(encoding='utf-8'))
    if args.action.startswith('checkpoint-'):
        from checkpoint_lifecycle import from_config
        engine=from_config(config,home)
        load=lambda path:json.loads(Path(path).read_text(encoding='utf-8'))
        if args.action=='checkpoint-plan':
            result=engine.plan(review=load(args.review) if args.review else {},fraction=args.fraction,
                lane=args.lane,active_sessions=args.active_session)
        elif args.action=='checkpoint-apply':
            if not args.source or not args.drafts:parser.error('Apply requires --source plan and --drafts reviewed summaries')
            result=engine.apply(load(args.source),load(args.drafts))
        elif args.action=='checkpoint-release':result=engine.release(args.query,args.owner_operation,args.reason)
        elif args.action=='checkpoint-restore':result=engine.restore(args.query)
        else:result=engine.purge()
        print(json.dumps(result,ensure_ascii=False));return
    if args.action=='retry-failed':
        from listener import Store
        if not args.job or not args.reason:parser.error('Recovery requires --job IDs and --reason')
        store=Store(home)
        try:print(json.dumps({'requeued':store.retry_jobs(args.job,args.reason),'status':'queued_not_yet_classified'}))
        finally:store.db.close()
        return
    if args.action.startswith('import-'):
        from listener import Store
        from history_import import import_document,import_git
        store=Store(home)
        try:
            if args.action=='import-document':
                if not args.source or not args.scope:parser.error('Document import requires --source and --scope')
                count=import_document(store,args.source,args.scope)
            else:
                if not args.scope:parser.error('Git import requires --scope repository')
                count=import_git(store,args.scope,args.limit,args.after)
            print(json.dumps({'queued':count,'status':'independent_source_review_required' if count else 'no_new_sources',
                              'review':{'workspace':str(canonical_path(args.scope)),'list':'import-sources','resolve':'import-review'}}))
        finally:store.db.close()
        return
    if args.action=='backfill':
        from listener import Store
        if not args.source or not args.kind:
            parser.error('backfill requires --source and --kind')
        source=canonical_path(args.source)
        allowed=[canonical_path(s['path']) for s in config['sources'] if s['kind']==args.kind and s.get('enabled',True)]
        if not any(source.is_relative_to(root) for root in allowed):
            raise ValueError('History source is outside configured local sources')
        store=Store(home)
        try:
            count=0;stats={'queued':0,'filtered':0}
            paths=[source] if source.is_file() else source.rglob('*.jsonl')
            for path in paths:
                if 'subagents' not in path.parts:
                    path=canonical_path(path)
                    if not path.is_relative_to(source if source.is_dir() else source.parent):
                        raise ValueError('History source link escapes the selected import directory')
                    # Explicit history import ignores first-install baseline and event-age cutoff.
                    while True:
                        before=store.db.execute('SELECT offset FROM cursors WHERE path=?',('backfill:'+str(path),)).fetchone()
                        count+=store.backfill(path,args.kind,stats=stats)
                        after=store.db.execute('SELECT offset FROM cursors WHERE path=?',('backfill:'+str(path),)).fetchone()
                        if before and after[0]==before[0] or after[0]>=path.stat().st_size: break
            print(json.dumps({'events_added':count,**stats,'source':str(source),
                              'status':'queued_not_yet_classified' if stats['queued'] else 'history_current'}))
        finally: store.db.close()
        return
    memory=runtime_from_config(config,home)
    try:
        if args.action=='hook':
            if os.environ.get("BRIDGE_ORG_DB") and payload.get("hook_event_name") in ("Stop","TaskCompleted"):
                from org_mcp import Task
                Task().complete(payload)
            # Trust the installed invocation, not client identity or generation
            # supplied in the event. Older installations default to Codex.
            payload.pop('task_id',None)
            payload.pop('context_generation',None)
            payload.pop('_native_codex_hook',None)
            payload['_native_hook_client']=args.kind or 'codex'
            from memory_integration import prepare_hook
            result=prepare_hook(memory,payload,deadline=min(deadline,args.prepare_until))
        elif args.action=='recall':result=memory.recall(args.query,scope=args.scope)
        elif args.action=='reflect':
            from model_synthesis import generator_from_config
            result=memory.reflect(args.query,args.scope,generator_from_config(config,home,memory),as_of=args.as_of,history=args.history)
        else: result=memory.page(args.name or args.query,args.query,args.scope,refresh=True)
        print(json.dumps(result,ensure_ascii=False),flush=True)
    finally:memory.close()

if __name__=='__main__':main()
