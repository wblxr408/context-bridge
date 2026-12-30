"""Consumer checks for the managed native process with a cold template engine."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import json

ROOT=Path(__file__).resolve().parents[1]


class NativeStartup(unittest.TestCase):
    def test_prompt_engine_is_not_required_to_discover_or_read_notes(self):
        # Reject early grammar loading in this separate interpreter only.
        # Render real upstream templates through the original router afterwards.
        code = """
import asyncio, importlib.abc, sys
sys.path.insert(0,sys.argv[1])
class ColdGrammar(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname=='pybars':
            raise RuntimeError('Prompt rendering requested before first prompt')
guard=ColdGrammar()
sys.meta_path.insert(0,guard)
from shared_inference import install_native_providers
install_native_providers()
from basic_memory.mcp.server import mcp
from basic_memory.api.v2.routers.prompt_router import template_loader
async def use():
    tools=await mcp.list_tools()
    assert 'bm_read' in {t.name for t in tools}
    sys.meta_path.remove(guard)
    from basic_memory.api.template_loader import template_loader as real
    for value in ('ORBIT','退款示例'):
        args=dict(query=value,has_results=False,result_count=0)
        rendered=await template_loader.render('prompts/search.hbs',args)
        assert rendered==await real.render('prompts/search.hbs',args)
        assert value in rendered
asyncio.run(use())
"""
        with tempfile.TemporaryDirectory() as d:
            vault=Path(d)/'vault'
            vault.mkdir()
            native=Path(d)/'native'
            native.mkdir()
            (native/'config.json').write_text(json.dumps(dict(projects={'main':{'path':str(vault)}},
                    default_project='main',logfire_enabled=False,logfire_send_to_logfire=False)),encoding='utf8')
            result=subprocess.run([sys.executable,'-I','-B','-c',code,str(ROOT/'app')],cwd=d,
                env=dict(os.environ,ENGINEERING_MEMORY_HOME=d,ENGINEERING_MEMORY_NATIVE_RAW='1',
                         BASIC_MEMORY_HOME=str(vault),BASIC_MEMORY_CONFIG_DIR=str(native),
                         BASIC_MEMORY_AUTO_UPDATE='false',HF_HUB_OFFLINE='1'),
                capture_output=True,timeout=60)
            self.assertEqual(result.returncode,0,result.stderr.decode('utf8','replace')[-600:])
