"""Fixed-source governed retrieval through a real listener and shared worker.

This measures local lexical RPC latency, not a whole agent task or provider tokens.
Only SDK host instrumentation is replaced; no real package/plugin files are edited.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def evaluate(app_root, count=1000, samples=12):
    sys.path.insert(0, str(app_root))
    from listener import Service
    from memory_runtime import MemoryRuntime, markdown, parse_note
    from admission import review
    from resource_client import RemoteRuntime
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary);vault = home / 'vault';vault.mkdir()
        native = home / 'native';native.mkdir()
        config = {'vault': str(vault), 'memory_models': False, 'model_cache': str(home / 'models'),
                  'sources': [], 'reconcile_seconds': 86400, 'model': 'isolated-fixture',
                  'max_calls_per_hour': 1, 'max_calls_per_day': 1, 'max_tokens_per_day': 100000,
                  'resource_manager': {'enabled': True, 'request_seconds': 90}}
        (home / 'config.json').write_text(json.dumps(config), encoding='utf-8')
        (native / 'config.json').write_text(json.dumps({'projects': {'main': {'path': str(vault)}},
            'default_project': 'main', 'semantic_search_enabled': False, 'reranker_enabled': False,
            'sync_changes': True, 'logfire_enabled': False, 'logfire_send_to_logfire': False}), encoding='utf-8')
        memory = MemoryRuntime(vault, home / 'state.sqlite', use_models=False)
        def source(name, body, scope='D:/benchmark'):
            path = vault / (name + '.md')
            path.write_text(markdown({'title': name, 'scope': scope, 'permalink': 'main/' + name}, body), encoding='utf-8')
            review(memory.db, parse_note(path, vault), 'accepted', scope, 'Fixed local retrieval evaluation source',
                   {'current_spans': [body], 'effective_metadata': {'status': 'verified', 'type': 'pattern',
                    'verified_at': datetime.now(timezone.utc).isoformat()}})
        try:
            source('refund', 'ORBIT refund must produce exactly one business effect.')
            source('支付规则', '退款业务必须幂等，同一业务只产生一次扣款。')
            source('version', 'Package sdk.v2-client uses stable operation identifiers.')
            source('foreign', 'ORBIT refund uses the other project policy.', 'D:/foreign')
            for i in range(count):
                source('archive-' + str(i), ('Unrelated archive record ' + str(i) + ' describes garden watering intervals. ') * 20)
        finally:memory.close()
        environment = {'ENGINEERING_MEMORY_HOME': str(home), 'BASIC_MEMORY_CONFIG_DIR': str(native),
                       'BASIC_MEMORY_HOME': str(vault), 'BASIC_MEMORY_AUTO_UPDATE': 'false',
                       'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'}
        ready = threading.Event();services = [];errors = []
        def run():
            service = Service(home, config);services.append(service)
            process = service.process_one
            def complete_pass():process();ready.set()
            service.process_one = complete_pass
            try:service.run()
            except BaseException as exc:errors.append(exc);ready.set()
            finally:service.store.db.close()
        def timing(values):
            return {'p50_ms': round(statistics.median(values), 4),
                    'p95_ms': round(sorted(values)[int(.95 * (len(values) - 1))], 4)}
        with patch.dict(os.environ, environment), patch('adapter_reconcile.reconcile', return_value={'changed': [], 'blocked': []}):
            thread = threading.Thread(target=run, daemon=True);thread.start()
            remote = RemoteRuntime(home)
            try:
                if not ready.wait(50):raise TimeoutError('Isolated listener did not complete its first business queue pass')
                if errors:raise errors[0]
                cases = [('ORBIT refund', 'D:/benchmark', {'main/refund'}),
                         ('退款 幂等', 'D:/benchmark', {'main/支付规则'}),
                         ('sdk.v2-client', 'D:/benchmark', {'main/version'}),
                         ('ORBIT refund', 'D:/absent', set())]
                elapsed = [];revision_times = []
                for sample in range(samples + 1):
                    for query, scope, expected in cases:
                        started = time.perf_counter()
                        result = remote.recall(query, scope=scope, mode='text', graph_hops=0)
                        duration = (time.perf_counter() - started) * 1000
                        found = {r['permalink'] for r in result['results']}
                        if found != expected:raise AssertionError((query, expected, found))
                        if sample:elapsed.append(duration)
                for _ in range(samples * 4):
                    started = time.perf_counter();revision = remote.query_revision()
                    revision_times.append((time.perf_counter() - started) * 1000)
                return {'corpus_notes': count + 4, 'samples_per_case': samples,
                        'quality_cases': len(cases), 'quality_failures': 0,
                        'warm_lexical_rpc': timing(elapsed), 'warm_revision_rpc': timing(revision_times),
                        'revision_response_bytes': len(json.dumps(revision, ensure_ascii=False).encode('utf-8')),
                        'provider_tokens': None, 'model_inference': False,
                        'scope': 'Isolated actual listener/ResourceBroker/worker, fixed synthetic corpus, not whole-task quality/cost/P95',
                        'sdk_instrumentation': 'isolated; real user package/plugin rewrite disabled'}
            finally:
                (home / 'stop').touch()
                for service in services:service.wake.set()
                thread.join(20);remote.close()
                if thread.is_alive():raise TimeoutError('Isolated listener failed to release its worker')
                if errors:raise errors[0]


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--app-root', type=Path, default=ROOT / 'app')
    parser.add_argument('--notes', type=int, default=1000)
    parser.add_argument('--samples', type=int, default=12)
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    result = evaluate(options.app_root, options.notes, options.samples)
    options.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False))
