"""Reconnect compatible installed adapters during the existing reconciliation cycle."""
import ast,json,sys,time
from pathlib import Path
from uuid import uuid4

TARGETS={'ranked_search':'bm_search','read':'bm_read','context':'bm_context','write':'bm_write','edit':'bm_edit'}

def instrument(source,name):
    tree=ast.parse(source)
    funcs=[n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name==name]
    if len(funcs)!=1:raise ValueError('Unsupported native callable contract: '+name)
    fn=funcs[0];parameters={a.arg for a in [*fn.args.posonlyargs,*fn.args.args,*fn.args.kwonlyargs]}
    required={'project','output_format'}|({'query','page','page_size'} if name=='bm_search' else {'identifier'} if name in {'bm_read','bm_context','bm_edit'} else {'content'})
    compatible=required<=parameters
    installed=[d for d in fn.decorator_list if isinstance(d,ast.Call) and isinstance(d.func,ast.Name)
               and d.func.id=='governed' and d.args and isinstance(d.args[0],ast.Constant) and d.args[0].value==name]
    decorator='governed('+json.dumps(name)+('' if compatible else ',compatible=False')+')'
    if installed:
        if len(installed)!=1 or len(installed[0].args)!=1 or any(k.arg!='compatible' for k in installed[0].keywords):
            raise ValueError('Native adapter options changed; review required: '+name)
        current=installed[0];raw=source.encode('utf-8');lines=raw.splitlines(keepends=True)
        start=sum(map(len,lines[:current.lineno-1]))+current.col_offset
        end=sum(map(len,lines[:current.end_lineno-1]))+current.end_col_offset
        return (raw[:start]+decorator.encode('utf-8')+raw[end:]).decode('utf-8')
    lines=source.splitlines(keepends=True)
    lines.insert(fn.lineno-1,'@'+decorator+'\n')
    # Preserve module docstring and future imports.
    insert=0
    for n in tree.body:
        if isinstance(n,ast.Expr) and isinstance(n.value,ast.Constant) and isinstance(n.value.value,str) and n.lineno==1:insert=n.end_lineno
        elif isinstance(n,ast.ImportFrom) and n.module=='__future__':insert=n.end_lineno
    lines.insert(insert,'\nfrom basic_memory.engineering_memory_admission import governed\n')
    return ''.join(lines)

def instrument_hook(source):
    tree=ast.parse(source);raw=source.encode('utf-8');lines=raw.splitlines(keepends=True);changes=[]
    for node in ast.walk(tree):
        if not isinstance(node,ast.Call) or not isinstance(node.func,ast.Name) or node.func.id!='bm_search':continue
        if any(k.arg=='scope' for k in node.keywords):continue
        if node.args:raise ValueError('Unsupported automatic brief query contract; workspace scope requires review')
        end=sum(len(x) for x in lines[:node.func.end_lineno-1])+node.func.end_col_offset
        pos=raw.index(b'(',end)+1;changes.append(pos)
    for pos in sorted(changes,reverse=True):raw=raw[:pos]+b'scope=str(Path.cwd()),'+raw[pos:]
    return raw.decode('utf-8')

def replace(path,text,home,backup=None):
    old=path.read_text(encoding='utf-8') if path.exists() else None
    if old==text:return False
    if backup is not None:
        backup.write(path,text)
        return True
    folder=Path(home)/'adapter-backups'/f'{time.time_ns()}-{uuid4().hex}'
    folder.mkdir(parents=True)
    if old is not None:(folder/path.name).write_text(old,encoding='utf-8')
    (folder/'source.json').write_text(json.dumps({'path':str(path),'reason':'compatible_adapter_reconciliation'}),encoding='utf-8')
    tmp=path.with_suffix(path.suffix+'.engineering-tmp');tmp.write_text(text,encoding='utf-8');tmp.replace(path)
    return True

