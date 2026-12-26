"""Native query semantics stay native; lifecycle and server-side scope filtering precede client pagination."""
import copy
import json
from memory_integration import mcp_result
from admission import POLICY
from session_scope import (
    SessionScopeGate,
    annotate_record,
    build_history_hint,
    canonicalize_scope,
    note_in_scope,
    out_of_scope_payload,
    record_scope_audit,
    revalidate_authorization,
    utc_now,
)


def readback(source):
    """A tools/call payload. Check the current scope and review_id before reuse."""
    return {'name':'memory_governance','arguments':{'identifier':source,'refresh':False}}


def mcp_error(payload):
    """Structured MCP tool error carrying both JSON text and structuredContent."""
    safe = json.loads(json.dumps(payload, ensure_ascii=False, default=str))
    return {
        'content': [{'type': 'text', 'text': json.dumps(safe, ensure_ascii=False)}],
        'structuredContent': {'result': safe},
        'isError': True,
    }


READ_TOOLS = frozenset({
    'bm_read', 'bm_search', 'bm_list', 'bm_find', 'bm_context', 'list_directory', 'recent_activity',
    'read_note', 'read_content', 'search_notes', 'build_context',
    'memory_governance', 'memory_reflect', 'memory_recall', 'memory_knowledge_page',
})
RUNTIME_READS = frozenset({
    'recall', 'notes', 'observations', 'reflect', 'page', 'governance', 'source_bindings', 'validate_sources',
})


def workspace_read(message, *, internal_runtime=False):
    method = message.get('method')
    params = message.get('params')
    name = params.get('name') if isinstance(params, dict) else None
    if method == 'tools/call' and name in READ_TOOLS:
        return name
    if not internal_runtime:
        if method == 'engineering/runtime' and name in RUNTIME_READS:
            return name
        if method == 'engineering/prepare_hook':
            return 'prepare_hook'
    return None


def unbound_error(db, tool, *, session_id=None, clock=None):
    record_scope_audit(
        db, tool_name=tool, session_id=session_id, bound_scope=None,
        decision="denied", reason="workspace_binding_required", now=utc_now(clock),
    )
    return mcp_error({
        "error": "scope_unbound", "error_code": "scope_unbound", "reason": "workspace_binding_required",
        "message": "A workspace binding is required. Configure a session scope or provide local MCP roots.",
        "tool": tool, "total": 0, "results": [], "nodes": [], "rows": [], "has_more": False,
    })


def deliver(result, gate, tool, decision):
    """Check the committed use after projection and serialization, never consume it again."""
    if decision is None or not decision.grant_id:
        return result
    receipt = decision.receipt
    if revalidate_authorization(
        gate.memory.db, receipt, session_id=gate.session_id, bound_scope=gate.bound_scope(),
        tenant_id=gate.tenant_id, principal_id=gate.principal_id, target_scope=decision.effective_scope,
        now=utc_now(gate.clock) if gate.clock else None,
    ):
        return result
    reason = "authorization_revoked_or_expired"
    record_scope_audit(
        gate.memory.db, tool_name=tool, session_id=gate.session_id, bound_scope=decision.bound_scope,
        decision="denied", reason=reason, grant_id=decision.grant_id,
        tenant_id=gate.tenant_id, principal_id=gate.principal_id,
        resolved_target_scope=decision.effective_scope, operation_id=receipt.operation_id if receipt else None,
        now=utc_now(gate.clock),
    )
    return mcp_error(out_of_scope_payload(
        bound_scope=decision.bound_scope, tool_name=tool, reason=reason, extra={"results": [], "total": 0},
    ))


def value(result):
    data=result.get('structuredContent')
    if data is None:
        data=json.loads(next(c['text'] for c in result.get('content',[]) if c.get('type')=='text'))
    while isinstance(data,dict) and 'result' in data:data=data['result']
    return data


def _normalize_rel_path(raw):
    text = str(raw or '').replace('\\', '/').removeprefix('memory://').strip('/')
    if text.casefold().startswith('main/'):
        text = text[5:]
    return text.strip('/')


