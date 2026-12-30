"""Versioned public discovery only. Neither call inputs nor results are persisted."""
import hashlib
import json
import os
from pathlib import Path
import sys
import uuid

from resource_client import CodexConnection, OwnerOffline, rpc

_MAX_BYTES = 256 * 1024
_PUBLIC = frozenset("""
bm_context bm_delete bm_edit bm_find bm_list bm_man bm_move bm_project bm_read
bm_schema bm_search bm_write memory_governance memory_knowledge_page memory_recall
memory_reflect memory_write_status
""".split())
_PROTOCOL = '2024-11-05'
_PENDING = {'code': -32049, 'message': 'Native discovery pending'}


def _validate(init, page):
    if (not isinstance(init, dict) or set(init) - {'protocolVersion','serverInfo','capabilities','instructions'}
            or init.get('protocolVersion') != _PROTOCOL or not isinstance(init.get('serverInfo'), dict)
            or any(not isinstance(init['serverInfo'].get(k), str) or not init['serverInfo'][k]
                   for k in ('name', 'version'))
            or not isinstance(init.get('capabilities'), dict)
            or not isinstance(init['capabilities'].get('tools'), dict)
            or not isinstance(page, dict) or page.keys() != {'tools'}
            or not isinstance(page['tools'], list) or len(page['tools']) != len(_PUBLIC)):
        raise ValueError('Expected a single complete public catalog')
    names = set()
    for tool in page['tools']:
        if (not isinstance(tool, dict) or not isinstance(tool.get('name'), str)
                or not isinstance(tool.get('inputSchema'), dict) or tool['inputSchema'].get('type') != 'object'):
            raise ValueError('Invalid tool declaration')
        names.add(tool['name'])
    if names != _PUBLIC:
        raise ValueError('Unexpected public tool inventory')


def _query(home, session, method, *, codex=None):
    params = {} if method == 'tools/list' else dict(
        protocolVersion=_PROTOCOL, capabilities={}, clientInfo=dict(name='codex-catalog', version='1'))
    identity = uuid.uuid4().hex
    request = dict(jsonrpc='2.0', method=method, id=identity, params=params)
    reply = rpc(home, request, session=session, codex=codex)
    if (not isinstance(reply, dict) or reply.get('jsonrpc') != '2.0' or reply.get('id') != identity
            or 'error' in reply or not isinstance(reply.get('result'), dict)):
        raise ValueError('Public discovery unavailable')
    return reply['result']


