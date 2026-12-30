"""Per-chat stdio transport to the existing bounded memory owner."""
import os
from pathlib import Path
import sys
home=Path(os.environ.get('ENGINEERING_MEMORY_HOME') or Path.home()/'.codex/services/engineering-memory')
sys.path.insert(0,str(home/'app'))
from resource_client import main
if __name__ == '__main__':
    # Only a host that launches in its runtime workspace should opt in. Other
    # clients keep using MCP roots or their explicit, narrower startup scope.
    if '--bind-project-cwd' in sys.argv:
        sys.argv.remove('--bind-project-cwd')
        cwd = Path.cwd().resolve(strict=True)
        user = Path.home().resolve(strict=True)
        if (cwd != cwd.parent and cwd not in (user, user.parent) and
                not cwd.is_relative_to((user / 'basic-memory').resolve()) and
                not os.environ.get('BRIDGE_SESSION_SCOPE') and
                not any(arg.partition('=')[0] == '--session-scope' for arg in sys.argv[1:])):
            # A fixed Codex fallback may follow '--'. The scope binds this
            # connection and must never be passed through to that command.
            sys.argv[1:1] = ['--session-scope', str(cwd)]
    main()
