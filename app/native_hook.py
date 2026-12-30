"""One authenticated command/response and an optional connection-bound flush."""
from pathlib import Path
import sqlite3
import time

from knowledge_events import for_transport
from memory_cli import _native_path
from resource_client import receive, send, MAX_RESPONSE

_EVENTS = {'SessionStart','UserPromptSubmit','PostCompact','PreToolUse','PostToolUse','PostToolUseFailure'}


def clean(event):
    if not isinstance(event, dict) or event.get('hook_event_name') not in _EVENTS:
        raise ValueError('Unsupported native hook event')
    payload = dict(event)
    for key in ('_context_hint','_native_hook_client','_native_codex_hook','task_id','context_generation'):
        payload.pop(key, None)
    for key in ('cwd','transcript_path'):
        if key == 'transcript_path' and payload.get(key) is None:
            payload.pop(key,None)
            continue
        if key in payload:
            value = _native_path(payload[key])
            if not isinstance(value,str):
                raise ValueError('Invalid native path')
            payload[key] = value
    if not Path(payload.get('cwd','')).is_absolute():
        raise ValueError('Missing native workspace')
    return payload


def _begin_window(owner, client, payload):
    from native_event_stream import begin_hook_window
    try:
        reader=owner.context_reader(payload)
        if reader and reader.lock.acquire(timeout=.65):
            try:
                if not owner.stopping.is_set():
                    reader._receipt_buffer.begin_window(client,payload)
            finally:
                reader.lock.release()
        else:
            begin_hook_window(owner.home,client,payload)
    except (OSError,sqlite3.Error):
        pass


def prepare(owner, params):
    client = params.get('client')
    name = params.get('binding','')
    rail_only = params.get('rail_only',False)
    if (client not in ('codex','claude') or not isinstance(name,str) or type(rail_only) is not bool
            or not name and rail_only or owner.stopping.is_set()):
        raise ValueError('Invalid native client')
    payload = clean(params['payload'])
    deadline = time.monotonic()+1.55

    def fetch(event):
        # A catalog writer can briefly block retrieval. Retry only a known
        # pre-delivery miss, outside the catalog lock, on the original budget.
        # Never replay an ambiguous transport, an ACK or an entire Rail event.
        for pause in (0, .02, .06):
            if pause:
                if deadline - time.monotonic() < pause + .12 or owner.stopping.wait(pause):
                    break
            response = owner.execute({'id':1,'method':'engineering/prepare_hook',
                'params':{'payload':event,'max_chars':6000,'deadline':deadline}})
            result = response['result']['structuredContent']['result']
            if result.get('deferred') != 'source_busy' or result.get('receipt') or result.get('output'):
                break
        return result

    if name:
        from contextrail.resident import dispatch, installed
        def active():
            route = owner.config.get('native_bindings',{}).get(name)
            if route is None:
                # Managed runtime activations replace and roll back this section
                # together with the pinned Rail release and registry.
                settings = owner.config.get('knowledge_context') or {}
                route = settings.get('native_bindings',{}).get(name)
            if route is None:
                route = installed(owner.config.get('native_user_root',Path.home()),owner.home,name,client)
            return route
        route = active()
        if (not isinstance(route,dict) or route.get('client') != client or route.get('rail_only') is not rail_only
                or not Path(route['workspace']).is_absolute()):
            raise PermissionError('Unregistered client or workspace')
        # Only the service environment may supply code. No sys.path changes,
        # commands, registry paths or memory homes from a hook or MCP request.
        if (payload['hook_event_name']=='SessionStart' and route.get('joint_start') is True
                and route.get('replaces_bridge') is True and not rail_only):
            # The user window spans workspaces. Only the original scoped
            # dispatch below may attempt a task recovery or acknowledge it.
            _begin_window(owner,client,payload)
        if Path(payload['cwd']).resolve().is_relative_to(Path(route['workspace']).resolve()):
            delivery = (dict(route, mcp_inline_units=10000)
                        if client=='codex' and params.get('mcp') is True else route)
            result = dispatch(delivery, owner.home, payload, fetch)
            if result is not None:
                output, callback = result
                if callback is None:
                    return result
                def confirm(ack):
                    return active()==route and callback(ack)
                return output, confirm
        if not route.get('replaces_bridge') or payload['hook_event_name']!='UserPromptSubmit':
            return {},None

    event = payload['hook_event_name']
    if event == 'SessionStart':
        _begin_window(owner,client,payload)
        return {},None
    if event == 'PostCompact':
        return {},None
    payload['_native_hook_client'] = client
    data = for_transport(payload)
    if not data:
        return {},None
    result = fetch(data)
    receipt = result.get('receipt')
    return result['output'], (lambda ack: ack(receipt)) if receipt else None


def serve(owner, conn, params):
    if owner.hook_catalog is None:
        send(conn, {'fallback':True}, MAX_RESPONSE)
        return
    if isinstance(params,dict) and params.get('binding'):
        try:
            from contextrail.resident import dispatch
        except ImportError:
            send(conn, {'fallback':True}, MAX_RESPONSE)
            return
    try:
        output, flushed = prepare(owner,params)
    except Exception:
        # Do not disclose paths, data or backend errors over the hook wire.
        send(conn, {'broker_error':'Native hook refused'}, MAX_RESPONSE)
        return
    send(conn, {'output':output, 'ack':flushed is not None}, MAX_RESPONSE)
    if flushed is None:
        return
    conn.settimeout(1.5)
    confirm = receive(conn,128)
    if confirm != {'flushed':True} or confirm['flushed'] is not True or owner.stopping.is_set():
        return

    def ack(receipt):
        response = owner.execute({'id':1,'method':'engineering/ack_context','params':{'receipt':receipt}})
        return response['result']['structuredContent']['result']['acknowledged']

    try:
        accepted = flushed(ack)
    except Exception:
        accepted = False
    send(conn, {'acknowledged':accepted}, MAX_RESPONSE)
