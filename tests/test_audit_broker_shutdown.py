"""A failed endpoint handoff must leave uncertain writes recoverable."""
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from deferred_writes import result_value
from resource_broker import ResourceBroker
from resource_client import rpc


class BrokerHandoff(unittest.TestCase):
    def test_interrupted_endpoint_publication_releases_owner_and_preserves_write(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            first = ResourceBroker(home, {})
            write = first.writes.enqueue({'params': {'name': 'bm_write', 'arguments': {
                'title': 'Prior decision', 'content': 'Review the original receipt.'}}})
            first.writes.update(write['write_id'], state='running', attempts=1,
                                available=time.time() + 3600)
            with patch('resource_broker.os.replace', side_effect=PermissionError('publication interrupted')):
                with self.assertRaises(PermissionError):
                    first.start()

            released = threading.Event()
            def cleanup():
                first.close()
                released.set()
            threading.Thread(target=cleanup, daemon=True).start()
            self.assertTrue(released.wait(2), 'failed broker blocked listener shutdown')

            retry = ResourceBroker(home, {})
            try:
                retry.start()
                receipt = result_value(rpc(home, {'method': 'tools/call', 'id': 1,
                    'params': {'name': 'memory_write_status',
                               'arguments': {'write_id': write['write_id']}}}, timeout=3))
                self.assertEqual((receipt['write_id'], receipt['state'], receipt['attempts']),
                                 (write['write_id'], 'confirming', 1))
            finally:
                retry.close()
