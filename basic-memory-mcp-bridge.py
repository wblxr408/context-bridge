"""Per-chat stdio transport to the existing bounded memory owner."""
import os
from pathlib import Path
import sys
home=Path(os.environ.get('ENGINEERING_MEMORY_HOME') or Path.home()/'.codex/services/engineering-memory')
sys.path.insert(0,str(home/'app'))
from resource_client import main
if __name__=='__main__':main()
