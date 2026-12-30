"""Reviewable, targeted config transforms and deployment backups."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import tomllib
from datetime import datetime,timezone
from uuid import uuid4
import sys
import copy
sys.path.insert(0,str(Path(__file__).parent/'app'))
from canonical import canonical_path
from hook_mcp import owns_event
from memory_integration import append_hook_config

EMBEDDING='sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2'
RERANKER='BAAI/bge-reranker-base'

def patch_toml(raw,python,bridge=None):
    server=tomllib.loads(raw).get('mcp_servers',{}).get('basic-memory')
    if not isinstance(server,dict) or 'url' in server or server.get('type','stdio')!='stdio':
        raise ValueError('The existing Codex Basic Memory server must be a local stdio route')
    current=server.get('args',[])
    target=str(bridge or Path.home()/'.codex/bin/basic-memory-mcp-bridge.py')
    if current==['mcp'] or current==[target]:
        arguments=[target]
    elif (isinstance(current,list) and len(current) in (2,3) and
          current[0]=='-u' and isinstance(current[1],str) and Path(current[1])==Path(target)
          and current[2:] in ([],['--bind-project-cwd'])):
        arguments=current
    elif bridge is None and (not current or current==['bridge.py']):
        # Legacy library callers may only be changing an existing interpreter.
        arguments=current
    else:
        raise ValueError('Unsupported Codex basic-memory args; expected mcp or the installed bridge')
    lines=raw.splitlines();out=[];table='';command=False;hooks=False;has_feature_table=False
    pending=None
    for line in lines:
        if pending is not None:
            pending+='\n'+line
            try:tomllib.loads(pending)
            except tomllib.TOMLDecodeError:continue
            pending=None
            out.append('args = '+json.dumps(arguments))
            continue
        header=re.fullmatch(r'\s*\[([^\[\]]+)\]\s*(?:#.*)?',line)
        if header:
            if table=='features' and not hooks:out.append('hooks = true');hooks=True
            table=header.group(1)
            has_feature_table|=table=='features'
        if table=='mcp_servers.basic-memory' and re.match(r'\s*command\s*=',line):
            line='command = '+json.dumps(str(python));command=True
        if table=='mcp_servers.basic-memory' and re.match(r'\s*args\s*=',line):
            try:tomllib.loads(line)
            except tomllib.TOMLDecodeError:
                pending=line
                continue
            line='args = '+json.dumps(arguments)
        if table=='features' and re.match(r'\s*(hooks|codex_hooks)\s*=',line):
            # Prefer the current native key and avoid two conflicting aliases.
            if hooks:continue
            line='hooks = true';hooks=True
        out.append(line)
    if table=='features' and not hooks:out.append('hooks = true');hooks=True
    if not has_feature_table:out+=['','[features]','hooks = true']
    if not command:raise ValueError('Existing basic-memory command is missing; cannot infer server configuration')
    result='\n'.join(out)+'\n'
    parsed=tomllib.loads(result)
    if (parsed['mcp_servers']['basic-memory']!={**server,'command':str(python),**({'args':arguments} if 'args' in server else {})}
            or parsed['features']['hooks'] is not True):raise ValueError('Configuration transform did not preserve target contract')
    return result

def patch_service(config,cache):
    return {**config,'memory_models':True,'model_cache':str(cache),'memory_embedding_model':EMBEDDING,'memory_reranker_model':RERANKER}

def patch_claude(config,python,bridge):
    result=copy.deepcopy(config)
    server=result.get('mcpServers',{}).get('basic-memory')
    if not isinstance(server,dict) or server.get('type','stdio')!='stdio':
        raise ValueError('The existing Claude Basic Memory server must be a known local stdio route')
    args=server.get('args',[])
    if args!=['mcp'] and args!=[str(bridge)]:
        raise ValueError('Existing Claude memory command has extra options; preserve them through an explicit supported adapter')
    server.update(type='stdio',command=str(python),args=[str(bridge)])
    return result

def patch_basic_memory(config,cache):
    return {**config,'semantic_search_enabled':True,'semantic_embedding_provider':'fastembed','semantic_embedding_model':EMBEDDING,
            'semantic_embedding_dimensions':384,'semantic_embedding_cache_dir':str(cache),'semantic_embedding_threads':2,
            'semantic_embedding_parallel':1,'semantic_embedding_batch_size':16,'reranker_enabled':True,
            'reranker_provider':'fastembed','reranker_model':RERANKER,'reranker_candidates':20}

def hook_command(python,service,kind=None):
    if kind not in (None,'codex','claude'):raise ValueError('Unknown native Hook client')
    command='"'+str(python)+'" "'+str(service/'app/memory_cli.py')+'" hook'
    return command if kind is None else command+' --kind '+kind

CODEX_MEMORY_EVENTS=('SessionStart','UserPromptSubmit','PreToolUse','PostToolUse')
NATIVE_NAME='native-hook.exe' if os.name=='nt' else 'native-hook'


def native_binary(service):
    return Path(service)/'app'/NATIVE_NAME


def build_native_hook(source, destination, *, previous=None):
    """Build from the selected release into a private staging directory, offline.

    A code-only upgrade may not rewrite client settings. Keep the installed
    launcher usable with old listeners via its existing Python fallback.
    """
    source=canonical_path(source)/'native-hook'/'main.go'
    target=Path(destination)/NATIVE_NAME
    compiler=shutil.which('go')
    if source.is_file() and compiler:
        if canonical_path(source)!=source:
            raise ValueError('Redirected native Hook source')
        env=dict(os.environ,CGO_ENABLED='0',GOENV='off',GOFLAGS='',GOPROXY='off',
                 GOSUMDB='off',GOWORK='off',GOTOOLCHAIN='local')
        # Windows hosts supply redirected stdio. Avoid creating an additional
        # console host for a short-lived, noninteractive Hook invocation.
        flags=['-ldflags=-H=windowsgui -s -w'] if os.name=='nt' else []
        sources=[source]
        optional = ['mcp.go', 'stdio.go']
        if os.name == 'nt':
            optional.append('compat_windows.go')
        for filename in optional:
            relay=source.with_name(filename)
            if relay.is_file():
                if canonical_path(relay)!=relay:
                    raise ValueError('Redirected native Hook relay')
                sources.append(relay)
        subprocess.run([compiler,'build','-trimpath',*flags,'-o',str(target),*map(str,sources)],
                       cwd=source.parent,env=env,check=True,timeout=120)
        return target
    if previous and previous.is_file():
        if canonical_path(previous)!=previous:
            raise ValueError('Redirected installed Hook launcher')
        shutil.copy2(previous,target)
        return target
    return None


def native_command(python,service,kind,*,windows=False):
    if kind not in ('codex','claude'):
        raise ValueError('Unknown native Hook client')
    home=Path(service).as_posix()
    args=[native_binary(service).as_posix(),'--home',home,'--client',kind,
          '--',Path(python).as_posix(),(Path(service)/'app/memory_cli.py').as_posix(),
          'hook','--home',home,'--kind',kind]
    if windows:
        return '& '+' '.join("'"+arg.replace("'","''")+"'" for arg in args)
    return shlex.join(args)

def windows_commands(python,service):
    """Only the two locally generated Codex commands, including the legacy submit hook."""
    if os.name!='nt':
        return {}
    paths=[Path(python).as_posix(),(service/'app/memory_cli.py').as_posix()]
    if all(c.isascii() and (c.isalnum() or c in '/:_-.') for path in paths for c in path):
        prefix=' '.join(paths)
    else:
        # A quoted executable needs PowerShell's call operator. Keep paths literal.
        prefix='& '+' '.join("'"+path.replace("'","''")+"'" for path in paths)
    return {hook_command(python,service):prefix+' hook',
            hook_command(python,service,'codex'):prefix+' hook --kind codex'}

def _hook_command(hook,kind):
    """Compare Claude exec form with our generated command without rewriting it."""
    if hook.get('type')!='command' or not isinstance(hook.get('command'),str):
        return None
    if 'args' not in hook:
        return hook['command']
    args=hook['args']
    if kind=='claude' and isinstance(args,list) and all(isinstance(arg,str) for arg in args):
        return shlex.join([hook['command'],*args])
    return None

def _joint_command(hook,service,kind):
    """A bound Rail command owns the combined submit or startup event."""
    command=_hook_command(hook,kind)
    if not command:
        return False
    try:
        args=shlex.split(command)
    except ValueError:
        return False
    home=Path(service).as_posix()
    prefix=[native_binary(service).as_posix(),'--home',home,'--client',kind,'--binding']
    return (args[:6]==prefix and len(args)>10 and re.fullmatch('rail-[0-9a-f]{32}',args[6]) is not None
            and args[7]=='--' and args[-2:]==['--bridge-home',home])


def native_hooks(config,python,service,kind):
    binary=native_binary(service)
    native=binary.is_file()
    if native and canonical_path(binary)!=binary.absolute():
        raise ValueError('Redirected installed Hook launcher')
    legacy=hook_command(python,service)
    ordinary=hook_command(python,service,kind)
    resident=native_command(python,service,kind)
    desired=resident if native else ordinary
    windows=windows_commands(python,service) if kind=='codex' else {}
    if windows:
        windows[resident]=native_command(python,service,kind,windows=True)
    template=append_hook_config({},desired,client=kind,session_windows=True)['hooks']
    updated=copy.deepcopy(config)
    for event,groups in template.items():
        entries=updated.setdefault('hooks',{}).setdefault(event,[])
        matches=[hook for group in entries for hook in group.get('hooks',[])
                 if _hook_command(hook,kind) in (legacy,ordinary,resident)]
        joint=[h for g in entries for h in g.get('hooks',[]) if _joint_command(h,service,kind)] \
            if event in ('UserPromptSubmit','SessionStart') else []
        matcher={k:v for k,v in groups[0].items() if k!='hooks'}
        mcp=owns_event(kind,event,entries,matcher)
        if mcp or joint:
            if matches or len(joint)+int(mcp)>1:
                raise ValueError('Conflicting native memory '+event+' commands')
            continue
        if len(matches)>1:
            raise ValueError('Ambiguous managed Hook in '+event)
        if not matches:
            entries.extend(groups)
            hook=groups[0]['hooks'][0]
        else:
            hook=matches[0]
            if 'args' in hook:
                if not native:
                    raise ValueError('Claude exec Hook requires the installed native launcher')
                continue
            command=hook['command']
            if 'commandWindows' in hook and (command not in windows or hook['commandWindows']!=windows[command]):
                continue  # Preserve a user-supplied platform override as a unit.
            if native or command==resident or kind=='claude':
                hook['command']=desired
        if windows:
            hook['commandWindows']=windows[hook['command']]
    return updated

class Backup:
    def __init__(self,folder,allowed):
        self.folder=Path(folder);self.folder.mkdir(parents=True,exist_ok=False)
        self.allowed=[Path(p).absolute() for p in allowed];self.entries=[]
    def check(self,path):
        path=Path(path).absolute()
        if not any(path==root or path.is_relative_to(root) for root in self.allowed):raise ValueError('Deployment target is not explicitly allowed')
        parent=path if path.exists() else path.parent
        while not parent.exists():parent=parent.parent
        actual=canonical_path(parent)
        # Deployment targets have been selected with their exact known junction targets.
        if not any(actual==root or actual.is_relative_to(root) or root.is_relative_to(actual) for root in self.allowed):raise ValueError('Deployment target is redirected outside the selected roots')
        return path
    def remember(self,path):
        path=self.check(path)
        if any(e['target']==str(path) for e in self.entries):return
        entry={'target':str(path),'existed':path.is_file()}
        if entry['existed']:
            saved=self.folder/(str(len(self.entries))+'-'+path.name)
            if path.suffix=='.sqlite':
                source=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True);dest=sqlite3.connect(saved)
                try:source.backup(dest)
                finally:source.close();dest.close()
            else:shutil.copy2(path,saved)
            entry['backup']=saved.name
        self.entries.append(entry);self.flush()
    def flush(self):
        temp=self.folder/(uuid4().hex+'.tmp')
        try:
            with temp.open('w',encoding='utf-8') as stream:
                json.dump({'allowed':[str(p) for p in self.allowed],'files':self.entries},stream,ensure_ascii=False,indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp,self.folder/'restore.json')
        finally:
            temp.unlink(missing_ok=True)
    def write(self,path,content):
        self.remember(path);path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
        temporary=path.with_name(path.name+'.'+uuid4().hex+'.tmp')
        try:
            temporary.write_text(content,encoding='utf-8')
            os.replace(temporary,path)
        finally:
            temporary.unlink(missing_ok=True)
    def copy(self,source,target):
        self.remember(target);target=Path(target);target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,target)

def restore(folder):
    folder=canonical_path(folder);data=json.loads((folder/'restore.json').read_text(encoding='utf-8'))
    guard=object.__new__(Backup);guard.allowed=[Path(p) for p in data['allowed']]
    for entry in reversed(data['files']):
        target=guard.check(entry['target'])
        if entry['existed']:
            if target.suffix=='.sqlite':
                source=sqlite3.connect((folder/entry['backup']).as_uri()+'?mode=ro',uri=True)
                destination=sqlite3.connect(target)
                try:source.backup(destination)
                finally:source.close();destination.close()
            else:
                temp=target.with_name(target.name+'.'+uuid4().hex+'.restore')
                try:
                    shutil.copy2(folder/entry['backup'],temp)
                    os.replace(temp,target)
                finally:
                    temp.unlink(missing_ok=True)
        elif target.is_file():target.unlink()
    return {'status':'restored','files':len(data['files'])}
