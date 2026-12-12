"""Explicitly launched, loopback-only workbench; credentials stay on the server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from copy import copy
from threading import RLock
import json
from pathlib import Path
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

ASSETS = Path(__file__).resolve().parent / 'workbench'


class LocalBoundary(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        host = request.headers.get('host', '')
        origin = request.headers.get('origin')
        try:
            local = urlsplit('http://' + host).hostname in {'127.0.0.1', 'localhost', '::1'}
        except ValueError:
            local = False
        if not local or (origin and origin != str(request.base_url).rstrip('/')):
            return JSONResponse({'error': '仅允许本机同源访问。'}, 403)
        response = await call_next(request)
        response.headers.update({'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store',
            'Content-Security-Policy': "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; font-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"})
        return response


def create_app(workflow, config_path=None):
    # One worker avoids contention with this single-user SQLite connection.
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bridge-workbench')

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

    app = Starlette(routes=[Route('/', asset), Route('/assets/{name}', asset),
        Route('/api/settings', settings), Route('/api/tasks', tasks, methods=['GET', 'POST']),
        Route('/api/tasks/{task_id}', read_task), Route('/api/tasks/{task_id}/progress', progress),
        Route('/api/tasks/{task_id}/rebind', resume, methods=['POST']),
        Route('/api/tasks/{task_id}/resume', resume, methods=['POST'])], lifespan=lifespan)
    app.add_middleware(LocalBoundary)
    return app
