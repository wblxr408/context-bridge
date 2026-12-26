"""Explicitly launched, loopback-only workbench; credentials stay on the server."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from copy import copy
from html import escape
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
from starlette.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.routing import Route

from bundle_integrity import (
    IntegrityError,
    default_key_path,
    load_or_create_hmac_key,
    verify_bundle,
)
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
MAX_VERIFY_BODY_BYTES = 262144
WORKBENCH_SESSION_COOKIE = 'cb_wb_session'
A2ABREAK_BASELINE_LABEL = 'v2.0 (experimental)'


def _authority(origin):
    parsed = urlsplit(origin)
    host = parsed.hostname
    if parsed.scheme != 'http' or host not in {'127.0.0.1', 'localhost', '::1'}:
        raise ValueError('Expected an HTTP loopback origin')
    authority = '[::1]' if host == '::1' else host
    if parsed.port not in (None, 80):
        authority += f':{parsed.port}'
    if parsed.port == 0 or origin != 'http://' + authority:
        raise ValueError('Expected a canonical loopback origin')
    return authority


def _signed_bytes(body, name, *, required=False):
    keys = [key for key in (name, name + '_b64', name + '_bytes_b64') if key in body]
    if not keys and not required:
        return None
    if len(keys) != 1 or not isinstance(body[keys[0]], str):
        raise ValueError(f'Provide exactly one raw {name} string or {name}_bytes_b64')
    value = body[keys[0]]
    return value.encode('utf-8') if keys[0] == name else base64.b64decode(value, validate=True)


def _has_forbidden_caller_headers(request) -> str | None:
    """Reject MCP protocol or agent/automated callers on human-only workbench boundaries."""
    if request.headers.get('mcp-protocol-version'):
        return 'mcp_caller_forbidden'
    if request.headers.get('x-agent-id'):
        return 'agent_caller_forbidden'
    for role_header in ('x-caller-role', 'x-bridge-actor'):
        role_val = (request.headers.get(role_header) or '').strip()
        if role_val:
            prefix = role_val.split(':', 1)[0].strip().casefold()
            if role_val.casefold() in FORBIDDEN_GRANT_ISSUERS or prefix in FORBIDDEN_GRANT_ISSUERS:
                return 'agent_caller_forbidden'
    if (request.headers.get('sec-fetch-site') or '').strip().lower() == 'cross-site':
        return 'cross_site_request_forbidden'
    return None


class LocalBoundary(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        origin = request.app.state.workbench_origin
        origins = request.headers.getlist('origin')
        if (request.headers.getlist('host') != [request.app.state.workbench_host]
                or request.scope['scheme'] != 'http' or (origins and origins != [origin])):
            return JSONResponse({'error': '仅允许本机同源访问。'}, 403)
        path = request.scope['path']
        if path != '/' and not path.startswith('/assets/'):
            mutation = request.method not in ('GET', 'HEAD')
            login = path == '/api/session' and request.method == 'POST'
            error = request.app.state.authorize(request, require_csrf=mutation and not login, login=login)
            if error is not None:
                return error
            if mutation and origins != [origin]:
                return JSONResponse({'error': 'origin_required'}, 403)
        response = await call_next(request)
        response.headers.update({'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store',
            'Content-Security-Policy': "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; font-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"})
        return response


def create_app(
    workflow,
    config_path=None,
    *,
    workbench_origin='http://localhost',
    workbench_token=None,
    csrf_token=None,
    clock=None,
    bundle_hmac_key=None,
    bundle_hmac_key_path=None,
    receipt_predictor=None,
):
    workbench_host = _authority(workbench_origin)
    # A2AB-06 and A2AB-08. This single-operator service owns the grant
    # partition. Neither the issuer nor the owner comes from a request.
    principal = 'workbench:user'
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
    # Rotate at process startup, including when a configured operator token is reused.
    browser_session_cookie = secrets.token_hex(32)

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

    async def index_page(request):
        forbidden = _has_forbidden_caller_headers(request)
        if forbidden is not None:
            return JSONResponse({'error': forbidden}, 403)
        html = (ASSETS / 'index.html').read_text(encoding='utf-8')
        if _valid_session(request):
            csrf_meta = f'<meta name="bridge-csrf-token" content="{escape(effective_csrf_token, quote=True)}">'
            html = html.replace('</head>', csrf_meta + '\n</head>', 1)
        return HTMLResponse(html)

    async def session(request):
        # LocalBoundary requires an explicit operator credential and exact Origin.
        response = JSONResponse({'authenticated': True, 'csrf_token': effective_csrf_token})
        response.set_cookie(WORKBENCH_SESSION_COOKIE, browser_session_cookie, path='/',
                            httponly=True, samesite='strict')
        return response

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

    def _valid_session(request):
        cookie = request.cookies.get(WORKBENCH_SESSION_COOKIE, '')
        return hmac.compare_digest(cookie.encode(), browser_session_cookie.encode())

    def _authorize_human_workbench(request, *, require_csrf, login):
        forbidden = _has_forbidden_caller_headers(request)
        if forbidden:
            return JSONResponse({'error': forbidden}, 403)
        tokens = request.headers.getlist('x-workbench-auth') + request.headers.getlist('x-bridge-workbench-token')
        if tokens:
            authenticated = len(tokens) == 1 and hmac.compare_digest(tokens[0].encode(), effective_auth_token.encode())
        else:
            authenticated = not login and _valid_session(request)
        if not authenticated:
            return JSONResponse({'error': 'workbench_authentication_required'}, 401)
        if require_csrf or not tokens:
            supplied = request.headers.getlist('x-workbench-csrf') + request.headers.getlist('x-csrf-token')
            if len(supplied) != 1 or not hmac.compare_digest(supplied[0].encode(), effective_csrf_token.encode()):
                return JSONResponse({'error': 'csrf_token_invalid'}, 403)
        referer = request.headers.get('referer')
        if referer and not referer.startswith(workbench_origin + '/'):
            return JSONResponse({'error': 'cross_origin_referer_forbidden'}, 403)
        return None

    async def governance_status(request):
        memory, db = _scope_db()
        now = utc_now(clock)
        active_grants = None
        active_once = None
        active_multi = None
        total_grants = None
        recent_allowed = None
        recent_denied = None
        recent_total = None
        nli_cache_entries = None
        nli_cache_stats = None
        scope_db_path = None

        if db is not None:
            with memory.lock:
                scope_db_path = next((r[2] or ':memory:' for r in db.execute('PRAGMA database_list')
                                      if r[1] == 'main'), None)
                tables = {
                    row[0]
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if 'scope_grants' in tables:
                    all_grants = list_scope_grants(db, principal_id=principal, active_only=False, now=now)
                    active_list = [g for g in all_grants if g.get('active')]
                    total_grants = len(all_grants)
                    active_grants = len(active_list)
                    active_once = sum(1 for g in active_list if g.get('grant_mode') == 'once')
                    active_multi = sum(1 for g in active_list if g.get('grant_mode') == 'multi')
                else:
                    total_grants = 0
                    active_grants = 0
                    active_once = 0
                    active_multi = 0

                if 'scope_audit_log' in tables:
                    recent = list_scope_audit(db, principal_id=principal, limit=200)
                    recent_total = len(recent)
                    recent_allowed = sum(1 for e in recent if e.get('decision') == 'allowed_via_grant')
                    recent_denied = sum(1 for e in recent if e.get('decision') == 'denied')
                else:
                    recent_total = 0
                    recent_allowed = 0
                    recent_denied = 0

                if 'nli_memo_cache' in tables:
                    row = db.execute('SELECT COUNT(*) FROM nli_memo_cache').fetchone()
                    nli_cache_entries = int(row[0]) if row is not None else None
                nli_cache_obj = getattr(memory, '_nli_cache', None)
                if nli_cache_obj is not None and hasattr(nli_cache_obj, 'stats'):
                    nli_cache_stats = nli_cache_obj.stats()

        receipt_available = False
        nli_available = False
        try:
            import receipt_verifier as _rv_mod
            _rv_mod._import_receipt_verify()
            receipt_available = True
            nli_available = receipt_predictor is not None or _rv_mod.make_nli_predictor(memory) is not None
        except ImportError:
            receipt_available = False

        return JSONResponse({
            'scope_db_path': scope_db_path,
            'nli_available': nli_available,
            'verify_mode': 'machine' if nli_available else 'offline',
            'active_grants_count': active_grants,
            'active_once_grants_count': active_once,
            'active_multi_grants_count': active_multi,
            'total_grants_count': total_grants,
            'recent_audit_allowed_count': recent_allowed,
            'recent_audit_denied_count': recent_denied,
            'recent_audit_total': recent_total,
            'nli_memo_cache_entries': nli_cache_entries,
            'nli_memo_cache_stats': nli_cache_stats,
            'capabilities': {
                'receipt_verifier': receipt_available,
                'bundle_integrity': True,
                'scope_governance': db is not None,
            },
            'a2abreak_baseline': A2ABREAK_BASELINE_LABEL,
        })

    async def verify_receipt_endpoint(request):
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_VERIFY_BODY_BYTES:
                return JSONResponse({'error': 'payload_too_large'}, 413)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            return JSONResponse({'error': 'invalid_json'}, 400)
        allowed_keys = {'requirements', 'receipt', 'scope', 'sources', 'expected_snapshot', 'offline', 'verify_mode'}
        if not isinstance(body, dict) or set(body) - allowed_keys:
            return JSONResponse({'error': 'invalid_verify_receipt_fields'}, 400)

        ledger = body.get('requirements')
        receipt_payload = body.get('receipt')
        if not isinstance(ledger, dict) or not isinstance(receipt_payload, dict):
            return JSONResponse({'error': 'requirements and receipt must be JSON objects'}, 400)

        scope = body.get('scope')
        if scope is None:
            scope = receipt_payload.get('scope')
        if not isinstance(scope, str) or not scope.strip():
            return JSONResponse({'error': 'scope is required (in body or receipt.scope)'}, 400)

        offline = body.get('offline', True)
        if not isinstance(offline, bool):
            return JSONResponse({'error': 'offline must be a boolean'}, 400)

        verify_mode = body.get('verify_mode', 'machine')
        if verify_mode not in ('machine', 'structural'):
            return JSONResponse({'error': 'verify_mode must be machine or structural'}, 400)

        sources = body.get('sources')
        if sources is not None and not isinstance(sources, dict):
            return JSONResponse({'error': 'sources must be a mapping of path to text'}, 400)

        expected_snapshot = body.get('expected_snapshot')
        if expected_snapshot is not None and not isinstance(expected_snapshot, str):
            return JSONResponse({'error': 'expected_snapshot must be a string'}, 400)

        try:
            from receipt_verifier import ReceiptValidationError, verify_structured_receipt
        except ImportError:
            return JSONResponse({'error': 'receipt_verifier_unavailable'}, 503)

        effective_memory = None if offline else getattr(workflow, 'memory', None)
        effective_predictor = None if offline else receipt_predictor

        try:
            result = verify_structured_receipt(
                ledger,
                scope.strip(),
                receipt_payload,
                sources=sources,
                expected_snapshot=expected_snapshot,
                memory=effective_memory,
                predictor=effective_predictor,
                verify_mode=verify_mode,
            )
        except ImportError:
            return JSONResponse({'error': 'receipt_verifier_unavailable'}, 503)
        except ReceiptValidationError as exc:
            return JSONResponse({'error': str(exc)}, 400)

        if (not offline and verify_mode == 'machine' and not result.get('nli_available')
                and result['status'] == 'machine_unsupported'):
            result.update(status='machine_unavailable', semantic_alignment='machine_unavailable')
            if 'verification' in result:
                result['verification'].update(status='machine_unavailable', semantic_alignment='machine_unavailable')
        return JSONResponse({
            **result,
            'offline': offline,
            'a2abreak_baseline': A2ABREAK_BASELINE_LABEL,
        })

    def _resolve_hmac_key_bytes() -> bytes | None:
        if bundle_hmac_key is not None:
            return bytes(bundle_hmac_key)
        if bundle_hmac_key_path is not None:
            candidate = Path(bundle_hmac_key_path)
            return load_or_create_hmac_key(candidate) if candidate.is_file() else None
        cfg_key_path = (workflow.config or {}).get('bundle_hmac_key_path') if hasattr(workflow, 'config') else None
        if isinstance(cfg_key_path, str) and cfg_key_path.strip():
            candidate = Path(cfg_key_path.strip())
            return load_or_create_hmac_key(candidate) if candidate.is_file() else None
        memory = getattr(workflow, 'memory', None)
        state_path = getattr(memory, 'state', None)
        if state_path is not None:
            candidate = Path(state_path).parent / 'bundle-hmac.key.json'
            return load_or_create_hmac_key(candidate) if candidate.is_file() else None
        fallback = default_key_path()
        return load_or_create_hmac_key(fallback) if fallback.is_file() else None

    async def verify_bundle_hmac_endpoint(request):
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_VERIFY_BODY_BYTES:
                return JSONResponse({'error': 'payload_too_large'}, 413)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            return JSONResponse({'error': 'invalid_json'}, 400)
        allowed_keys = {
            'manifest',
            'manifest_b64',
            'manifest_bytes_b64',
            'signature',
            'receipt',
            'receipt_b64',
            'receipt_bytes_b64',
            'expected_epoch',
            'expected_task_id',
            'expected_snapshot_id',
        }
        if not isinstance(body, dict) or set(body) - allowed_keys:
            return JSONResponse({'error': 'invalid_verify_bundle_fields'}, 400)

        signature = body.get('signature')
        if not isinstance(signature, dict):
            return JSONResponse({'error': 'signature must be a JSON object'}, 400)

        try:
            manifest_bytes = _signed_bytes(body, 'manifest', required=True)
            receipt_bytes = _signed_bytes(body, 'receipt')
        except ValueError:
            return JSONResponse({'error': 'Provide unambiguous raw UTF-8 strings or Base64 bytes.'}, 400)
        for field in ('hmac_sha256', 'bundle_manifest_sha256', 'receipt_sha256'):
            value = signature.get(field)
            if value is not None and (not isinstance(value, str) or not value.isascii()):
                return JSONResponse({'error': 'invalid_signature_field'}, 400)

        expected_epoch = body.get('expected_epoch')
        if expected_epoch is not None and (type(expected_epoch) is not int or expected_epoch < 0):
            return JSONResponse({'error': 'expected_epoch must be a non-negative integer'}, 400)
        expected_task_id = body.get('expected_task_id')
        if expected_task_id is not None and not isinstance(expected_task_id, str):
            return JSONResponse({'error': 'expected_task_id must be a string'}, 400)
        expected_snapshot_id = body.get('expected_snapshot_id')
        if expected_snapshot_id is not None and not isinstance(expected_snapshot_id, str):
            return JSONResponse({'error': 'expected_snapshot_id must be a string'}, 400)

        try:
            key = _resolve_hmac_key_bytes()
        except (IntegrityError, ValueError, OSError) as exc:
            return JSONResponse({'verified': False, 'error': str(exc), 'a2abreak_baseline': A2ABREAK_BASELINE_LABEL}, 200)
        if key is None:
            return JSONResponse({
                'verified': False,
                'error': 'hmac_key_not_configured',
                'a2abreak_baseline': A2ABREAK_BASELINE_LABEL,
            }, 200)

        result = verify_bundle(
            manifest_bytes,
            signature,
            receipt_bytes,
            key=key,
            expected_epoch=expected_epoch,
            expected_task_id=expected_task_id,
            expected_snapshot_id=expected_snapshot_id,
            raise_on_error=False,
        )
        return JSONResponse({**result, 'a2abreak_baseline': A2ABREAK_BASELINE_LABEL})

    async def scope_grants(request):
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
                grants = list_scope_grants(db, principal_id=principal, active_only=active_only, session_id=session_id, now=now)
            return JSONResponse({'grants': grants, 'count': len(grants)})

        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_SCOPE_GRANT_BODY_BYTES:
                return JSONResponse({'error': 'payload_too_large'}, 413)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            return JSONResponse({'error': 'invalid_json'}, 400)
        allowed_keys = {'target_scope', 'grant_mode', 'ttl_seconds', 'session_id', 'bound_scope', 'reason'}
        if isinstance(body, dict) and ('issued_by' in body or 'principal_id' in body):
            return JSONResponse({'error': 'server_owned_identity'}, 403)
        if not isinstance(body, dict) or set(body) - allowed_keys:
            return JSONResponse({'error': 'invalid_scope_grant_fields'}, 400)

        ttl_seconds = body.get('ttl_seconds')
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
            return JSONResponse({'error': 'invalid_ttl_seconds'}, 400)
        if not 0 < ttl_seconds <= MAX_GRANT_DURATION_MINUTES * 60:
            return JSONResponse({'error': 'ttl_seconds_out_of_range'}, 400)

        grant_mode = body.get('grant_mode', 'once')
        target_scope = body.get('target_scope')
        reason = body.get('reason')
        session_id = body.get('session_id')
        bound_scope = body.get('bound_scope')
        if not isinstance(grant_mode, str) or (bound_scope is not None and not isinstance(bound_scope, str)):
            return JSONResponse({'error': 'invalid_grant_binding'}, 400)
        if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
            return JSONResponse({'error': 'invalid_session_id'}, 400)

        try:
            with memory.lock:
                grant = issue_scope_grant(
                    db,
                    target_scope,
                    duration_minutes=float(ttl_seconds) / 60.0,
                    issued_by=principal,
                    principal_id=principal,
                    require_bound_context=True,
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
        memory, db = _scope_db()
        if db is None:
            return JSONResponse({'error': 'scope_storage_unavailable'}, 503)
        grant_id = request.path_params['grant_id']
        now = utc_now(clock)
        with memory.lock:
            result = revoke_scope_grant(db, grant_id, principal_id=principal, now=now)
        if not result.get('revoked'):
            return JSONResponse({'error': 'grant_not_found', 'grant_id': grant_id}, 404)
        return JSONResponse(result, 200)

    async def scope_audit(request):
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
            entries = list_scope_audit(db, principal_id=principal, limit=limit, decision=decision, bound_scope=bound_scope)
        return JSONResponse({'entries': entries, 'count': len(entries)})

    app = Starlette(routes=[Route('/', index_page), Route('/assets/{name}', asset),
        Route('/api/session', session, methods=['POST']),
        Route('/api/settings', settings),
        Route('/api/governance-status', governance_status, methods=['GET']),
        Route('/api/verify-receipt', verify_receipt_endpoint, methods=['POST']),
        Route('/api/verify-bundle-hmac', verify_bundle_hmac_endpoint, methods=['POST']),
        Route('/api/tasks', tasks, methods=['GET', 'POST']),
        Route('/api/tasks/{task_id}', read_task), Route('/api/tasks/{task_id}/progress', progress),
        Route('/api/tasks/{task_id}/rebind', resume, methods=['POST']),
        Route('/api/tasks/{task_id}/resume', resume, methods=['POST']),
        Route('/api/scope-grants', scope_grants, methods=['GET', 'POST']),
        Route('/api/scope-grants/{grant_id}', delete_scope_grant, methods=['DELETE']),
        Route('/api/scope-audit', scope_audit, methods=['GET'])], lifespan=lifespan)
    app.state.workbench_host = workbench_host
    app.state.workbench_origin = workbench_origin
    app.state.authorize = _authorize_human_workbench
    app.state.workbench_token = effective_auth_token
    app.state.csrf_token = effective_csrf_token
    app.add_middleware(LocalBoundary)
    return app
