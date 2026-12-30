"""Targeted, journaled code upgrades under the existing listener's ownership lock."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from urllib.parse import urlsplit
from uuid import uuid4

from deployment import Backup, NATIVE_NAME, build_native_hook, native_binary, restore
from canonical import canonical_path
from knowledge_signals import resolve_active_rail_provenance

HANDOFF_SCRIPTS = ('requirements.py','retention.py')


def handoff_updates(source,roots,previous):
    """Only the two installed handoff policies are owned by this upgrade."""
    if not roots:return {}
    expected={}
    if previous:
        last=Path(previous['receipt'])
        record=json.loads(last.read_text(encoding='utf-8'))
        if record.get('checkpoint_targets'):
            manifest=last.parent/record.get('adapters','adapters')/'restore.json'
            expected={Path(item['target']):item['installed_text']
                      for item in json.loads(manifest.read_text(encoding='utf-8'))['files']
                      if item['target'] in record['checkpoint_targets']}
    selected={}
    for name in HANDOFF_SCRIPTS:
        text=owned(source/'context-bridge'/'scripts'/name,source).read_text(encoding='utf-8')
        compile(text,name,'exec')
        for root in roots:
            target=owned(Path(root)/'scripts'/name,root)
            prior=target.read_text(encoding='utf-8')
            if target in expected and prior!=expected[target]:
                raise ValueError('Local handoff changes require review before replacing '+str(target))
            selected[target]=(prior,text)
    return selected


def atomic_json(path, value):
    temporary = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, path)


def owned(path, root):
    """Resolve every existing component before moving any application directory."""
    path = Path(path).absolute();root = canonical_path(root)
    parent = path if path.exists() else path.parent
    actual = canonical_path(parent)
    if actual != parent or not actual.is_relative_to(root):
        raise ValueError('Runtime deployment path is redirected or outside the selected service')
    return path


def _rename_app(home, source, target):
    """Allow Windows to release recently closed app handles under the writer lock."""
    for delay in (.02, .04, .08, .16, .32, None):
        current, destination = owned(source, home), owned(target, home)
        try:
            return current.rename(destination)
        except OSError as exc:
            if os.name != 'nt' or getattr(exc, 'winerror', None) not in (5, 32, 33) or delay is None:
                raise
            time.sleep(delay)


def copy_app(source, destination, *, previous=None):
    app = canonical_path(Path(source) / 'app')
    for path in app.rglob('*'):
        if canonical_path(path) != path:
            raise ValueError('Runtime source contains a redirected path; select an ordinary reviewed release')
    shutil.copytree(app, destination, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo', NATIVE_NAME))
    build_native_hook(source,destination,previous=previous)


@contextmanager
def stopped_listener(home):
    """A caller declaring an offline service must still own the real OS lock."""
    import msvcrt
    lock = owned(home / 'listener.lock', home).open('a+b')
    try:
        lock.seek(0)
        try:msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:raise RuntimeError('The selected listener still owns its state; no runtime was changed') from exc
        yield
    finally:lock.close()


class AdapterBackup(Backup):
    def write(self, path, content):
        self.remember(path)
        entry=next(item for item in self.entries if item['target']==str(Path(path).absolute()))
        entry.update(installed_text=content,stage='prepared')
        self.flush()
        super().write(path,content)
        entry['stage']='installed'
        self.flush()


def _service_rail(home, *, validate=False):
    try:
        config = json.loads((Path(home) / 'config.json').read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        config = {}
    rail = resolve_active_rail_provenance(config)
    if validate and config.get('knowledge_context', {}).get('rail_release') and not rail['rail_compatibility_verified']:
        raise UpgradeFailure('ContextRail compatibility check failed: ' + rail['rail_compatibility_error'], True)
    return rail


def release_info(root, home=None, *, validate=False):
    """Use the selected service's binding even when installing from a separate source."""
    return _source_info(root, _service_rail(home if home is not None else root, validate=validate))