def export(home, python, target):
    """Capture only public MCP results from the authenticated local owner, once per release."""
    home, python = Path(home), Path(python)
    if not home.is_absolute() or not python.is_absolute():
        raise ValueError('Expected absolute home and interpreter')
    session = dict(session_id=uuid.uuid4().hex, scope=None)
    init = _query(home, session, 'initialize')
    page = _query(home, session, 'tools/list')
    _validate(init, page)
    data = json.dumps(dict(format=1, home=home.as_posix(), python=python.as_posix(), initialize=init, list=page),
                      ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    if len(data) > _MAX_BYTES:
        raise ValueError('Public catalog exceeds size budget')
    with Path(target).open('xb') as out:
        out.write(data)
    return hashlib.sha256(data).hexdigest()


def load(home):
    """Revalidate the fixed native entry's pin before handing off to the Python roots path."""
    location = os.environ.pop('ENGINEERING_CODEX_CATALOG', '')
    digest = os.environ.pop('ENGINEERING_CODEX_CATALOG_SHA256', '')
    path = Path(location)
    if len(digest) != 64 or not path.is_absolute() or path.name != 'codex-tools.json':
        return None
    try:
        with path.open('rb') as source:
            data = source.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES or hashlib.sha256(data).hexdigest() != digest:
            return None
        bundle = json.loads(data.decode('utf-8'))
        if (not isinstance(bundle, dict) or bundle.keys() != {'format','home','python','initialize','list'}
                or type(bundle['format']) is not int or bundle['format'] != 1
                or bundle['home'] != Path(home).as_posix()
                or bundle['python'] != Path(sys.executable).as_posix()):
            return None
        _validate(bundle['initialize'], bundle['list'])
        return Catalog(bundle['initialize'], bundle['list'])
    except (OSError, ValueError, RecursionError):
        return None


def _owner(home):
    try:
        return (Path(home) / 'resource-endpoint.json').read_bytes()
    except FileNotFoundError:
        return None


def _matches(result, expected):
    # Comparing dicts directly would let a boolean silently replace a numeric bound.
    return json.dumps(result, sort_keys=True, allow_nan=False) == json.dumps(expected, sort_keys=True, allow_nan=False)


class Catalog:
    """Owned by the public FIFO. Any speculative descriptor must be confirmed before dispatch."""
    def __init__(self, init, page):
        self.expected = {'initialize': init, 'tools/list': page}
        self.provisional = False
        self.pending_init = False
        self.reload = False
        self.enabled = True
        self.verified = None

    def discover(self, home, message, session):
        method, identity = message['method'], message['id']
        params = message.get('params', {})
        if not self.enabled or not isinstance(params, dict) or params.get('cursor') is not None:
            reply = rpc(home, message, session=session, connect_wait=.35)
        else:
            probe = dict(message, _engineering_discovery_if_ready=True)
            try:
                reply = rpc(home, probe, session=session, timeout=.12, connect_wait=.12)
            except (OwnerOffline, TimeoutError, ConnectionError):
                reply = dict(jsonrpc='2.0', id=identity, error=_PENDING)
            except Exception:
                self.enabled = False
                raise
            if (reply == dict(jsonrpc='2.0', id=identity, error=_PENDING)
                    and type(reply['id']) is type(identity)):
                self.provisional = True
                if method == 'initialize':
                    self.pending_init = True
                self.verified = None
                return dict(jsonrpc='2.0', id=identity, result=self.expected[method])
        if (not isinstance(reply, dict) or reply.get('id') != identity or reply.get('jsonrpc') != '2.0'
                or type(reply.get('id')) is not type(identity)
                or ('result' in reply) == ('error' in reply)):
            self.enabled = False
            raise ValueError('Malformed discovery reply')
        if not isinstance(params, dict) or params.get('cursor') is not None:
            return reply
        if 'error' in reply:
            self.enabled = False
            return reply
        result = reply['result']
        if not isinstance(result, dict):
            self.enabled = False
            raise ValueError('Malformed discovery result')
        if not _matches(result, self.expected[method]):
            # A live catalog supersedes a staged page. Never fall back to the previous release again.
            self.enabled = False
        if method == 'tools/list':
            tools = result.get('tools')
            if not isinstance(tools, list) or any(t.get('name') in ('memory_event','rail_event') for t in tools):
                raise ValueError('Invalid live discovery')
            self.provisional = False
        return reply

    def confirm(self, home, session, *, connection=None):
        if self.reload:
            raise ValueError('Server changed, initialize a new session')
        if not self.provisional and not self.pending_init:
            return
        if self.provisional and not self.enabled:
            raise ValueError('Refresh discovery before calling')
        before = _owner(home)
        if before is not None and before == self.verified:
            return before
        # A live tools/list only supersedes the staged page. It cannot
        # validate the server identity or negotiated capabilities.
        if connection is None:
            connection = CodexConnection()
        for method in (self.expected if self.provisional else ('initialize',)):
            try:
                result = _query(home, session, method, codex=connection)
            except ValueError:
                self.enabled = False
                raise
            if not _matches(result, self.expected[method]):
                self.enabled = False
                if method == 'initialize':
                    self.reload = True
                    raise ValueError('Server changed, initialize a new session')
                raise ValueError('Catalog changed, refresh discovery before calling')
            if _owner(home) != connection.owner:
                raise OwnerOffline('Owner changed during discovery')
        self.verified = connection.owner
        return self.verified
