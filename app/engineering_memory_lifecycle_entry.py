"""Compatibility entry for the existing listener, preserving resource ownership.

The listener's ResourceBroker owns worker limits and idle reclamation. This
entry must not enumerate or trim unrelated MCP processes in other apps.
"""
from pathlib import Path
import runpy
import sys

def main():
    listener=Path(sys.argv[1]).resolve()
    expected=Path.home()/'.codex/services/engineering-memory/app/listener.py'
    if listener!=expected.resolve():raise ValueError('This entry owns only the existing EngineeringMemoryListener')
    sys.path.insert(0,str(listener.parent))
    sys.argv=[str(listener),*sys.argv[2:]]
    runpy.run_path(str(listener),run_name='__main__')

if __name__=='__main__':main()
