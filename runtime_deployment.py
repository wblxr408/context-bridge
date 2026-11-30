"""Targeted, journaled code upgrades under the existing listener's ownership lock."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

from deployment import Backup, restore
from canonical import canonical_path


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


def copy_app(source, destination):
    source = canonical_path(Path(source) / 'app')
    for path in source.rglob('*'):
        if canonical_path(path) != path:
            raise ValueError('Runtime source contains a redirected path; select an ordinary reviewed release')
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))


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
        super().write(path, content)
        next(item for item in self.entries if item['target'] == str(Path(path).absolute()))['installed_text'] = content
        self.flush()


def pointer(home):
    try:return json.loads((home / 'runtime-deployment.json').read_text(encoding='utf-8'))
    except FileNotFoundError:return None


def rollback(home, receipt):
    home = canonical_path(home);receipt = owned(receipt, home / 'backups')
    record = json.loads(receipt.read_text(encoding='utf-8'))
    if record.get('kind') != 'runtime-upgrade-v1' or record['service'] != str(home):
        raise ValueError('This receipt does not own the selected runtime')
    current = pointer(home)
    if record['state'] == 'restored':
        if current != record['prior_pointer']:raise ValueError('A newer runtime has replaced this restored generation')
        return {'state': 'restored', 'receipt': str(receipt)}
    if current not in (record['prior_pointer'], {'id': record['id'], 'receipt': str(receipt)}):
        raise ValueError('A newer runtime owns the service; stale rollback rejected')
    folder = receipt.parent
    adapters = folder / 'adapters'
    if (adapters / 'restore.json').exists():
        changes = json.loads((adapters / 'restore.json').read_text(encoding='utf-8'))
        for item in changes['files']:
            expected = item.get('installed_text')
            target = Path(item['target'])
            actual = target.read_text(encoding='utf-8') if target.exists() else None
            allowed = [expected]
            if record['state'] == 'restoring':
                allowed.append((adapters / item['backup']).read_text(encoding='utf-8') if item['existed'] else None)
            if expected is not None and actual not in allowed:
                raise ValueError('An SDK/transport file changed after deployment; preserve it for review')
    original = owned(folder / 'previous-app', home)
    # No model, source, queue, admission, budget, or user configuration is restored.
    record['state'] = 'restoring';atomic_json(receipt, record)
    try:
        if original.exists():
            fallback = owned(folder / ('fallback-app' if record.get('fallback_source') else 'previous-app'), home)
            staged = owned(folder / ('restore-' + uuid4().hex), home)
            shutil.copytree(fallback, staged, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
            active = owned(home / 'app', home)
            if active.exists():active.rename(owned(folder / ('retired-' + uuid4().hex), home))
            staged.rename(active)
        if (adapters / 'restore.json').exists():restore(adapters)
        atomic_json(home / 'runtime-deployment.json', record['prior_pointer'])
        record['state'] = 'restored';atomic_json(receipt, record)
    except Exception as exc:
        raise UpgradeFailure('Runtime recovery is incomplete; listener must remain stopped until this receipt is resumed', False) from exc
    return {'state': 'restored', 'receipt': str(receipt)}


class UpgradeFailure(RuntimeError):
    def __init__(self, message, recovered):
        super().__init__(message);self.recovered = recovered


def activate(home, source, *, fallback_source=None, package=None, plugins=(), transport=None):
    home = canonical_path(home);source = canonical_path(source)
    active = owned(home / 'app', home)
    identity = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:8]
    backups = home / 'backups';backups.mkdir(exist_ok=True);owned(backups, home)
    folder = backups / ('runtime-' + identity);folder.mkdir()
    receipt = folder / 'receipt.json'
    record = {'kind': 'runtime-upgrade-v1', 'id': identity, 'service': str(home), 'source': str(source),
              'fallback_source': str(canonical_path(fallback_source)) if fallback_source else None,
              'prior_pointer': pointer(home), 'state': 'preparing'}
    atomic_json(receipt, record)
    try:
        staged = folder / 'candidate-app';copy_app(source, staged)
        if fallback_source:copy_app(fallback_source, folder / 'fallback-app')
        record['state'] = 'prepared';atomic_json(receipt, record)
        active.rename(owned(folder / 'previous-app', home))
        record['state'] = 'previous_retained';atomic_json(receipt, record)
        owned(staged, home).rename(active)
        atomic_json(home / 'runtime-deployment.json', {'id': identity, 'receipt': str(receipt)})
        record['state'] = 'runtime_selected';atomic_json(receipt, record)
        allowed = ([Path(package)] if package else []) + [Path(p) for p in plugins] + ([Path(transport)] if transport else [])
        if allowed:
            backup = AdapterBackup(folder / 'adapters', allowed)
            if package:
                from adapter_reconcile import reconcile
                result = reconcile(home, package=package, plugins=plugins, backup=backup)
                if result['blocked']:raise ValueError('Native adapter contract requires review: ' + json.dumps(result['blocked']))
            if transport:backup.write(Path(transport), (source / 'basic-memory-mcp-bridge.py').read_text(encoding='utf-8'))
        record['state'] = 'activated';atomic_json(receipt, record)
        return {'state': 'activated', 'receipt': str(receipt), 'service': str(home)}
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
            if args.runtime_restore:return rollback(home, args.runtime_restore)
            return activate(home, args.source, fallback_source=args.rollback_source)
    if home != canonical_path(install.SERVICE):
        raise ValueError('Only the existing scheduled listener is managed; custom services must be stopped explicitly')
    # The existing task action and B03 wrapper remain the scheduling authority.
    previous, ownership = install.quiesce();restart = True
    try:
        if args.runtime_restore:return rollback(home, args.runtime_restore)
        user = install.USER
        return activate(home, args.source, fallback_source=args.rollback_source,
            package=install.PYTHON.parent.parent / 'Lib/site-packages/basic_memory',
            plugins=[user / '.codex/plugins/cache/basic-memory', user / '.claude/plugins/cache/basicmachines-co/basic-memory'],
            transport=user / '.codex/bin/basic-memory-mcp-bridge.py')
    except UpgradeFailure as exc:
        restart = exc.recovered;raise
    finally:
        ownership.close()
        if restart and previous != 'Disabled':
            (home / 'stop').unlink(missing_ok=True)
            install.powershell("Enable-ScheduledTask -TaskName 'EngineeringMemoryListener' | Out-Null; Start-ScheduledTask -TaskName 'EngineeringMemoryListener'")