def _source_info(root, rail):
    """A Git ID identifies the base rather than any local, uncommitted changes."""
    root=Path(root)
    info={'source':str(root),'revision':None,'dirty':None,'rail_declared_revision':None,**rail}
    try:
        def git(*args):
            return subprocess.run(['git','-C',str(root),*args],capture_output=True,
                                  text=True,check=True,timeout=10).stdout.strip()
        if Path(git('rev-parse','--show-toplevel')).resolve()==root:
            info.update(revision=git('rev-parse','HEAD'),
                        dirty=bool(git('status','--porcelain','--','app','native-hook/main.go','native-hook/mcp.go','native-hook/stdio.go',
                                       'native-hook/compat_windows.go','requirements.txt','basic-memory-mcp-bridge.py',
                                       'context-bridge/scripts/requirements.py','context-bridge/scripts/retention.py')))
    except (OSError,subprocess.SubprocessError):
        pass  # An unpacked distribution need not be a Git checkout.
    try:
        lines=(root/'requirements.txt').read_text(encoding='utf-8-sig').splitlines()
        for line in lines:
            name, _, url = line.partition('@')
            if name.strip().lower() == 'contextrail' and url.strip().startswith('git+'):
                path = urlsplit(url.split(';', 1)[0].strip()).path
                _, separator, revision = path.rpartition('@')
                if separator:
                    info['rail_declared_revision'] = revision.strip() or None
                break
    except FileNotFoundError:
        pass
    # Existing receipt readers use this key. Historical receipts remain valid as written.
    info['rail_revision'] = info['rail_configured_revision'] or info['rail_declared_revision']
    return info


def pointer(home):
    try:return json.loads((home / 'runtime-deployment.json').read_text(encoding='utf-8'))
    except FileNotFoundError:return None


def schedule_receipt(home, receipt=None, *, bind=False):
    """The active pointer can still (or already) refer to the previous app."""
    journal=home/'schedule-recovery.json'
    try:intent=json.loads(journal.read_text(encoding='utf-8'))
    except FileNotFoundError:
        if bind:raise
        return
    pending=intent.get('pending_receipt')
    if pending:
        if not receipt or Path(receipt).absolute()!=Path(pending):
            raise ValueError('Resume the interrupted managed operation with --runtime-restore '+pending)
        record=json.loads(owned(receipt,home/'backups').read_text(encoding='utf-8'))
        if record['id']!=intent['pending_id']:
            raise ValueError('The receipt does not identify the interrupted managed operation')
    elif bind:
        target=owned(receipt,home/'backups')
        record=json.loads(target.read_text(encoding='utf-8'))
        intent.update(pending_receipt=str(target),pending_id=record['id'])
        atomic_json(journal,intent)