class NativeLifecycle:
    def __init__(self, memory, *, session_scope=None, session_id=None, clock=None, allow_unscoped_admin=False):
        self.memory = memory
        self.searches = {}
        self.reads = {}
        self.contexts = {}
        self.listings = {}
        self.admin = allow_unscoped_admin is True
        self.scope_gate = self.gate(session_scope, session_id, clock)
        from project_identity import main_aliases
        self.main_banks = main_aliases(self.memory.vault)

    def gate(self, scope, session_id, clock):
        return SessionScopeGate(
            self.memory, session_scope=scope, session_id=session_id, clock=clock,
            strict_binding=not self.admin, allow_global_grants=self.admin,
        )

    def records(self, scope=None, *, history=False, bound_mode=False):
        records = self.memory.governance(deduplicate=False)['records']
        resolved = self.memory.resolve_scope(scope) if scope else None
        enriched = []
        for r in records:
            was_current = bool(r['usable_as_current'])
            in_scope = (
                True
                if resolved is None
                else note_in_scope(
                    r.get('scope'), resolved, allow_parent_inheritance=not bound_mode
                )
            )
            enriched.append(
                dict(
                    r,
                    usable_as_current=in_scope and (was_current or history),
                    _was_current=was_current,
                    _in_scope=in_scope,
                    _query_scope=scope,
                    _bound_mode=bound_mode,
                )
            )
        return enriched

    def main_project(self, project):
        return project is None or str(project).casefold().rstrip('/') in self.main_banks

    def validate_source(self, source):
        citations = source.get('evidence_sources') or [source.get('source')]
        if any(not isinstance(c, str) or not c for c in citations):
            return False
        bindings = self.memory.source_bindings(citations)
        return set(b['source'] for b in bindings) == set(citations) and self.memory.validate_sources(bindings)

    def batch(self, sources, scope, *, bound_mode=False):
        """Read the originals once after the last native page arrives."""
        citations = {c for source in sources for c in source['evidence_sources']}
        if not citations:
            return {}, {}
        with self.memory.lock, self.memory._catalog_read():
            bindings = self.memory.source_bindings(citations)
            if not self.memory.validate_sources(bindings):
                # Synchronizing an unannounced change can invalidate only part
                # of the batch. Preserve independently verified replacements.
                current = self.memory.source_bindings(citations)
                unchanged = {(b['source'], b['path'], b['version']) for b in current}
                bindings = [b for b in bindings if (b['source'], b['path'], b['version']) in unchanged]
                if not self.memory.validate_sources(bindings):
                    return {}, {}
            verified = {item['source'] for item in bindings}
            governance = {
                r['path']: r
                for r in self.records(scope, bound_mode=bound_mode)
                if r['usable_as_current'] and set(r['evidence_sources']) <= verified
            }
            notes = {n['path']: n for n in self.memory.notes() if n['path'] in governance}
        return governance, notes

    def bind(self, row, source, *, batch=None, compact=False, lines=None):
        """The index is a locator, never authority for current content."""
        from memory_runtime import parse_note
        from canonical import canonical_path
        path = self.memory.vault / source['path']
        if not canonical_path(path).is_relative_to(self.memory.vault):
            return None
        try:
            if batch is None:
                batch = self.batch(
                    [source],
                    source.get('_query_scope'),
                    bound_mode=bool(source.get('_bound_mode')),
                )
            current = batch[0].get(source['path'])
            if current is None:
                return None
            note = parse_note(path, self.memory.vault) if '/observations/' in source['path'] else batch[1].get(source['path'])
            if note is None:
                return None
        except (OSError, ValueError, StopIteration):
            return None
        if not current['usable_as_current']:
            return None
        if source.get('admission', {}).get('review_id') != current.get('admission', {}).get('review_id'):
            return None
        if '/observations/' not in source['path'] and current.get('admission', {}).get('review_id') != note.get('_admission', {}).get('review_id'):
            return None
        from admission import current_content
        from knowledge_lifecycle import duplicate_identity, trust, governance_summary
        body = current_content(note)
        whole = body == note['content']
        if whole:
            cleaned = {
                k: v
                for k, v in row.items()
                if k not in {
                    'content', 'excerpt', 'matched_chunk', 'windows', 'observations', 'relations',
                    'metadata', 'frontmatter', 'snippet', 'text', 'narrative', 'summary', 'answer',
                    'quote', 'value', 'description', 'original_readback',
                }
            }
        else:
            # Index snippets, edge labels and raw frontmatter can describe a
            # different, unapproved part of the document. Only keep locators.
            cleaned = {
                k: v
                for k, v in row.items()
                if k in {
                    'type', 'score', 'external_id', 'entity_id', 'observation_id', 'relation_id',
                    'created_at', 'updated_at', 'project', 'project_id', 'project_external_id',
                    'project_name',
                }
            }
        cleaned.update(
            title=note['title'],
            permalink=note['permalink'],
            file_path=note['path'],
            content_length=len(body),
            content_basis='approved_projection',
            content_complete=not compact,
            content_truncated=bool(compact),
            readback=readback(current['source']),
            governance=governance_summary(current),
            evidence_sources=current['evidence_sources'],
            _dedup=duplicate_identity(note),
            _trust=trust(note),
        )
        if not compact:
            metadata = note['meta'] if whole else {}
            cleaned.update(content=body, frontmatter={**metadata, **note.get('_effective_meta', {})})
        elif whole:
            proof = current.get('admission', {}).get('evidence')
            if not isinstance(proof, dict) or 'current_spans' not in proof:
                cleaned['original_readback'] = {
                    'name': 'bm_read',
                    'arguments': {'project': 'main', 'identifier': current['path'], 'output_format': 'json'},
                }
        if lines is not None:
            # Native line windows refer to the raw document. Rebuild them on
            # approved spans so an excluded neighboring line cannot leak in.
            from dataclasses import asdict
            from basic_memory.markdown.line_scanning import scan_lines
            import shlex
            try:
                words = shlex.split(lines['query'])
            except ValueError:
                words = lines['query'].split()
            terms = [
                word.strip('()').lstrip('-')
                for word in words
                if word.upper() not in {'AND', 'OR', 'NOT'} and not word.startswith('tag:')
            ]
            matches = scan_lines(
                body,
                [word for word in terms if word],
                context_lines=lines.get('lines') or 0,
                max_matches=lines.get('max_matches') or 10,
            )
            if not matches.match_count:
                return None
            cleaned.update(asdict(matches), line_basis='approved_projection')
        return cleaned

    @staticmethod
    def lookup(records, row):
        # Exact source identities only. Text containing an old title is not itself obsolete.
        fields = ('permalink', 'file_path', 'path', 'entity')
        ids = {str(row[k]).replace('\\', '/').removeprefix('memory://').strip('/') for k in fields if isinstance(row.get(k), str)}
        stripped = {i[5:] if i.casefold().startswith('main/') else i for i in ids}
        ids |= stripped
        matched = [
            r
            for r in records
            if ids & {r['source'], r['path'], r['path'].removesuffix('.md'), 'main/' + r['path']}
        ]
        if not matched and ids:
            folded = {i.casefold() for i in ids}
            matched = [
                r
                for r in records
                if folded & {
                    r['source'].casefold(),
                    r['path'].casefold(),
                    r['path'].removesuffix('.md').casefold(),
                    ('main/' + r['path']).casefold(),
                }
            ]
        if not matched and not ids and row.get('title'):
            matched = [r for r in records if r['title'] == row['title']]
        return matched[0] if len(matched) == 1 else None

    def _disk_note_scope(self, raw_path):
        from canonical import canonical_path
        from memory_runtime import parse_note
        rel = _normalize_rel_path(raw_path)
        if not rel:
            return None
        candidates = [self.memory.vault / rel]
        if not rel.casefold().endswith('.md'):
            candidates.append(self.memory.vault / (rel + '.md'))
        for path in candidates:
            try:
                if path.is_file() and canonical_path(path).is_relative_to(self.memory.vault):
                    note = parse_note(path, self.memory.vault)
                    return self.memory.resolve_scope(note['scope'])
            except (OSError, ValueError):
                continue
        return None

    def resolve_identifier_record(self, identifier, records=None):
        if not isinstance(identifier, str) or not identifier.strip():
            return None
        if records is None:
            records = self.memory.governance(deduplicate=False)['records']
        raw = identifier.replace('\\', '/').removeprefix('memory://').strip('/')
        stripped = raw[5:] if raw.casefold().startswith('main/') else raw
        folded = {raw.casefold(), stripped.casefold(), stripped.removesuffix('.md').casefold()}
        matches = [
            r
            for r in records
            if folded
            & {
                r['path'].casefold(),
                r['path'].removesuffix('.md').casefold(),
                r['source'].casefold(),
                r['title'].casefold(),
                ('main/' + r['path']).casefold(),
            }
        ]
        if len(matches) == 1:
            return matches[0]
        # Try native project registry alias resolution (e.g. UUID external_id)
        try:
            from project_identity import target_aliases, target_identity, resolve_target
            wanted = target_identity(identifier)
            aliases = target_aliases(self.memory.vault, {wanted})
            resolved = resolve_target(identifier, aliases)
            if resolved:
                matches = [
                    r
                    for r in records
                    if r['path'].removesuffix('.md').casefold() == resolved
                ]
                if len(matches) == 1:
                    return matches[0]
        except Exception:
            pass
        # Disk fallback for unindexed paths directly inside the vault
        disk_scope = self._disk_note_scope(identifier)
        if disk_scope is not None:
            return {'path': _normalize_rel_path(identifier), 'scope': disk_scope, 'usable_as_current': False}
        return None

    def _filter_listing_nodes(self, nodes, records, *, effective_scope, bound_scope, grant_id):
        by_path = {}
        by_source = {}
        indexed_paths = []
        for r in records:
            rel = r['path'].strip('/').casefold()
            by_path[rel] = r
            by_path[rel.removesuffix('.md')] = r
            by_source[r['source'].strip('/').casefold()] = r
            indexed_paths.append((rel, r))

        bound_mode = bound_scope is not None

        def walk(items):
            kept = []
            hidden = 0
            for node in items:
                if not isinstance(node, dict):
                    continue
                ntype = node.get('type')
                if ntype == 'directory':
                    dir_rel = _normalize_rel_path(
                        node.get('directory_path') or node.get('file_path') or node.get('name') or ''
                    ).casefold()
                    prefix = (dir_rel + '/') if dir_rel else ''
                    under = [r for rel, r in indexed_paths if (rel.startswith(prefix) if prefix else True)]
                    in_scope_recs = [r for r in under if r['_in_scope']]
                    out_scope_recs = [r for r in under if not r['_in_scope']]
                    if not in_scope_recs:
                        hidden += max(1, len(out_scope_recs))
                        continue
                    clean_node = dict(node)
                    if clean_node.get('children'):
                        child_kept, child_hidden = walk(clean_node['children'])
                        clean_node['children'] = child_kept
                        hidden += child_hidden
                    clean_node['in_session_scope'] = (
                        True
                        if bound_scope is None
                        else any(note_in_scope(r.get('scope'), bound_scope) for r in in_scope_recs)
                    )
                    kept.append(clean_node)
                else:
                    file_rel = _normalize_rel_path(
                        node.get('file_path') or node.get('directory_path') or ''
                    ).casefold()
                    perm_rel = str(node.get('permalink') or '').removeprefix('memory://').strip('/').casefold()
                    rec = (
                        by_path.get(file_rel)
                        or by_path.get(file_rel.removesuffix('.md'))
                        or by_source.get(perm_rel)
                    )
                    if rec is not None:
                        if not rec['_in_scope']:
                            hidden += 1
                            continue
                        kept.append(
                            annotate_record(
                                node,
                                scope=rec.get('scope', 'unknown'),
                                bound_scope=bound_scope,
                                is_current=rec['_was_current'],
                                grant_id=grant_id,
                            )
                        )
                    else:
                        disk_scope = self._disk_note_scope(node.get('file_path') or node.get('directory_path'))
                        if disk_scope is not None and note_in_scope(
                            disk_scope, effective_scope, allow_parent_inheritance=not bound_mode
                        ):
                            kept.append(
                                annotate_record(
                                    node,
                                    scope=disk_scope,
                                    bound_scope=bound_scope,
                                    is_current=False,
                                    grant_id=grant_id,
                                )
                            )
                        else:
                            hidden += 1
            return kept, hidden

        return walk(nodes)

    def _project(self, payload, records, decision, *, history, tool):
        """Check every embedded identity, including edges under an already verified note."""
        scope = decision.bound_scope if tool == 'bm_read' and not decision.grant_id else decision.effective_scope
        if scope is None:
            return mcp_result(payload)
        index = {}
        for rec in records:
            for key in (rec['path'], rec['path'].removesuffix('.md'), rec['source'], rec['title']):
                key = _normalize_rel_path(key).casefold()
                if key in index and index[key] is not rec:
                    index[key] = None  # Ambiguous references confer no authority.
                else:
                    index[key] = rec

        references = {'related', 'related_results', 'related_notes', 'backlinks', 'observations',
                      'citations', 'citation', 'links', 'relations', 'evidence_sources', 'sources',
                      'neighbors', 'references', 'edges'}
        locators = {'permalink', 'file_path', 'path', 'source', 'target', 'entity', 'identifier',
                    'uri', 'source_path', 'target_path', 'source_permalink', 'target_permalink',
                    'from_entity', 'to_entity'}
        required = {'primary_result', 'entity', 'source', 'target', 'from_entity', 'to_entity', 'note', 'citation'}

        def visible(key):
            rec = index.get(_normalize_rel_path(key).casefold())
            return rec is not None and rec['_in_scope'] and (history or rec['_was_current'])

        def clean(item, reference=False):
            if isinstance(item, list):
                return [kept for child in item if (kept := clean(child, reference)) is not None]
            if not isinstance(item, dict):
                if isinstance(item, str) and (reference or item.startswith(('memory://', 'main/'))):
                    return item if visible(item) else None
                return item

            for key in ('scope', 'project_scope', 'workspace_scope'):
                if key in item and not note_in_scope(item[key], scope):
                    return None
            identities = [v for k, v in item.items() if k in locators and isinstance(v, str) and v]
            if reference and not identities and isinstance(item.get('title'), str):
                identities.append(item['title'])
            if any(not visible(identity) for identity in identities):
                return None
            if reference and not identities and not any(isinstance(item.get(k), dict) for k in required):
                # Opaque edge text and excerpts without a source cannot be
                # attributed to the enclosing (possibly unrelated) note.
                return None
            result = {}
            for key, child in item.items():
                if key.startswith(('main/', 'memory://')) and not visible(key):
                    continue
                checked = clean(child, key in references)
                if checked is None and child is not None:
                    if key in required:
                        return None
                    continue
                result[key] = checked
            return result

        filtered = clean(payload)
        if filtered is None:
            return mcp_error(out_of_scope_payload(
                bound_scope=decision.bound_scope, tool_name=tool, reason='unverified_read_withheld',
            ))
        return mcp_result(filtered)

    def authorize_read(self, gate, previous, note_scope, identifier):
        """An opaque id may resolve late. A previously consumed grant cannot be exchanged."""
        if previous is None:
            return gate.evaluate_note('bm_read', note_scope, identifier=str(identifier))
        target = canonicalize_scope(self.memory.resolve_scope(note_scope))
        if target == previous.effective_scope or (not previous.grant_id and note_in_scope(target, gate.bound_scope())):
            return previous
        from dataclasses import replace
        reason = 'read_target_changed'
        record_scope_audit(
            self.memory.db, tool_name='bm_read', bound_scope=gate.bound_scope(),
            session_id=gate.session_id, decision='denied', reason=reason,
            grant_id=previous.grant_id, resolved_target_scope=target,
            operation_id=previous.receipt.operation_id if previous.receipt else None, now=utc_now(gate.clock),
        )
        return replace(previous, allowed=False, reason=reason)

    def request(self, message, *, session_gate=None):
        params = message.get('params', {})
        args = params.get('arguments', {})
        name = params.get('name')
        if name not in {
            'bm_search', 'bm_context', 'build_context', 'recent_activity',
            'bm_list', 'list_directory', 'bm_find', 'bm_read',
        }:
            return None
        from project_identity import main_aliases
        self.main_banks = main_aliases(self.memory.vault)
        gate = session_gate or self.scope_gate
        bound_scope = gate.bound_scope()
        bound_mode = bound_scope is not None

        project = args.get('project')
        if (
            name in {'bm_search', 'bm_context', 'build_context'}
            and isinstance(project, str)
            and project.rstrip('/').endswith('/main')
            and not self.main_project(project)
            and not args.get('include_history')
        ):
            raise ValueError('Unresolved main bank qualification; select the discovered external project ID or explicitly read history')
        if project == 'local/main':
            args['project'] = 'main'

        is_main = self.main_project(args.get('project'))

        # --- bm_read ---
        if name == 'bm_read':
            args.pop('scope', None)
            args.pop('include_history', None)
            if not is_main:
                return None
            identifier = args.get('identifier') or args.get('path') or ''
            if bound_mode:
                # Always require structured JSON in bound sessions so post-response
                # defense-in-depth can verify resolved file_path/permalink/frontmatter.
                args['output_format'] = 'json'
                rec = self.resolve_identifier_record(identifier)
                if rec is not None:
                    decision = gate.evaluate_note('bm_read', rec.get('scope'), identifier=str(identifier))
                    if not decision.allowed:
                        return {
                            'jsonrpc': '2.0',
                            'id': message.get('id'),
                            'result': mcp_error(
                                out_of_scope_payload(
                                    bound_scope=decision.bound_scope,
                                    tool_name='bm_read',
                                    requested_identifier=str(identifier),
                                    scope_filtered=1,
                                    reason=decision.reason,
                                )
                            ),
                        }
                    self.reads[message['id']] = (identifier, gate, decision)
                    return None
            self.reads[message['id']] = (identifier, gate, None)
            return None

        # --- bm_list / list_directory / bm_find ---
        if name in {'bm_list', 'list_directory', 'bm_find'}:
            requested_scope = args.pop('scope', None)
            history = args.pop('include_history', False)
            if type(history) is not bool:
                raise ValueError('include_history must be boolean')
            if not is_main:
                return None
            decision = gate.evaluate_query(name, requested_scope)
            if not decision.allowed:
                return {
                    'jsonrpc': '2.0',
                    'id': message.get('id'),
                    'result': mcp_error(
                        out_of_scope_payload(
                            bound_scope=decision.bound_scope,
                            tool_name=name,
                            requested_scope=str(requested_scope) if requested_scope is not None else None,
                            scope_filtered=1,
                            reason=decision.reason,
                            extra={'nodes': [], 'results': [], 'total': 0, 'has_more': False},
                        )
                    ),
                }
            if decision.effective_scope is None:
                return None
            page = args.get('page', 1)
            size = args.get('page_size', 10)
            if type(page) is not int or page < 1 or type(size) is not int or not 1 <= size <= 200:
                raise ValueError('Listing page must be positive and page_size must be 1..200')
            records = self.records(decision.effective_scope, history=True, bound_mode=bound_mode)
            target_path = args.get('path') or '/'
            target_rel = _normalize_rel_path(target_path).casefold()
            if bound_mode and target_rel and not decision.grant_id:
                under = [r for r in records if r['path'].strip('/').casefold().startswith(target_rel + '/')]
                if under and not any(r['_in_scope'] for r in under):
                    out_scopes = sorted({str(r.get('scope') or 'unknown') for r in under if not r['_in_scope']})
                    record_scope_audit(
                        self.memory.db,
                        tool_name=name,
                        bound_scope=bound_scope,
                        decision='denied',
                        reason='out_of_scope_directory',
                        session_id=gate.session_id,
                        requested_identifier=str(target_path),
                        resolved_target_scope=out_scopes[0] if out_scopes else 'unknown',
                        now=utc_now(gate.clock),
                    )
                    payload = out_of_scope_payload(
                        bound_scope=bound_scope,
                        tool_name=name,
                        requested_identifier=str(target_path),
                        scope_filtered=len(under),
                        reason='out_of_scope_directory',
                        extra={
                            'nodes': [],
                            'results': [],
                            'page': page,
                            'page_size': size,
                            'total': 0,
                            'has_more': False,
                        },
                    )
                    return {'jsonrpc': '2.0', 'id': message.get('id'), 'result': mcp_result(payload)}
            original = copy.deepcopy(message)
            self.listings[message['id']] = {
                'tool': name,
                'original': original,
                'records': records,
                'effective_scope': decision.effective_scope,
                'bound_scope': bound_scope,
                'grant_id': decision.grant_id,
                'decision': decision,
                'gate': gate,
                'nodes': [],
                'rows': [],
                'seen': set(),
                'page': 1,
                'scanned': 0,
                'scope_filtered': 0,
                'mode': None,
                'target_path': target_path,
            }
            args['output_format'] = 'json'
            args.update(page=1, page_size=100)
            return None

        # --- bm_context / build_context / recent_activity ---
        if name in {'bm_context', 'build_context', 'recent_activity'}:
            requested_scope = args.pop('scope', None)
            history = args.pop('include_history', False)
            if type(history) is not bool:
                raise ValueError('include_history must be boolean')
            if type(args.get('compact', False)) is not bool:
                raise ValueError('compact must be boolean')
            if not is_main:
                return None
            decision = gate.evaluate_query(name, requested_scope)
            if not decision.allowed:
                return {
                    'jsonrpc': '2.0',
                    'id': message.get('id'),
                    'result': mcp_error(
                        out_of_scope_payload(
                            bound_scope=decision.bound_scope,
                            tool_name=name,
                            requested_scope=str(requested_scope) if requested_scope is not None else None,
                            scope_filtered=1,
                            reason=decision.reason,
                            extra={'results': [], 'rows': [], 'total': 0},
                        )
                    ),
                }
            # For bm_context/build_context targeting a specific note in a bound session, pre-check its scope.
            if bound_mode and name in {'bm_context', 'build_context'} and not decision.grant_id:
                target_id = args.get('url') or args.get('identifier')
                if isinstance(target_id, str) and target_id.strip():
                    rec = self.resolve_identifier_record(target_id)
                    if rec is not None:
                        note_dec = gate.evaluate_note(name, rec.get('scope'), identifier=target_id)
                        if not note_dec.allowed:
                            return {
                                'jsonrpc': '2.0',
                                'id': message.get('id'),
                                'result': mcp_error(
                                    out_of_scope_payload(
                                        bound_scope=note_dec.bound_scope,
                                        tool_name=name,
                                        requested_identifier=target_id,
                                        scope_filtered=1,
                                        reason=note_dec.reason,
                                        extra={'results': [], 'total': 0},
                                    )
                                ),
                            }
                        if note_dec.grant_id:
                            decision = note_dec
            if not history or decision.effective_scope is not None:
                ctx_raw_scope = (
                    decision.effective_scope
                    if decision.grant_id
                    else (requested_scope if requested_scope is not None else gate.raw_bound_scope)
                )
                self.contexts[message['id']] = (
                    self.records(ctx_raw_scope, history=history, bound_mode=bound_mode),
                    history,
                    args.get('compact', False),
                    decision,
                    gate,
                    name,
                )
                args['output_format'] = 'json'
            return None

        # --- bm_search ---
        requested_scope = args.pop('scope', None)
        history = args.pop('include_history', False)
        if type(history) is not bool:
            raise ValueError('include_history must be boolean')
        all_projects = args.get('all_projects', args.get('search_all_projects', False))
        direct = is_main and not args.get('projects') and not all_projects
        touches_main = direct or bool(all_projects) or any(self.main_project(p) for p in (args.get('projects') or []))
        if not touches_main:
            return None
        decision = gate.evaluate_query('bm_search', requested_scope)
        if not decision.allowed:
            return {
                'jsonrpc': '2.0',
                'id': message.get('id'),
                'result': mcp_error(
                    out_of_scope_payload(
                        bound_scope=decision.bound_scope,
                        tool_name='bm_search',
                        requested_scope=str(requested_scope) if requested_scope is not None else None,
                        scope_filtered=1,
                        reason=decision.reason,
                        extra={'results': [], 'total': 0, 'lifecycle_filtered': 0},
                    )
                ),
            }
        # M2: include_history=True NEVER skips scope enforcement when an effective scope is active.
        if history and decision.effective_scope is None:
            return None
        single_target = args.get('identifier') or args.get('file_path')
        effective_scope = decision.effective_scope
        grant_id = decision.grant_id
        # Preserve the unresolved raw scope for dynamic alias re-resolution in batch().
        raw_scope = requested_scope if requested_scope is not None else gate.raw_bound_scope
        if bound_mode and isinstance(single_target, str) and single_target.strip() and not grant_id:
            rec = self.resolve_identifier_record(single_target)
            if rec is not None:
                note_dec = gate.evaluate_note('bm_search', rec.get('scope'), identifier=single_target)
                if not note_dec.allowed:
                    return {
                        'jsonrpc': '2.0',
                        'id': message.get('id'),
                        'result': mcp_error(
                            out_of_scope_payload(
                                bound_scope=note_dec.bound_scope,
                                tool_name='bm_search',
                                requested_identifier=single_target,
                                scope_filtered=1,
                                reason=note_dec.reason,
                                extra={'results': [], 'total': 0, 'lifecycle_filtered': 0},
                            )
                        ),
                    }
                if note_dec.grant_id:
                    decision = note_dec
                    effective_scope = note_dec.effective_scope
                    raw_scope = note_dec.effective_scope
                    grant_id = note_dec.grant_id
        page = args.get('page', 1)
        size = args.get('page_size', 10)
        if type(page) is not int or page < 1 or type(size) is not int or not 1 <= size <= 100:
            raise ValueError('Search page must be positive and page_size must be 1..100')
        if type(args.get('compact', False)) is not bool:
            raise ValueError('compact must be boolean')
        original = copy.deepcopy(message)
        records = self.records(raw_scope, history=history, bound_mode=bound_mode)
        single = bool(single_target)
        self.searches[message['id']] = {
            'original': original,
            'decision': decision,
            'gate': gate,
            'records': records,
            'rows': [],
            'scope': raw_scope,
            'effective_scope': effective_scope,
            'bound_scope': bound_scope,
            'bound_mode': bound_mode,
            'grant_id': grant_id,
            'history': history,
            'single': single,
            'seen': set(),
            'page': 1,
            'scanned': 0,
            'direct': direct,
            'lifecycle_filtered': 0,
            'scope_filtered': 0,
        }
        args['output_format'] = 'json'
        if not single:
            args.update(page=1, page_size=100)
        return None

    def response(self, message, send):
        identity = message.get('id')
        state = self.searches.get(identity)
        listing = self.listings.get(identity)
        context = self.contexts.pop(identity, None)
        read = self.reads.pop(identity, None)
        if 'error' in message or (message.get('result') or {}).get('isError'):
            if state or listing:
                pending = state or listing
                self.searches.pop(identity, None)
                self.listings.pop(identity, None)
                gate, decision, name = pending['gate'], pending['decision'], pending.get('tool', 'bm_search')
            elif context:
                decision, gate, name = context[-3:]
            elif read:
                _, gate, decision = read
                name = 'bm_read'
            else:
                return message
            if gate.bound_scope() is None:
                return message
            # Native errors may echo a full document in either JSON-RPC field.
            error = mcp_error({'error_code': 'native_read_error', 'tool': name,
                               'message': 'Native read failed. Unverified details withheld.'})
            return {'jsonrpc': '2.0', 'id': identity, 'result': deliver(error, gate, name, decision)}

        # --- bm_context / build_context / recent_activity ---
        if context is not None and 'result' in message and not message['result'].get('isError'):
            records, history, compact, decision, gate, name = context
            bound_scope = decision.bound_scope
            grant_id = decision.grant_id
            counters = {'scope_filtered': 0, 'lifecycle_filtered': 0}

            def filtered(item):
                if isinstance(item, list):
                    from knowledge_lifecycle import consolidate_rows
                    return consolidate_rows([clean for row in item if (clean := filtered(row)) is not None])
                if not isinstance(item, dict):
                    return None if isinstance(item, str) else item
                source = self.lookup(records, item)
                if source is not None:
                    if not source['_in_scope']:
                        counters['scope_filtered'] += 1
                        return None
                    if not source['usable_as_current']:
                        counters['lifecycle_filtered'] += 1
                        return None
                    if history:
                        return annotate_record(
                            item,
                            scope=source.get('scope', 'unknown'),
                            bound_scope=bound_scope,
                            is_current=source['_was_current'],
                            grant_id=grant_id,
                        )
                    bound_row = self.bind(item, source, compact=compact)
                    if bound_row is None:
                        counters['lifecycle_filtered'] += 1
                        return None
                    return annotate_record(
                        bound_row,
                        scope=source.get('scope', 'unknown'),
                        bound_scope=bound_scope,
                        is_current=source['_was_current'],
                        grant_id=grant_id,
                    )
                # Unknown source-bearing rows cannot acquire authority through a graph edge.
                if (
                    any(
                        k in item
                        for k in (
                            'permalink', 'file_path', 'path', 'entity', 'content', 'excerpt',
                            'matched_chunk', 'text', 'narrative', 'summary', 'answer', 'quote',
                            'value', 'title',
                        )
                    )
                    and not isinstance(item.get('entity'), dict)
                ):
                    disk_scope = self._disk_note_scope(item.get('file_path') or item.get('path'))
                    if bound_scope is not None and (
                        disk_scope is None or not note_in_scope(disk_scope, decision.effective_scope)
                    ):
                        counters['scope_filtered'] += 1
                    else:
                        counters['lifecycle_filtered'] += 1
                    return None
                clean = {k: filtered(v) for k, v in item.items()}
                if ('primary_result' in item and clean['primary_result'] is None) or (
                    'entity' in item and isinstance(item['entity'], dict) and clean['entity'] is None
                ):
                    return None
                return clean

            try:
                data = filtered(value(message['result'])) or {'results': []}

                def clean_private(item):
                    if isinstance(item, list):
                        return [clean_private(x) for x in item]
                    if isinstance(item, dict):
                        return {k: clean_private(v) for k, v in item.items() if k not in {'_dedup', '_trust'}}
                    return item

                data = clean_private(data)
                total_items = len(data.get('results', [])) if isinstance(data.get('results'), list) else (
                    len(data.get('rows', [])) if isinstance(data.get('rows'), list) else 0
                )
                if isinstance(data.get('metadata'), dict):
                    data['metadata']['counts_are_unfiltered'] = True
                    data['metadata']['returned_primary_results'] = total_items
                hint = build_history_hint(
                    total=total_items,
                    scope_filtered=counters['scope_filtered'],
                    lifecycle_filtered=counters['lifecycle_filtered'],
                    bound_scope=bound_scope,
                    include_history=history,
                )
                data.update(
                    governance_policy=POLICY,
                    total_is_exact=False,
                    lifecycle_filtered=True,
                    lifecycle_filtered_count=counters['lifecycle_filtered'],
                    scope_filtered=counters['scope_filtered'],
                )
                if bound_scope is not None:
                    data['bound_scope'] = bound_scope
                if hint is not None:
                    data['history_hint'] = hint
                result = self._project(data, records, decision, history=history, tool=name)
                message['result'] = deliver(result, gate, name, decision)
            except (TypeError, ValueError, StopIteration):
                message['result'] = {
                    'isError': True,
                    'content': [{'type': 'text', 'text': 'Unstructured current context withheld; use exact bm_read.'}],
                }

        # --- bm_list / list_directory / bm_find ---
        if listing is not None:
            result = message.get('result', {})
            try:
                data = value(result)
                if not isinstance(data, dict):
                    raise ValueError('Expected structured listing dict')
            except (ValueError, StopIteration, TypeError):
                if listing['bound_scope'] is not None:
                    record_scope_audit(
                        self.memory.db,
                        tool_name=listing['tool'],
                        bound_scope=listing['bound_scope'],
                        decision='denied',
                        reason='unverified_listing_withheld',
                        session_id=listing['gate'].session_id,
                        requested_identifier=str(listing['target_path']),
                        resolved_target_scope='unknown',
                        now=utc_now(listing['gate'].clock),
                    )
                    message['result'] = mcp_error(
                        out_of_scope_payload(
                            bound_scope=listing['bound_scope'],
                            tool_name=listing['tool'],
                            requested_identifier=str(listing['target_path']),
                            scope_filtered=1,
                            reason='unverified_listing_withheld',
                            extra={'nodes': [], 'results': [], 'total': 0, 'has_more': False},
                        )
                    )
                else:
                    message['result'] = mcp_error(
                        {'error': 'unstructured_listing', 'message': 'Cannot enforce scope policy on unstructured listing response.'}
                    )
                self.listings.pop(identity, None)
                return message

            if 'nodes' in data and isinstance(data['nodes'], list):
                listing['mode'] = 'nodes'
                raw_items = data['nodes']
                kept, hidden = self._filter_listing_nodes(
                    raw_items,
                    listing['records'],
                    effective_scope=listing['effective_scope'],
                    bound_scope=listing['bound_scope'],
                    grant_id=listing['grant_id'],
                )
                listing['scope_filtered'] += hidden
                for node in kept:
                    unique = (node.get('type'), node.get('directory_path') or node.get('file_path') or node.get('name'))
                    if unique not in listing['seen']:
                        listing['seen'].add(unique)
                        listing['nodes'].append(node)
                listing['scanned'] += len(raw_items)
                has_more = bool(data.get('has_more'))
                if has_more and raw_items and listing['scanned'] < 1000 and listing['page'] < 10:
                    followup = copy.deepcopy(listing['original'])
                    listing['page'] += 1
                    followup['params']['arguments'].update(page=listing['page'], page_size=100, output_format='json')
                    send(followup)
                    return None
                orig_args = listing['original']['params']['arguments']
                page = orig_args.get('page', 1)
                size = orig_args.get('page_size', 10)
                nodes = listing['nodes']
                sliced = nodes[(page - 1) * size : page * size]
                hint = build_history_hint(
                    total=len(nodes),
                    scope_filtered=listing['scope_filtered'],
                    lifecycle_filtered=0,
                    bound_scope=listing['bound_scope'],
                    include_history=False,
                )
                payload = {
                    **data,
                    'nodes': sliced,
                    'page': page,
                    'page_size': size,
                    'total': len(nodes),
                    'has_more': len(nodes) > page * size or bool(has_more),
                    'scope_filtered': listing['scope_filtered'],
                }
                if listing['bound_scope'] is not None:
                    payload['bound_scope'] = listing['bound_scope']
                if hint is not None:
                    payload['history_hint'] = hint
                result = self._project(payload, listing['records'], listing['decision'], history=True, tool=listing['tool'])
                message['result'] = deliver(result, listing['gate'], listing['tool'], listing['decision'])
                self.listings.pop(identity, None)
            elif 'results' in data and isinstance(data['results'], list):
                listing['mode'] = 'results'
                raw_rows = data['results']
                for row in raw_rows:
                    source = self.lookup(listing['records'], row)
                    if source is None:
                        disk_scope = self._disk_note_scope(row.get('file_path') or row.get('path'))
                        if disk_scope is not None and note_in_scope(
                            disk_scope,
                            listing['effective_scope'],
                            allow_parent_inheritance=listing['bound_scope'] is None,
                        ):
                            annotated = annotate_record(
                                row,
                                scope=disk_scope,
                                bound_scope=listing['bound_scope'],
                                is_current=False,
                                grant_id=listing['grant_id'],
                            )
                        else:
                            listing['scope_filtered'] += 1
                            continue
                    elif not source['_in_scope']:
                        listing['scope_filtered'] += 1
                        continue
                    else:
                        annotated = annotate_record(
                            row,
                            scope=source.get('scope', 'unknown'),
                            bound_scope=listing['bound_scope'],
                            is_current=source['_was_current'],
                            grant_id=listing['grant_id'],
                        )
                    unique = row.get('external_id') or row.get('permalink') or row.get('file_path') or json.dumps(row, sort_keys=True, default=str)
                    if unique not in listing['seen']:
                        listing['seen'].add(unique)
                        listing['rows'].append(annotated)
                listing['scanned'] += len(raw_rows)
                has_more = bool(data.get('has_more'))
                if has_more and raw_rows and listing['scanned'] < 1000 and listing['page'] < 10:
                    followup = copy.deepcopy(listing['original'])
                    listing['page'] += 1
                    followup['params']['arguments'].update(page=listing['page'], page_size=100, output_format='json')
                    send(followup)
                    return None
                orig_args = listing['original']['params']['arguments']
                page = orig_args.get('page', 1)
                size = orig_args.get('page_size', 10)
                rows = listing['rows']
                hint = build_history_hint(
                    total=len(rows),
                    scope_filtered=listing['scope_filtered'],
                    lifecycle_filtered=0,
                    bound_scope=listing['bound_scope'],
                    include_history=False,
                )
                payload = {
                    **data,
                    'results': rows[(page - 1) * size : page * size],
                    'page': page,
                    'page_size': size,
                    'total': len(rows),
                    'has_more': len(rows) > page * size or bool(has_more),
                    'scope_filtered': listing['scope_filtered'],
                }
                if listing['bound_scope'] is not None:
                    payload['bound_scope'] = listing['bound_scope']
                if hint is not None:
                    payload['history_hint'] = hint
                result = self._project(payload, listing['records'], listing['decision'], history=True, tool=listing['tool'])
                message['result'] = deliver(result, listing['gate'], listing['tool'], listing['decision'])
                self.listings.pop(identity, None)
            else:
                if listing['bound_scope'] is not None:
                    record_scope_audit(
                        self.memory.db,
                        tool_name=listing['tool'],
                        bound_scope=listing['bound_scope'],
                        decision='denied',
                        reason='unverified_listing_withheld',
                        session_id=listing['gate'].session_id,
                        requested_identifier=str(listing['target_path']),
                        resolved_target_scope='unknown',
                        now=utc_now(listing['gate'].clock),
                    )
                    message['result'] = mcp_error(
                        out_of_scope_payload(
                            bound_scope=listing['bound_scope'],
                            tool_name=listing['tool'],
                            requested_identifier=str(listing['target_path']),
                            scope_filtered=1,
                            reason='unverified_listing_withheld',
                            extra={'nodes': [], 'results': [], 'total': 0, 'has_more': False},
                        )
                    )
                self.listings.pop(identity, None)

        # --- bm_search ---
        if state:
            result = message.get('result', {})
            try:
                data = value(result)
            except (ValueError, StopIteration, TypeError):
                self.searches.pop(identity, None)
                message['result'] = {
                    'isError': True,
                    'content': [{'type': 'text', 'text': 'Cannot apply lifecycle policy to unstructured native search response.'}],
                }
                return message
            rows = data.get('results', [])
            for row in rows:
                project = row.get('project_name') or row.get('project')
                bank = row.get('project_external_id') or project
                row_identity = str(row.get('permalink') or row.get('entity', '')).removeprefix('memory://')
                if state['direct']:
                    is_main = True
                elif bank is not None:
                    is_main = self.main_project(bank) or (project is not None and self.main_project(project))
                else:
                    is_main = row_identity.casefold().startswith(tuple(alias + '/' for alias in self.main_banks))
                # The session's main-vault records cannot authorize a different
                # bank, even when its path and permalink happen to match.
                if not is_main and state['effective_scope'] is not None:
                    state['scope_filtered'] += 1
                    continue
                source = self.lookup(state['records'], row) if is_main else None
                if is_main:
                    if source is None:
                        disk_scope = self._disk_note_scope(row.get('file_path') or row.get('path'))
                        if state['bound_mode'] and (
                            disk_scope is None
                            or not note_in_scope(disk_scope, state['effective_scope'], allow_parent_inheritance=False)
                        ):
                            state['scope_filtered'] += 1
                        else:
                            state['lifecycle_filtered'] += 1
                        continue
                    if not source['_in_scope']:
                        state['scope_filtered'] += 1
                        continue
                    if not source['usable_as_current']:
                        state['lifecycle_filtered'] += 1
                        continue
                unique = (
                    bank,
                    row.get('external_id') or row.get('permalink') or row.get('file_path') or json.dumps(row, sort_keys=True, default=str),
                    row.get('type'),
                )
                if unique in state['seen']:
                    continue
                state['seen'].add(unique)
                state['rows'].append((row, source))
            state['scanned'] += len(rows)
            has_more = data.get('has_more')
            if has_more is None:
                has_more = state['page'] * 100 < data.get('total', 0)
            if not state['single'] and has_more and rows and state['scanned'] < 1000 and state['page'] < 10:
                followup = copy.deepcopy(state['original'])
                state['page'] += 1
                followup['params']['arguments'].update(page=state['page'], page_size=100, output_format='json')
                send(followup)
                return None
            original = state['original']['params']['arguments']
            page = original.get('page', 1)
            size = original.get('page_size', 10)
            from knowledge_lifecycle import consolidate_rows
            sources = [source for _, source in state['rows'] if source]
            batch = None if state['history'] else self.batch(sources, state['scope'], bound_mode=state['bound_mode'])
            lines = original if state['single'] or original.get('lines') is not None else None
            accepted = []
            for row, source in state['rows']:
                if source is not None:
                    if not state['history']:
                        row = self.bind(row, source, batch=batch, compact=original.get('compact'), lines=lines)
                    if row is None:
                        state['lifecycle_filtered'] += 1
                        continue
                    row = annotate_record(
                        row,
                        scope=source.get('scope', 'unknown'),
                        bound_scope=state['bound_scope'],
                        is_current=source['_was_current'],
                        grant_id=state['grant_id'],
                    )
                    accepted.append(row)
                else:
                    accepted.append(row)
            rows = consolidate_rows(accepted)
            partial = bool(has_more)
            if original.get('compact'):
                rows = [{k: v for k, v in row.items() if k != 'content'} for row in rows]
            hint = build_history_hint(
                total=len(rows),
                scope_filtered=state['scope_filtered'],
                lifecycle_filtered=state['lifecycle_filtered'],
                bound_scope=state['bound_scope'],
                include_history=state['history'],
            )
            payload = {
                **data,
                'results': rows[(page - 1) * size : page * size],
                'current_page': page,
                'page_size': size,
                'total': len(rows),
                'total_is_exact': not partial,
                'has_more': len(rows) > page * size,
                'partial': partial,
                'scanned': state['scanned'],
                **({'next_action': 'narrow_query'} if partial and len(rows) <= page * size else {}),
                'lifecycle_filtered': state['lifecycle_filtered'],
                'scope_filtered': state['scope_filtered'],
                'governance_policy': POLICY,
                **({'bound_scope': state['bound_scope']} if state['bound_scope'] is not None else {}),
                **({'history_hint': hint} if hint is not None else {}),
            }
            result = self._project(payload, state['records'], state['decision'], history=state['history'], tool='bm_search')
            message['result'] = deliver(result, state['gate'], 'bm_search', state['decision'])
            self.searches.pop(identity, None)

        # --- bm_read ---
        if read is not None and 'result' in message and not message['result'].get('isError'):
            read_id, gate, pre_decision = read
            try:
                data = value(message['result'])
                if isinstance(data, dict):
                    identifier = data.get('file_path') or data.get('permalink') or read_id
                    source = self.memory.governance(identifier=identifier)
                    if source.get('source'):
                        self.validate_source(source)
                        source = self.memory.governance(identifier=identifier)
                    note_scope = source.get('scope')
                    if not note_scope or source.get('state') == 'unknown_source':
                        disk_scope = self._disk_note_scope(data.get('file_path') or identifier)
                        if disk_scope:
                            note_scope = disk_scope
                        elif gate.bound_scope() is None and isinstance(data.get('frontmatter'), dict):
                            fm = data['frontmatter']
                            note_scope = fm.get('project_scope') or fm.get('cwd') or fm.get('repository') or fm.get('scope') or 'unknown'
                        else:
                            note_scope = 'unknown'

                    bound_scope = gate.bound_scope()
                    grant_id = None
                    if bound_scope is not None:
                        decision = self.authorize_read(gate, pre_decision, note_scope, identifier)
                        if not decision.allowed:
                            message['result'] = mcp_error(out_of_scope_payload(
                                bound_scope=decision.bound_scope, tool_name='bm_read',
                                requested_identifier=str(read_id), reason=decision.reason,
                            ))
                            return message
                        grant_id = decision.grant_id

                    if source.get('usable_as_current'):
                        from memory_runtime import parse_note
                        path = self.memory.vault / source['path']
                        try:
                            note = parse_note(path, self.memory.vault)
                            from admission import current_content
                            reviewed = current_content(dict(note, _admission=source.get('admission', {})))
                            body = data.get('content')
                            full_read = not any(k in data for k in ('start_line', 'end_line', 'continue_line')) and not data.get('truncated')
                            normalize = lambda val: json.loads(json.dumps(val, default=str))
                            metadata_matches = 'frontmatter' not in data or normalize(data['frontmatter']) == normalize(note['meta'])
                            body_matches = isinstance(body, str) and body.lstrip('\r\n') in (
                                note['content'].lstrip('\r\n'),
                                path.read_text(encoding='utf-8-sig').lstrip('\r\n'),
                            )
                            full_review = reviewed.strip() == note['content'].strip()
                            bound = full_read and full_review and metadata_matches and body_matches and self.validate_source(source)
                        except (OSError, ValueError):
                            bound = False
                        if not bound:
                            source = dict(
                                source,
                                state='native_revision_unbound',
                                usable_as_current=False,
                                reason='Exact native response is preserved; a different version, slice or partially reviewed raw source is not wholly current knowledge. Use governed search for reviewed spans.',
                            )
                    annotated = annotate_record(
                        {**data, 'governance': source},
                        scope=note_scope,
                        bound_scope=bound_scope,
                        is_current=bool(source.get('usable_as_current')),
                        grant_id=grant_id,
                    )
                    if bound_scope is not None:
                        # An exact read permits the original revision. It does
                        # not authorize neighboring documents in the same response.
                        records = self.records(decision.effective_scope if grant_id else bound_scope,
                                               history=True, bound_mode=True)
                        result = self._project(annotated, records, decision, history=True, tool='bm_read')
                        message['result'] = deliver(result, gate, 'bm_read', decision)
                    else:
                        message['result'] = mcp_result(annotated)
                elif gate.bound_scope() is not None:
                    raise ValueError('Expected a structured native read')
            except (ValueError, StopIteration, TypeError):
                if gate.bound_scope() is not None:
                    bound_scope = gate.bound_scope()
                    record_scope_audit(
                        self.memory.db,
                        tool_name='bm_read',
                        bound_scope=bound_scope,
                        decision='denied',
                        reason='unverified_read_withheld',
                        session_id=gate.session_id,
                        requested_identifier=str(read_id),
                        resolved_target_scope='unknown',
                        now=utc_now(gate.clock),
                    )
                    result = mcp_error(out_of_scope_payload(
                        bound_scope=bound_scope, tool_name='bm_read', requested_identifier=str(read_id),
                        reason='unverified_read_withheld',
                    ))
                    message['result'] = deliver(result, gate, 'bm_read', pre_decision)
                # Only unbound administrative reads may return unverified media.
        return message
