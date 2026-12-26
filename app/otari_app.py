"""Launch competition surfaces without modifying installed memory services."""
import argparse
import json
import os
import sys
from pathlib import Path

from memory_runtime import MemoryRuntime
from otari_workflow import ResearchWorkflow


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['workbench', 'mcp', 'run'])
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--state', type=Path, default=Path('local-state/otari.sqlite'))
    parser.add_argument('--port', type=int)
    parser.add_argument('--query')
    parser.add_argument('--resume')
    parser.add_argument('--web', action='store_true')
    parser.add_argument('--analyze', action='store_true')
    args = parser.parse_args()
    token = os.environ.get('BRIDGE_WORKBENCH_TOKEN', '')
    if args.mode == 'workbench':
        if not token and sys.stdin.isatty():
            from getpass import getpass
            token = getpass('Choose a workbench token (16+ characters): ')
        if len(token) < 16 or not token.isascii() or not token.isprintable() or token != token.strip():
            parser.error('Set BRIDGE_WORKBENCH_TOKEN to at least 16 printable ASCII characters')
    config = json.loads(args.config.read_text(encoding='utf-8-sig'))
    vault = Path(config['vault']).absolute()
    vault.mkdir(parents=True, exist_ok=True)
    memory = MemoryRuntime(vault, args.state, use_models=config.get('memory_models', False))
    try:
        if args.mode == 'run':
            flow = ResearchWorkflow(memory, config)
            if not args.resume and not args.query:
                parser.error('run requires --query or --resume')
            task_id = args.resume or flow.create(args.query, web=args.web, analyze=args.analyze)['id']
            print(json.dumps(flow.run(task_id), ensure_ascii=False, indent=2))
        else:
            import uvicorn
            if args.mode == 'mcp':
                from otari_mcp import create_mcp_app
                application, port = create_mcp_app(memory, config), args.port if args.port is not None else 8766
            else:
                from otari_workbench import create_app
                port = args.port if args.port is not None else 8765
                if not 1 <= port <= 65535:
                    parser.error('The workbench requires a fixed port from 1 to 65535')
                origin = 'http://127.0.0.1' + (f':{port}' if port != 80 else '')
                application = create_app(ResearchWorkflow(memory, config), config_path=args.config.resolve(),
                                         workbench_origin=origin, workbench_token=token)
            uvicorn.run(application, host='127.0.0.1', port=port, access_log=False)
    finally:
        memory.close()


if __name__ == '__main__':
    main()
