"""Cited time queries use current admission and the source state at the requested instant.

E5-Bridge bi-temporal alignment: supports explicit `valid_from`, `valid_to`
(alias `valid_until`), and `invalidated_by` metadata on both document notes and
retained observations so superseded/invalidated facts are excluded from `current`
queries while remaining retrievable via `as_of=<earlier_timestamp>` or
`include_history=True` / `history=True`.
"""
from __future__ import annotations

from datetime import datetime, time, timezone
from admission import current_content
from knowledge_lifecycle import build_view, instant as parse_instant, recorded_at, temporal
from memory_runtime import scope_matches, tokens


def cutoff(value):
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError('An as-of timestamp requires an explicit UTC offset')
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Expected a calendar date or ISO timestamp with UTC offset')
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if len(value) == 10:
        return datetime.combine(stamp.date(), time.max, timezone.utc)
    if stamp.tzinfo is None:
        raise ValueError('An as-of timestamp requires an explicit UTC offset')
    return stamp.astimezone(timezone.utc)


def _normalize_invalidated_by(raw):
    if raw is None:
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    if isinstance(raw, list):
        items = [str(item).strip() for item in raw if isinstance(item, str) and item.strip()]
        if not items:
            return None
        return items[0] if len(items) == 1 else items
    if isinstance(raw, dict):
        src = raw.get('source') or raw.get('id') or raw.get('permalink')
        if isinstance(src, str) and src.strip():
            return src.strip()
    return None


def bitemporal_metadata(meta: dict) -> dict:
    """Extract normalized bi-temporal bounds (`valid_from`, `valid_to`, `invalidated_by`)."""
    valid_from = meta.get('valid_from')
    valid_to = meta.get('valid_to') if meta.get('valid_to') is not None else meta.get('valid_until')
    invalidated_by = _normalize_invalidated_by(meta.get('invalidated_by'))
    return {
        'valid_from': str(valid_from) if valid_from is not None and str(valid_from).strip() else None,
        'valid_to': str(valid_to) if valid_to is not None and str(valid_to).strip() else None,
        'invalidated_by': invalidated_by,
    }


def _bitemporal_fields(meta: dict, *, fallback_invalidated_by=None) -> dict:
    bt = bitemporal_metadata(meta)
    inv = bt['invalidated_by'] or fallback_invalidated_by
    fields = {}
    if bt['valid_from'] is not None:
        fields['valid_from'] = bt['valid_from']
    if bt['valid_to'] is not None:
        fields['valid_to'] = bt['valid_to']
    if inv is not None:
        fields['invalidated_by'] = inv
    return fields


def _safe_instant(raw):
    if raw is None or raw == '':
        return None
    try:
        return parse_instant(raw)
    except (TypeError, ValueError, OverflowError):
        return None


def recorded_before(note, instant):
    provenance = note.get('time_provenance') or {}
    if provenance.get('state') == 'provided':
        return cutoff(provenance['occurred_at']) <= instant
    if provenance.get('state') == 'date_only':
        return cutoff(provenance['source_date']) <= instant
    if provenance.get('state') == 'missing':
        meta = {**note.get('meta', {}), **note.get('_effective_meta', {})}
        vf = meta.get('valid_from')
        if vf:
            try:
                return cutoff(str(vf)) <= instant
            except (TypeError, ValueError):
                return False
    return False


def event_time(raw):
    """Keep source precision; date-only evidence spans the whole calendar day."""
    value = str(raw)
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if len(value) == 10:
        return {'occurred_at': None, 'source_date': value, 'time_precision': 'date_only'}
    if stamp.tzinfo is None:
        return {'occurred_at': None, 'source_date': value, 'time_precision': 'ambiguous_timezone'}
    return {'occurred_at': stamp.astimezone(timezone.utc).isoformat(), 'source_date': value, 'time_precision': 'provided'}


def time_interval(item):
    raw = item.get('source_date') or item.get('occurred_at')
    if item.get('time_precision') == 'ambiguous_timezone' or not raw:
        return datetime.min.replace(tzinfo=timezone.utc), datetime.max.replace(tzinfo=timezone.utc)
    end = cutoff(raw)
    start = datetime.combine(end.date(), time.min, timezone.utc) if item.get('time_precision') == 'date_only' else end
    return start, end


def _note_effective_start(note) -> datetime | None:
    meta = {**note.get('meta', {}), **note.get('_effective_meta', {})}
    vf = _safe_instant(meta.get('valid_from'))
    if vf is not None:
        return vf
    # A replacement event may be recorded before its claims take effect.
    payload = meta.get('memory_payload')
    if isinstance(payload, dict):
        starts = [_safe_instant(c.get('valid_from')) for c in payload.get('claims', []) if isinstance(c, dict)]
        if any(starts):
            return min(t for t in starts if t is not None)
    prov = note.get('time_provenance') or {}
    if prov.get('state') == 'provided' and prov.get('occurred_at'):
        return _safe_instant(prov['occurred_at'])
    if prov.get('state') == 'date_only' and prov.get('source_date'):
        return _safe_instant(prov['source_date'])
    return recorded_at(meta)