def reconcile(home,package=None,plugins=None,backup=None):
    home=Path(home);package=Path(package or Path.home()/'AppData/Roaming/uv/tools/basic-memory/Lib/site-packages/basic_memory')
    result={'changed':[],'blocked':[],'at':time.time()}
    pending=[]
    for module,name in TARGETS.items():
        path=package/'mcp/tools'/(module+'.py')
        try:
            text=instrument(path.read_text(encoding='utf-8'),name)
            if ',compatible=False' in text:result['blocked'].append({'path':str(path),'reason':'Native parameters changed; calls withheld until contract reviewed'})
            pending.append((path,text))
        except (OSError,ValueError,SyntaxError) as exc:result['blocked'].append({'path':str(path),'reason':str(exc)})
    bridge=('"""Host-owned admission adapter; no autonomous service."""\nimport os, sys\n'
            'from pathlib import Path\nfrom functools import partial\n'
            'home=Path(os.environ.get("ENGINEERING_MEMORY_HOME") or '+json.dumps(str(home.absolute()))+')\n'
            'sys.path.insert(0,str(home/"app"))\nfrom sdk_admission import governed as _governed\n'
            'governed=partial(_governed,service_home=home)\n')
    pending.insert(0,(package/'engineering_memory_admission.py',bridge))
    hook=package/'cli/commands/hook.py'
    try:
        pending.append((hook,instrument_hook(hook.read_text(encoding='utf-8'))))
    except (OSError,ValueError,SyntaxError) as exc:result['blocked'].append({'path':str(hook),'reason':str(exc)})
    if result['blocked']:
        result['sdk_state']='blocked_before_commit'
        return result
    applied=[]
    try:
        for path,text in pending:
            old=path.read_text(encoding='utf-8') if path.exists() else None
            if replace(path,text,home,backup):
                applied.append((path,old,text))
    except (ValueError,OSError) as exc:
        result['blocked'].append({'path':str(path),'reason':str(exc)})
        if backup is not None:
            # The deployment owns a durable rollback journal. Reverting here
            # as well would look like a manual edit to its installed entries.
            result['sdk_state']='rollback_required'
            return result
        result['sdk_state']='reverted'
        for path,old,text in reversed(applied):
            try:
                if path.read_text(encoding='utf-8')!=text:
                    raise ValueError('Newer manual change during SDK repair')
                if old is None:path.unlink()
                else:replace(path,old,home)
            except (ValueError,OSError) as rollback_error:
                result['blocked'].append({'path':str(path),'reason':str(rollback_error)})
                result['sdk_state']='recovery_required'
        return result
    result['changed'].extend('sdk_bridge' if path.name=='engineering_memory_admission.py' else str(path)
                             for path,_,_ in applied)
    result['sdk_state']='reconnect_required' if applied else 'current'
    roots=plugins if plugins is not None else [Path.home()/'.codex/plugins/cache/basic-memory',Path.home()/'.claude/plugins/cache/basicmachines-co/basic-memory']
    for root in roots:
        for path in Path(root).glob('**/hooks/hooks.json'):
            try:
                obj=json.loads(path.read_text(encoding='utf-8'));changed=False
                for event,verb in [('SessionStart','session-start'),('PreCompact','pre-compact')]:
                    for group in obj.get('hooks',{}).get(event,[]):
                        for hook in group.get('hooks',[]):
                            command=hook.get('command','')
                            if 'session_start.py' not in command and 'pre_compact.py' not in command:continue
                            harness='claude' if 'CLAUDE_PLUGIN_ROOT' in command else 'codex'
                            python=package.parent.parent.parent/'Scripts/python.exe'
                            hook['command']='"'+str(python)+'" -m basic_memory.cli.main hook '+verb+' --harness '+harness
                            changed=True
                if changed and replace(path,json.dumps(obj,ensure_ascii=False,indent=2)+'\n',home,backup):result['changed'].append(str(path))
            except (OSError,ValueError,TypeError) as exc:result['blocked'].append({'path':str(path),'reason':str(exc)})
    return result