def rollback(home, receipt, *, validate_only=False):
    home = canonical_path(home);receipt = owned(receipt, home / 'backups')
    record = json.loads(receipt.read_text(encoding='utf-8'))
    if record.get('kind') != 'runtime-upgrade-v1' or record['service'] != str(home):
        raise ValueError('This receipt does not own the selected runtime')
    current = pointer(home)
    selected={'id':record['id'],'receipt':str(receipt)}
    destination=record.get('restore_pointer',record['prior_pointer'])
    if record['state'] == 'restored':
        if current != destination:raise ValueError('A newer runtime has replaced this restored generation')
        return {'state': 'restored', 'receipt': str(receipt)}
    if (record['state']=='activated' and current!=selected) or current not in (record['prior_pointer'],selected,destination):
        raise ValueError('A newer runtime owns the service; stale rollback rejected')
    folder = receipt.parent
    adapters = owned(folder / record.get('adapters','adapters'),folder)
    fallback = bool(record.get('using_fallback', record['state']=='activated' and record.get('fallback_source')))
    fallback_target = record.get('fallback_transport')
    fallback_updates={}
    if fallback and record.get('transport') and fallback_target is None:
        raise ValueError('Missing reviewed fallback transport')
    if fallback and fallback_target is not None:
        fallback_updates[Path(record['transport'])]=fallback_target
    if (adapters / 'restore.json').exists():
        changes = json.loads((adapters / 'restore.json').read_text(encoding='utf-8'))
        for item in changes['files']:
            expected = item.get('installed_text')
            target = Path(item['target'])
            if fallback and str(target) in record.get('checkpoint_targets',[]):
                fallback_updates[target]=record['fallback_scripts'][target.name]
            actual = target.read_text(encoding='utf-8') if target.exists() else None
            prior = (adapters / item['backup']).read_text(encoding='utf-8') if item['existed'] else None
            allowed = [expected] if expected is not None else [prior]
            if record['state']=='restoring' or item.get('stage')=='prepared':
                allowed.append(prior)
            if fallback and record['state']=='restoring' and target in fallback_updates:
                allowed.append(fallback_updates[target])
            if actual not in allowed:
                raise ValueError('An adapter or handoff script changed after deployment; preserve it for review: '+str(target))
    if validate_only:return
    original = owned(folder / 'previous-app', home)
    # No model, source, queue, admission, budget, or user configuration is restored.
    if fallback:
        next_receipt=folder/'fallback-receipt.json'
        destination={'id':record['id']+'-fallback','receipt':str(next_receipt)}
    record.update(state='restoring',using_fallback=fallback,restore_pointer=destination)
    atomic_json(receipt,record)
    try:
        if original.exists():
            chosen = owned(folder / ('fallback-app' if fallback else 'previous-app'), home)
            staged = owned(folder / ('restore-' + uuid4().hex), home)
            shutil.copytree(chosen, staged, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
            active = owned(home / 'app', home)
            if active.exists():_rename_app(home, active, folder / ('retired-' + uuid4().hex))
            _rename_app(home, staged, active)
        if (adapters / 'restore.json').exists():restore(adapters)
        if fallback:
            # Each retry begins with the original adapters restored. Never
            # publish a partially written fallback manifest left by a crash.
            recovery=folder/('fallback-adapters-'+uuid4().hex)
            if fallback_updates:
                staged_adapters=AdapterBackup(recovery,fallback_updates)
                for target,text in fallback_updates.items():
                    staged_adapters.write(target,text)
            atomic_json(next_receipt,{'kind':record['kind'],'id':destination['id'],'service':str(home),
                'source':record['fallback_source'],'release':record.get('fallback_release'),
                'prior_pointer':record['prior_pointer'],'state':'activated','adapters':recovery.name,
                'checkpoint_targets':record.get('checkpoint_targets',[]),
                'adapter_policy':'previous SDK with active service binding and selected transport',
                'transport':record.get('transport')})
        atomic_json(home / 'runtime-deployment.json', destination)
        record['state'] = 'restored';atomic_json(receipt, record)
    except Exception as exc:
        raise UpgradeFailure('Runtime recovery is incomplete; listener must remain stopped until this receipt is resumed', False) from exc
    return {'state': 'restored', 'receipt': str(receipt)}


class UpgradeFailure(RuntimeError):
    def __init__(self, message, recovered):
        super().__init__(message);self.recovered = recovered


def activate(home, source, *, fallback_source=None, package=None, plugins=(), transport=None,checkpoint_roots=(),managed=False):
    home = canonical_path(home);source = canonical_path(source)
    active = owned(home / 'app', home)
    rail = _service_rail(home, validate=True)
    identity = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:8]
    backups = home / 'backups';backups.mkdir(exist_ok=True);owned(backups, home)
    folder = backups / ('runtime-' + identity);folder.mkdir()
    receipt = folder / 'receipt.json'
    record = {'kind': 'runtime-upgrade-v1', 'id': identity, 'service': str(home), 'source': str(source),
              'fallback_source': str(canonical_path(fallback_source)) if fallback_source else None,
              'prior_pointer': pointer(home), 'state': 'preparing','release':_source_info(source, rail),
              'package':str(package) if package else None,'plugins':[str(p) for p in plugins],
              'transport':str(Path(transport).absolute()) if transport else None}
    atomic_json(receipt, record)
    if managed:schedule_receipt(home,receipt,bind=True)
    try:
        policies=handoff_updates(source,tuple(checkpoint_roots),record['prior_pointer'])
        record['checkpoint_targets']=[str(target) for target in policies]
        staged = folder / 'candidate-app';copy_app(source, staged, previous=native_binary(home))
        if fallback_source:
            copy_app(fallback_source, folder / 'fallback-app', previous=native_binary(home))
            record['fallback_release']=_source_info(canonical_path(fallback_source), rail)
            if transport:
                record['fallback_transport']=(Path(fallback_source)/'basic-memory-mcp-bridge.py').read_text(encoding='utf-8')
            if policies:
                base=canonical_path(fallback_source)
                record['fallback_scripts']={}
                for name in HANDOFF_SCRIPTS:
                    text=owned(base/'context-bridge'/'scripts'/name,base).read_text(encoding='utf-8')
                    compile(text,name,'exec')
                    record['fallback_scripts'][name]=text
        record['state'] = 'prepared';atomic_json(receipt, record)
        _rename_app(home, active, folder / 'previous-app')
        record['state'] = 'previous_retained';atomic_json(receipt, record)
        _rename_app(home, staged, active)
        atomic_json(home / 'runtime-deployment.json', {'id': identity, 'receipt': str(receipt)})
        record['state'] = 'runtime_selected';atomic_json(receipt, record)
        allowed = ([Path(package)] if package else []) + [Path(p) for p in plugins] + ([Path(transport)] if transport else [])
        allowed.extend(policies)
        if allowed:
            backup = AdapterBackup(folder / 'adapters', allowed)
            if package:
                from adapter_reconcile import reconcile
                result = reconcile(home, package=package, plugins=plugins, backup=backup)
                if result['blocked']:raise ValueError('Native adapter contract requires review: ' + json.dumps(result['blocked']))
            if transport:backup.write(Path(transport), (source / 'basic-memory-mcp-bridge.py').read_text(encoding='utf-8'))
            for target,(prior,text) in policies.items():
                if target.read_text(encoding='utf-8')!=prior:
                    raise ValueError('Local handoff changed during upgrade: '+str(target))
                backup.write(target,text)
        record['state'] = 'activated';atomic_json(receipt, record)
        return {'state': 'activated', 'receipt': str(receipt), 'service': str(home), 'release': record['release']}
    except Exception as exc:
        try:rollback(home, receipt)
        except Exception as recovery:
            raise UpgradeFailure('Upgrade and recovery need review; listener remains stopped. ' + str(recovery), False) from exc
        raise UpgradeFailure('Upgrade rejected; prior code restored. ' + str(exc), True) from exc


