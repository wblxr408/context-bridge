"""Authenticated HTTP MCP over an explicit, curated source publication list."""
import hmac
import json
import os
from collections import OrderedDict
from contextlib import ExitStack
from uuid import uuid4

from memory_runtime import scope_key, tokens
from otari_evidence import bounded_document


class PublishedSources:
    def __init__(self, memory, settings):
        self.memory = memory
        self.scope = settings.get('scope')
        self.allowed = set(settings.get('permalinks', []))
        self._legacy_heads = OrderedDict()
        if not isinstance(self.scope, str) or not self.scope.strip():
            raise ValueError('Remote MCP requires an explicit publication scope')

    def _legacy_revision(self, note):
        # Standalone Otari predates NoteCatalog. Remember only recently published
        # versions in this server. Eviction or restart requires a fresh first page.
        key = note['permalink']
        previous = self._legacy_heads.pop(key, None)
        original = (note['path'], note['title'], note['content'])
        revision = previous[1] if previous and previous[0] == original else uuid4().hex
        self._legacy_heads[key] = original, revision
        while len(self._legacy_heads) > 32:self._legacy_heads.popitem(last=False)
        return revision

    def sources(self, *, citation=None, start=0, limit=60000):
        # Bind body, permission and revision to one catalog snapshot. A restored
        # timestamp can conceal an edit, so re-read only the published candidates.
        if citation is not None and citation not in self.allowed:
            return []
        selected={citation} if citation is not None else self.allowed
        with self.memory.lock, ExitStack() as snapshot:
            found = []
            catalog=getattr(self.memory,'catalog',None)
            if catalog is not None:
                snapshot.enter_context(catalog.transaction())
                snapshot.enter_context(self.memory._catalog_read())
                paths=[binding['path'] for binding in catalog.bindings(selected)]
                if paths:catalog.synchronize(paths,verify=True)
            for note in self.memory.notes():
                if (note['permalink'] in self.allowed and (citation is None or citation==note['permalink'])
                        and scope_key(note['scope']) == scope_key(self.scope)):
                    revision=catalog.source_version(note['path']) if catalog is not None else self._legacy_revision(note)
                    found.append({'citation': note['permalink'], 'title': note['title'],
                        **bounded_document(note['content'],note['permalink'],revision=revision,start=start,limit=limit)})
            # Only explicitly published immutable web revisions are eligible.
            table = self.memory.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='otari_sources'").fetchone()
            if table:
                for row in self.memory.db.execute('SELECT body FROM otari_sources'):
                    source = json.loads(row[0])
                    if source['permalink'] in self.allowed and (citation is None or citation==source['permalink']):
                        found.append({'citation': source['permalink'], 'title': source['title'],
                            **bounded_document(source['excerpt'],source['permalink'],revision=str(source['revision']),
                                              start=start,limit=limit)})
            return found

    def read(self, citation, revision=None, *, start=0, limit=60000):
        source = next(iter(self.sources(citation=citation,start=start,limit=limit)), None)
        if source is None:
            raise ValueError('Source is unavailable in this publication')
        if (start and not revision) or (revision is not None and revision!=source['revision']):
            raise ValueError('Source changed; request its current revision before reading')
        return source


def create_mcp_app(memory, config):
    from mcp.server import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp.types import ToolAnnotations
    from starlette.responses import JSONResponse
    settings = config.get('remote_mcp') or {}
    catalog = PublishedSources(memory, settings)
    secret = os.environ.get(settings.get('token_env', 'BRIDGE_MCP_TOKEN'), '')
    if len(secret) < 12:
        raise ValueError('Set a separate MCP bearer token of at least 12 characters')
    server = MCPServer('Bridge published evidence')
    readonly = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    @server.tool(annotations=readonly)
    def search_memory(query: str, limit: int = 5) -> dict:
        """Search only published sources within the configured scope."""
        if not query.strip() or len(query) > 4000 or not 1 <= limit <= 10:
            raise ValueError('Use a bounded query and limit 1–10')
        terms = set(tokens(query))
        scored = [(len(terms & set(tokens(s['title'] + ' ' + s['text']))), s) for s in catalog.sources()]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        hits=[]
        for score,s in scored:
            if not score or len(hits)>=limit:break
            text=s['text'][:1200]
            more=len(text)<s['source_chars']
            hits.append(dict(s,text=text,end=len(text),retained_bytes=len(text.encode('utf-8')),
                             truncated=more,next_offset=len(text) if more else None))
        return {'results':hits}

    @server.tool(annotations=readonly)
    def read_source(citation: str, revision: str | None = None, start: int = 0, limit: int = 60000) -> dict:
        """Read a published source. Continue at next_offset with the same citation and revision."""
        return catalog.read(citation,revision,start=start,limit=limit)

    @server.tool(annotations=readonly)
    def source_revision(citation: str) -> dict:
        """Read the revision identity of a published source."""
        source = catalog.read(citation)
        return {'citation': source['citation'], 'revision': source['revision']}

    inner = server.streamable_http_app(json_response=True, stateless_http=True,
        max_request_body_size=65536, transport_security=TransportSecuritySettings(
            allowed_hosts=settings.get('allowed_hosts', ['127.0.0.1:*', 'localhost:*']),
            allowed_origins=settings.get('allowed_origins', [])))

    async def authenticated(scope, receive, send):
        if scope['type'] != 'http':
            return await inner(scope, receive, send)
        headers = dict(scope.get('headers', []))
        supplied = headers.get(b'authorization', b'').decode('latin-1')
        if not hmac.compare_digest(supplied.encode(), ('Bearer ' + secret).encode()):
            return await JSONResponse({'error': 'authentication_required'}, 401,
                headers={'WWW-Authenticate': 'Bearer'})(scope, receive, send)
        return await inner(scope, receive, send)
    return authenticated
