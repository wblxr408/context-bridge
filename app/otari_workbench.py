"""Explicitly launched, loopback-only workbench; credentials stay on the server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from copy import copy
import hmac
import json
import os
from pathlib import Path
import secrets
from threading import RLock
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from session_scope import (
    FORBIDDEN_GRANT_ISSUERS,
    MAX_GRANT_DURATION_MINUTES,
    issue_scope_grant,
    list_scope_grants,
    read_scope_audit as list_scope_audit,
    revoke_scope_grant,
    utc_now,
)

ASSETS = Path(__file__).resolve().parent / 'workbench'
MAX_SCOPE_GRANT_BODY_BYTES = 16384


def _is_loopback_host(host: str) -> bool:
    try:
        return urlsplit('http://' + host).hostname in {'127.0.0.1', 'localhost', '::1'}
    except ValueError:
        return False


class LocalBoundary(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        host = request.headers.get('host', '')
        origin = request.headers.get('origin')
        local = _is_loopback_host(host)
        if not local or (origin and origin != str(request.base_url).rstrip('/')):
            return JSONResponse({'error': '仅允许本机同源访问。'}, 403)
        response = await call_next(request)
        response.headers.update({'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store',
            'Content-Security-Policy': "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; font-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"})
        return response


def create_app(workflow, config_path=None, *, workbench_token=None, csrf_token=None, clock=None):
    # One worker avoids contention with this single-user SQLite connection.
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bridge-workbench')

    env_token = os.environ.get('BRIDGE_WORKBENCH_TOKEN', '')
    effective_auth_token = (
        workbench_token
        if isinstance(workbench_token, str) and len(workbench_token) >= 16
        else (env_token if len(env_token) >= 16 else secrets.token_hex(32))
    )
    effective_csrf_token = (
        csrf_token
        if isinstance(csrf_token, str) and len(csrf_token) >= 16
        else secrets.token_hex(24)
    )

    queued = set()
    queue_lock = RLock()

    def enqueue(task):
        task_id = task['id']
        with queue_lock:
            if task_id in queued:
                return JSONResponse({'error': '任务已经入队。'}, 409)
            queued.add(task_id)
            try:
                future = pool.submit(workflow.run, task_id)
            except Exception:
                queued.discard(task_id)
                raise
            def done(_):
                with queue_lock:
                    queued.discard(task_id)
            future.add_done_callback(done)
        return JSONResponse({'id': task_id, 'status': 'pending'}, 202,
                            background=BackgroundTask(future.result))

    @asynccontextmanager
    async def lifespan(app):
        yield
        pool.shutdown(wait=True)

    async def read_task(request):
        try:
            return JSONResponse(workflow.get(request.path_params['task_id']))
        except KeyError:
            return JSONResponse({'error': '任务不存在。'}, 404)

    async def progress(request):
        try:
            return JSONResponse(workflow.progress(request.path_params['task_id']))
        except KeyError:
            return JSONResponse({'error': '任务不存在。'}, 404)

    async def tasks(request):
        if request.method == 'GET':
            params = request.query_params
            if not params:
                return JSONResponse(workflow.list())
            try:
                limit = int(params.get('limit', 30))
                if not 1 <= limit <= 100:
                    raise ValueError
                page = workflow.page(limit=limit, cursor=params.get('cursor'), status=params.get('status'))
                return JSONResponse(page)
            except (TypeError, ValueError):
                return JSONResponse({'error': '无效的任务筛选条件或分页参数。'}, 400)
        try:
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 65536:
                    return JSONResponse({'error': '输入过长，请缩短对话原文。'}, 413)
            value = json.loads(raw)
            if not isinstance(value, dict) or set(value) - {'query', 'scope', 'web', 'analyze', 'event', 'mcp', 'source_policy', 'evidence_task_id'}:
                raise ValueError('Unknown task fields')
            task = workflow.create(**value)
        except (ValueError, TypeError):
            return JSONResponse({'error': '请填写问题，并检查输入格式。'}, 400)
        return enqueue(task)

    async def resume(request):
        try:
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 32768:
                    return JSONResponse({'error': '请求过长。'}, 413)
            if raw and json.loads(raw) != {}:
                raise ValueError
        except ValueError:
            return JSONResponse({'error': '请勿通过浏览器传入任务配置。'}, 400)
        task_id = request.path_params['task_id']
        try:
            with queue_lock:
                if task_id in queued:
                    return JSONResponse({'error': '任务已经入队。'}, 409)
                task = workflow.get(task_id)
                if request.url.path.endswith('/rebind'):
                    if task['status'] != 'paused' or task.get('resume_reason') != 'configuration':
                        return JSONResponse({'error': '仅未派发且缺配置的暂停任务可重新绑定。'}, 409)
                    bound = copy(workflow)
                    if config_path is not None:
                        bound.config = json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
                        if not isinstance(bound.config, dict):
                            raise ValueError
                    task = bound.rebind(task_id)
                if not task.get('can_resume'):
                    return JSONResponse({'error': '任务当前不可继续，请刷新并查看暂停原因。'}, 409)
                return enqueue(task)
        except KeyError:
            return JSONResponse({'error': '任务不存在。'}, 404)
        except (OSError, ValueError, TypeError, AttributeError):
            return JSONResponse({'error': '无法重新绑定，请检查启动配置中的模型和 MCP 服务器。'}, 409)

    async def settings(request):
        import os
        otari = workflow.config.get('otari', {})
        return JSONResponse({'credential_ready': bool(os.environ.get(otari.get('api_key_env', 'OTARI_API_KEY'))),
            'models': otari.get('models', {}),
            'official_domains': workflow.config.get('research', {}).get('official_domains', []),
            'mcp_ready': bool(workflow.config.get('research', {}).get('mcp_server_ids'))})

    async def asset(request):
        name = request.path_params.get('name', 'index.html')
        if name not in {'index.html', 'app.css', 'app.js', 'dashboard-data.js', 'BridgeDisplay.ttf',
                        'Poppins-Regular.ttf', 'Poppins-SemiBold.ttf', 'RobotoMono.ttf'}:
            return JSONResponse({'error': 'Not found'}, 404)
        return FileResponse(ASSETS / name)

    def _scope_db():
        memory = getattr(workflow, 'memory', None)
        db = getattr(memory, 'db', None)
        if db is None:
            return None, None
        return memory, db

    def _authorize_human_workbench(request, *, require_csrf=False):
        """Enforce authenticated human-only local workbench boundary (A2AB-06 / A2AB-08)."""
        # Explicitly reject MCP protocol or agent/automated callers.
        if request.headers.get('mcp-protocol-version'):
            return JSONResponse({'error': 'mcp_caller_forbidden'}, 403)
        if request.headers.get('x-agent-id'):
            return JSONResponse({'error': 'agent_caller_forbidden'}, 403)
        for role_header in ('x-caller-role', 'x-bridge-actor'):
            role_val = (request.headers.get(role_header) or '').strip()
            if role_val:
                prefix = role_val.split(':', 1)[0].strip().casefold()
                if role_val.casefold() in FORBIDDEN_GRANT_ISSUERS or prefix in FORBIDDEN_GRANT_ISSUERS:
                    return JSONResponse({'error': 'agent_caller_forbidden'}, 403)

        supplied_auth = (
            request.headers.get('x-workbench-auth')
            or request.headers.get('x-bridge-workbench-token')
            or ''
        )
        if not supplied_auth or not hmac.compare_digest(
            supplied_auth.encode('utf-8'), effective_auth_token.encode('utf-8')
        ):
            return JSONResponse({'error': 'workbench_authentication_required'}, 401)

        if require_csrf:
            supplied_csrf = (
                request.headers.get('x-workbench-csrf')
                or request.headers.get('x-csrf-token')
                or ''
            )
            if not supplied_csrf or not hmac.compare_digest(
                supplied_csrf.encode('utf-8'), effective_csrf_token.encode('utf-8')
            ):
                return JSONResponse({'error': 'csrf_token_invalid'}, 403)
            referer = request.headers.get('referer')
            if referer:
                parsed_ref = urlsplit(referer)
                if parsed_ref.hostname not in {'127.0.0.1', 'localhost', '::1'}:
                    return JSONResponse({'error': 'cross_origin_referer_forbidden'}, 403)
        return None

    async def scope_grants(request):
        auth_err = _authorize_human_workbench(request, require_csrf=(request.method == 'POST'))
        if auth_err is not None:
            return auth_err
        memory, db = _scope_db()
        if db is None:
            return JSONResponse({'error': 'scope_storage_unavailable'}, 503)
        now = utc_now(clock)

        if request.method == 'GET':
            params = request.query_params
            active_raw = params.get('active_only', '').strip().lower()
            active_only = active_raw in {'1', 'true', 'yes'}
            session_id = params.get('session_id') or None
            with memory.lock:
                grants = list_scope_grants(db, active_only=active_only, session_id=session_id, now=now)
            return JSONResponse({'grants': grants, 'count': len(grants)})

        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_SCOPE_GRANT_BODY_BYTES:
                return JSONResponse({'error': 'payload_too_large'}, 413)
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeError):
            return JSONResponse({'error': 'invalid_json'}, 400)
        allowed_keys = {'target_scope', 'grant_mode', 'ttl_seconds', 'session_id', 'bound_scope', 'reason', 'issued_by'}
        if not isinstance(body, dict) or set(body) - allowed_keys:
            return JSONResponse({'error': 'invalid_scope_grant_fields'}, 400)

        issued_by = body.get('issued_by', 'workbench:user')
        if not isinstance(issued_by, str) or not issued_by.strip():
            return JSONResponse({'error': 'invalid_issuer'}, 400)
        issuer_clean = issued_by.strip()
        issuer_prefix = issuer_clean.split(':', 1)[0].strip().casefold()
        if issuer_clean.casefold() in FORBIDDEN_GRANT_ISSUERS or issuer_prefix in FORBIDDEN_GRANT_ISSUERS:
            return JSONResponse({'error': 'agent_self_issue_forbidden'}, 403)

        ttl_seconds = body.get('ttl_seconds')
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
            return JSONResponse({'error': 'invalid_ttl_seconds'}, 400)
        if ttl_seconds <= 0 or ttl_seconds > MAX_GRANT_DURATION_MINUTES * 60:
            return JSONResponse({'error': 'ttl_seconds_out_of_range'}, 400)

        grant_mode = body.get('grant_mode', 'once')
        target_scope = body.get('target_scope')
        reason = body.get('reason')
        session_id = body.get('session_id')
        bound_scope = body.get('bound_scope')
        if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
            return JSONResponse({'error': 'invalid_session_id'}, 400)

        try:
            with memory.lock:
                grant = issue_scope_grant(
                    db,
                    target_scope,
                    duration_minutes=float(ttl_seconds) / 60.0,
                    issued_by=issuer_clean,
                    reason=reason or '',
                    session_id=session_id,
                    bound_scope=bound_scope,
                    grant_mode=grant_mode,
                    now=now,
                )
        except ValueError as exc:
            return JSONResponse({'error': str(exc)}, 400)
        return JSONResponse({**grant, 'ttl_seconds': ttl_seconds}, 201)

    async def delete_scope_grant(request):
        auth_err = _authorize_human_workbench(request, require_csrf=True)
        if auth_err is not None:
            return auth_err
        memory, db = _scope_db()
        if db is None:
            return JSONResponse({'error': 'scope_storage_unavailable'}, 503)
        grant_id = request.path_params['grant_id']
        now = utc_now(clock)
        with memory.lock:
            result = revoke_scope_grant(db, grant_id, now=now)
        if not result.get('revoked'):
            return JSONResponse({'error': 'grant_not_found', 'grant_id': grant_id}, 404)
        return JSONResponse(result, 200)

    async def scope_audit(request):
        auth_err = _authorize_human_workbench(request, require_csrf=False)
        if auth_err is not None:
            return auth_err
        memory, db = _scope_db()
        if db is None:
            return JSONResponse({'error': 'scope_storage_unavailable'}, 503)
        params = request.query_params
        try:
            limit = int(params.get('limit', 100))
            if not 1 <= limit <= 1000:
                raise ValueError
        except (TypeError, ValueError):
            return JSONResponse({'error': 'invalid_limit'}, 400)
        decision = params.get('decision') or None
        if decision is not None and decision not in {'denied', 'allowed_via_grant'}:
            return JSONResponse({'error': 'invalid_decision_filter'}, 400)
        bound_scope = params.get('bound_scope') or None
        with memory.lock:
            entries = list_scope_audit(db, limit=limit, decision=decision, bound_scope=bound_scope)
        return JSONResponse({'entries': entries, 'count': len(entries)})

    app = Starlette(routes=[Route('/', asset), Route('/assets/{name}', asset),
        Route('/api/settings', settings), Route('/api/tasks', tasks, methods=['GET', 'POST']),
        Route('/api/tasks/{task_id}', read_task), Route('/api/tasks/{task_id}/progress', progress),
        Route('/api/tasks/{task_id}/rebind', resume, methods=['POST']),
        Route('/api/tasks/{task_id}/resume', resume, methods=['POST']),
        Route('/api/scope-grants', scope_grants, methods=['GET', 'POST']),
        Route('/api/scope-grants/{grant_id}', delete_scope_grant, methods=['DELETE']),
        Route('/api/scope-audit', scope_audit, methods=['GET'])], lifespan=lifespan)
    app.state.workbench_token = effective_auth_token
    app.state.csrf_token = effective_csrf_token
    app.add_middleware(LocalBoundary)
    return app