def run(args):
    import install
    home = canonical_path(args.home)
    if args.already_stopped:
        with stopped_listener(home):
            # An interrupted managed switch must also restore scheduler intent.
            schedule_receipt(home)
            if args.runtime_restore:return rollback(home, args.runtime_restore)
            return activate(home, args.source, fallback_source=args.rollback_source)
    if home != canonical_path(install.SERVICE):
        raise ValueError('Only the existing scheduled listener is managed; custom services must be stopped explicitly')
    # The existing task action and B03 wrapper remain the scheduling authority.
    # Reject stale receipts and manual changes before stopping a healthy
    # service. Rollback repeats the ownership check under the real byte lock.
    if args.runtime_restore:rollback(home,args.runtime_restore,validate_only=True)
    else:_service_rail(home, validate=True)  # Rechecked under the writer lock in activate().
    previous, ownership = install.quiesce(runtime_restore=args.runtime_restore);restart = False
    try:
        if args.runtime_restore:
            result=rollback(home,args.runtime_restore)
        else:
            user = install.USER
            result=activate(home, args.source, fallback_source=args.rollback_source,managed=True,
                package=install.PYTHON.parent.parent / 'Lib/site-packages/basic_memory',
                plugins=[user / '.codex/plugins/cache/basic-memory', user / '.claude/plugins/cache/basicmachines-co/basic-memory'],
                checkpoint_roots=[user / '.codex/skills/context-bridge',user / '.agents/skills/context-bridge'],
                transport=user / '.codex/bin/basic-memory-mcp-bridge.py')
        restart=True
        return result
    except UpgradeFailure as exc:
        restart = exc.recovered;raise
    finally:
        ownership.close()
        if restart:install.resume_schedule(previous)
