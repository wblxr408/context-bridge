"""Managed evidence responses must fit intact or leave the caller a recovery path."""
from contextlib import closing
from io import BytesIO
from pathlib import Path
import json
import os
import sqlite3
import sys
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
import mcp_proxy
from session_scope import canonicalize_scope


class ResponseBudget(unittest.TestCase):
    def test_full_evidence_larger_than_worker_frame_does_not_break_next_read(self):
        with tempfile.TemporaryDirectory() as directory:
            home=Path(directory)
            scope=canonicalize_scope(directory)
            (home/'config.json').write_text(json.dumps({'model_cache':directory}),encoding='utf-8')
            source='文'*700000+'本条仅限换货。'
            def recall(query,limit,**kwargs):
                return {'results':[{'excerpt':source,'permalink':f'main/{i}','scope':scope} for i in range(limit)]}
            db = self.enterContext(closing(sqlite3.connect(':memory:', check_same_thread=False)))
            api=SimpleNamespace(models=None,vault=home,db=db,resolve_scope=canonicalize_scope,
                                recall=recall,close=lambda:None)
            messages=[dict(jsonrpc='2.0',id=n,method='tools/call',params=dict(name='memory_recall',
                      arguments=dict(query='换货',limit=n))) for n in (2,1)]
            input_stream=BytesIO(b''.join(json.dumps(m).encode()+b'\n' for m in messages))
            output=BytesIO()
            with patch.dict(os.environ,ENGINEERING_MEMORY_HOME=directory,ENGINEERING_MEMORY_WORKER='1',
                            BRIDGE_SESSION_SCOPE=directory), \
                 patch.object(mcp_proxy,'runtime_from_config',return_value=api), \
                 patch.object(sys,'stdin',SimpleNamespace(buffer=input_stream)), \
                 patch.object(sys,'stdout',SimpleNamespace(buffer=output)):
                mcp_proxy.main()
            large,small=map(json.loads,output.getvalue().splitlines())
            self.assertEqual(large.get('error',{}).get('code'),-32001)
            self.assertEqual(large['id'],2)
            self.assertNotIn('result',large)
            self.assertTrue(large['error']['data']['limit_bytes']<large['error']['data']['required_bytes'])
            self.assertEqual(small['id'],1)
            self.assertEqual(small['result']['structuredContent']['result']['bound_scope'],scope)
            self.assertTrue(small['result']['structuredContent']['result']['results'][0]['in_session_scope'])
            self.assertEqual(small['result']['structuredContent']['result']['results'][0]['excerpt'],source)
