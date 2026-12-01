from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
from .store import Store


def main():
    parser = argparse.ArgumentParser(description='My Context 本地私人档案')
    parser.add_argument('command', choices=['serve', 'doctor', 'import', 'backup', 'reindex'], nargs='?', default='serve')
    parser.add_argument('--home', default=os.environ.get('MYCONTEXT_HOME', str(Path(__file__).resolve().parents[1])))
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--allow-import', action='append', default=[])
    parser.add_argument('--source')
    parser.add_argument('--family', default='chatgpt')
    args = parser.parse_args()
    store = Store(args.home)
    if args.allow_import:
        roots = store.setting('import_roots', [str(Path.home() / 'Downloads'), str(Path.home() / 'Documents' / 'Codex')])
        store.set_setting('import_roots', list(dict.fromkeys([*roots, *[str(Path(p).resolve()) for p in args.allow_import]])))
    if args.command == 'serve':
        import uvicorn
        from .main import create_app
        print(f'My Context: http://127.0.0.1:{args.port}', flush=True)
        print(f'本地资料: {store.root}', flush=True)
        application = create_app(args.home)
        server = uvicorn.Server(uvicorn.Config(application, host='127.0.0.1', port=args.port, access_log=False, log_level='warning'))
        application.state.server = server
        server.run()
    elif args.command == 'doctor':
        import importlib.util, sqlite3, sys
        print(json.dumps({'python':sys.version, 'home':str(store.root), 'sqlite':sqlite3.sqlite_version, 'database':str(store.db_path), 'modules':{m:bool(importlib.util.find_spec(m)) for m in ['fastapi','uvicorn','yaml','jsonschema']}}, ensure_ascii=False, indent=2))
    elif args.command == 'import':
        from .importer import import_source
        result = import_source(store, args.source, family=args.family)
        print(json.dumps({k:v for k,v in result.items() if k not in ['conversations','messages']}, ensure_ascii=False, indent=2))
    elif args.command == 'backup':
        from .backup import create_backup
        print(json.dumps(create_backup(store), ensure_ascii=False, indent=2))
    elif args.command == 'reindex':
        from .knowledge import reindex
        print(json.dumps(reindex(store), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