def _index_notes_by_identity(notes) -> dict[str, dict]:
    index: dict[str, dict] = {}
    for note in notes:
        for ident in (
            note.get('permalink'),
            note.get('path'),
            note.get('path', '').removesuffix('.md'),
            note.get('title'),
            note.get('meta', {}).get('memory_event'),
        ):
            if isinstance(ident, str) and ident and ident not in index:
                index[ident] = note
    return index


def _invalidation_effective_at(meta: dict, invalidator_ref, note_index: dict[str, dict]) -> tuple[bool, datetime | None]:
    """Resolve whether and when an `invalidated_by` edge takes effect.

    Returns `(has_invalidation, effective_timestamp_or_None)`:
    - If `valid_to` (or `valid_until`) is set on the invalidated record, that timestamp bounds validity.
    - Otherwise, if `invalidated_by` points to a known superseding note/event, its `valid_from`
      or recorded time determines when invalidation starts (so `as_of` before that instant still sees the older fact).
    - If `invalidated_by` is set without a timestamped target or `valid_to`, invalidation is immediate (`effective_at=None`).
    """
    if not invalidator_ref:
        return False, None
    bt = bitemporal_metadata(meta)
    valid_to_dt = _safe_instant(bt['valid_to'])
    if valid_to_dt is not None:
        return True, valid_to_dt

    refs = invalidator_ref if isinstance(invalidator_ref, list) else [invalidator_ref]
    candidate_times = []
    for ref in refs:
        target = note_index.get(ref)
        if target is not None:
            dt = _note_effective_start(target)
            if dt is not None:
                candidate_times.append(dt)
    if candidate_times:
        return True, min(candidate_times)
    explicit_at = _safe_instant(meta.get('invalidated_at'))
    if explicit_at is not None:
        return True, explicit_at
    return True, None


def is_valid_at(meta: dict, instant: datetime, *, invalidation_time: datetime | None = None) -> tuple[bool, str]:
    """Evaluate bi-temporal validity `(is_current, state)` at `instant`."""
    bt = bitemporal_metadata(meta)
    vf = _safe_instant(bt['valid_from'])
    vt = _safe_instant(bt['valid_to'])
    if vf is not None and vf > instant:
        return False, 'not_yet_valid'
    if vt is not None and vt <= instant:
        return False, ('superseded' if bt['invalidated_by'] else 'expired')
    if bt['invalidated_by'] is not None:
        if invalidation_time is None or invalidation_time <= instant:
            return False, 'superseded'
    return True, 'current'


class EffectiveTime:
    """Resolve validity before conflict selection using only admitted, in-scope targets."""

    def __init__(self, notes, instant):
        self.instant = instant
        self.index = _index_notes_by_identity(
            n for n in notes if n.get('_admission', {}).get('decision') == 'accepted'
        )

    def state(self, meta):
        ref = _normalize_invalidated_by(meta.get('invalidated_by'))
        _, invalidation = _invalidation_effective_at(meta, ref, self.index)
        return is_valid_at(meta, self.instant, invalidation_time=invalidation)[1]

    def project(self, note):
        # Feed invalidations to build_view before it can mark a replacement disputed.
        # Preserve other lifecycle restrictions, including quarantine and tombstones.
        meta = {**note['meta'], **note.get('_effective_meta', {})}
        if meta.get('invalidated_by') and not note.get('_assertion_state') and self.state(meta) == 'superseded':
            return dict(note, _assertion_state='superseded')
        return note


