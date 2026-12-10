"""Repeat actual governed retrieval against a fixed local corpus; no model calls."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def evaluate(count=1000, samples=12, app_root=None):
    sys.path.insert(0, str(app_root or ROOT / 'app'))
    from memory_runtime import MemoryRuntime, markdown, parse_note
    from admission import review
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        vault = root / 'vault'
        vault.mkdir()
        try:
            memory = MemoryRuntime(vault, root / 'state.sqlite', use_models=False, catalog_events=True)
        except TypeError as exc:
            if 'catalog_events' not in str(exc):
                raise
            memory = MemoryRuntime(vault, root / 'state.sqlite', use_models=False)
        try:
            def source(name, body, scope='D:/benchmark'):
                path = vault / (name + '.md')
                path.write_text(markdown({'title': name, 'scope': scope, 'permalink': 'main/' + name}, body), encoding='utf-8')
                note = parse_note(path, vault)
                review(memory.db, note, 'accepted', scope, 'Controlled retrieval evaluation source',
                       {'current_spans': [body], 'effective_metadata': {'status': 'verified', 'type': 'pattern',
                        'verified_at': datetime.now(timezone.utc).isoformat()}})
            source('refund', 'ORBIT refund must produce exactly one business effect.')
            source('支付规则', '退款业务必须幂等，同一业务只产生一次扣款。')
            source('version', 'Package sdk.v2-client uses stable operation identifiers.')
            source('foreign', 'ORBIT refund uses the other project policy.', 'D:/foreign')
            for i in range(count):
                source('archive-' + str(i), ('Unrelated archive record ' + str(i) + ' describes garden watering intervals. ') * 20)
            cases = [('ORBIT refund', 'D:/benchmark', {'main/refund'}),
                     ('退款 幂等', 'D:/benchmark', {'main/支付规则'}),
                     ('sdk.v2-client', 'D:/benchmark', {'main/version'}),
                     ('ORBIT refund', 'D:/absent', set())]
            elapsed = []
            for sample in range(samples + 1):
                for query, scope, expected in cases:
                    started = time.perf_counter()
                    found = memory.recall(query, scope=scope, mode='text', graph_hops=0)
                    duration = (time.perf_counter() - started) * 1000
                    actual = {r['permalink'] for r in found['results']}
                    if actual != expected:
                        raise AssertionError((query, scope, expected, actual))
                    if sample:
                        elapsed.append(duration)
            revision_times = []
            for _ in range(samples * 4):
                started = time.perf_counter()
                revision = memory.query_revision()
                revision_times.append((time.perf_counter() - started) * 1000)
            def timing(values):
                return {'p50_ms': round(statistics.median(values), 4),
                        'p95_ms': round(sorted(values)[int(.95 * (len(values) - 1))], 4)}
            return {'corpus_notes': count + 4, 'samples_per_case': samples,
                    'quality_cases': len(cases), 'quality_failures': 0, 'warm_recall': timing(elapsed),
                    'warm_revision': timing(revision_times),
                    'revision_response_bytes': len(json.dumps(revision, ensure_ascii=False).encode('utf-8')),
                    'catalog_events': getattr(memory, '_catalog_events', False),
                    'provider_tokens': None, 'scope': 'Synthetic local text retrieval, no end-to-end model quality claim'}
        finally:
            memory.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path)
    parser.add_argument('--notes', type=int, default=1000)
    parser.add_argument('--samples', type=int, default=12)
    parser.add_argument('--app-root', type=Path)
    options = parser.parse_args()
    result = evaluate(options.notes, options.samples, options.app_root)
    serialized = json.dumps(result, ensure_ascii=False, indent=2)
    if options.output:
        options.output.write_text(serialized + '\n', encoding='utf-8')
    print(serialized)