def _document_evidence_detailed(notes, terms, instant, historical, explicit_time, *, resolver=None):
    all_admitted = [
        n for n in notes
        if not n['meta'].get('memory_event') and not n['meta'].get('automatic_capture')
        and n['meta'].get('managed_by') != 'engineering-memory'
        and n.get('_admission', {}).get('decision') == 'accepted'
    ]
    resolver = resolver or EffectiveTime(notes, instant)
    scoped_notes = [resolver.project(n) for n in all_admitted if not explicit_time or recorded_before(n, instant)]
    states = build_view(scoped_notes, now=instant, deduplicate=False)

    result = []
    bitemporal_excluded = False
    for note in scoped_notes:
        state = states[note['path']]
        meta = {**note['meta'], **note.get('_effective_meta', {})}
        bt_fields = _bitemporal_fields(meta, fallback_invalidated_by=state.get('replaced_by'))
        if not historical and state['state'] == 'superseded' and meta.get('invalidated_by'):
            if terms.intersection(tokens(note['title'] + ' ' + current_content(note))):
                bitemporal_excluded = True
        if not (
            state['usable_as_current']
            or state['state'] == 'disputed'
            or historical and state['state'] in {'superseded', 'expired', 'review_due'}
        ):
            continue
        body = current_content(note)
        if not terms.intersection(tokens(' '.join([note['title'], str(meta.get('subject', '')), str(meta.get('predicate', '')), body]))):
            continue
        spans = note['_admission']['evidence']
        spans = spans.get('current_spans') if isinstance(spans, dict) else None
        quotes = spans or [body]
        quote = max(quotes, key=lambda q: len(terms.intersection(tokens(q))))
        provenance = note['time_provenance']
        entry = {
            'source': note['permalink'],
            'quote': quote,
            'occurred_at': provenance['occurred_at'],
            'source_date': provenance['source_date'],
            'time_precision': provenance['state'],
            'value': quote,
            'state': state['state'],
            'subject': note['title'],
            **bt_fields,
        }
        result.append(entry)
    return result, bitemporal_excluded


def document_evidence(notes, terms, instant, historical, explicit_time):
    records, _ = _document_evidence_detailed(notes, terms, instant, historical, explicit_time)
    return records


def answer(memory, query, scope, as_of=None, history=False, *, bound_mode=False, include_history=None, operation=None):
    if operation is not None:
        scope, bound_mode = operation.effective_scope, operation.bound_mode
    if include_history is not None:
        history = include_history
    if type(history) is not bool:
        raise ValueError('history must be boolean')
    instant = cutoff(as_of)
    explicit = history or as_of is not None
    terms = set(tokens(query))
    scope = memory.resolve_scope(scope)
    with memory._catalog_read():
        revision = memory.catalog.revision()
        notes = [n for n in memory.notes() if scope_matches(n['scope'], scope, bound=bound_mode)]
        resolver = EffectiveTime(notes, instant)
        excluded = []
        groups = memory._observations(scope, as_of=instant, include_history=history, bound_mode=bound_mode,
                                      operation=operation, resolver=resolver, excluded=excluded)
        records, doc_bitemporal_excluded = _document_evidence_detailed(
            notes, terms, instant, history, explicit, resolver=resolver)
        obs_bitemporal_excluded = any(terms.intersection(tokens(text)) for text in excluded)

        for group in groups:
            evidence = group['history'] if history else group.get('conflicting_evidence', group['current_evidence'])
            if not terms.intersection(tokens(group['subject'] + ' ' + group['predicate'])) and not any(
                terms.intersection(tokens(item['value'] + ' ' + item['quote'])) for item in evidence
            ):
                continue
            for item in evidence:
                if item.get('state'):
                    state = item['state']
                elif item in group['current_evidence']:
                    state = 'current'
                elif item in group.get('conflicting_evidence', []):
                    state = 'disputed'
                else:
                    status = 'accepted' if item['role'] == 'user' and item['authority'] else 'experimental'
                    state = temporal({**item, 'type': item['kind'], 'date': item['occurred_at'], 'status': status}, instant)['state']
                    if state == 'current':
                        state = 'superseded'
                records.append({**item, 'subject': group['subject'], 'predicate': group['predicate'], 'state': state})

        conflicts = [r for r in records if r['state'] == 'disputed']
        bitemporal_filtered = doc_bitemporal_excluded or obs_bitemporal_excluded
        if not explicit and not conflicts and not bitemporal_filtered:
            return None  # Ordinary current answers keep the existing recall/synthesis path.
        if conflicts and not history:
            records = conflicts
        records.sort(key=lambda r: (r['occurred_at'] or r.get('source_date') or '', r['source']))
        citations = list(dict.fromkeys(r['source'] for r in records))
        bindings = memory.catalog.bindings(citations)
        if (
            not records
            or {b['source'] for b in bindings} != set(citations)
            or not memory.validate_sources(bindings)
            or memory.catalog.revision() != revision
        ):
            return {'status': 'insufficient_evidence', 'answer': '没有足够的已审阅来源支持该时间范围。', 'citations': []}
    support = [{'citation': r['source'], 'quote': r['quote']} for r in records]
    status = (
        'historical_evidence'
        if history
        else 'conflicting_evidence'
        if conflicts
        else 'as_of_evidence'
        if as_of is not None
        else 'current_evidence'
    )
    text = '已审阅来源存在冲突，无法确定该事实。' if status == 'conflicting_evidence' else '\n'.join(r['quote'] for r in records)
    return {
        'status': status,
        'answer': text,
        'as_of': instant.isoformat(),
        'timeline': records,
        'citations': citations,
        'support': support,
        'time_basis': 'bi-temporal valid_from/valid_to/invalidated_by and source occurrence; current source admission',
    }
