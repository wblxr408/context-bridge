"""Strict path resolution via lstat/readlink, including Windows junctions.

The managed Windows sandbox can deny GetFinalPathName directory handles while
allowing the actual files. Never replace strict containment with lexical abspath.
"""
import os
from pathlib import Path
import stat


def canonical_path(path, *, verified_dirs=None):
    """Reuse only ordinary directory prefixes verified during this scan."""
    absolute = Path(path).absolute()
    # Path already normalizes separators and dots. Never collapse '..' before
    # inspecting its predecessor, or fold names in case-sensitive directories.
    parent = os.path.dirname(str(absolute)) if verified_dirs is not None else None
    cached = verified_dirs.get(parent) if verified_dirs is not None else None
    if cached is not None:
        resolved = str(cached)
        pending = [absolute.name]
    else:
        pending = list(absolute.parts)
        resolved = pending.pop(0)
    links = 0
    while pending:
        part = pending.pop(0)
        if part in ('', '.'):
            continue
        if part == '..':
            resolved = os.path.dirname(resolved)
            continue
        current = os.path.join(resolved, part)
        info = os.lstat(current)  # Missing/inaccessible components fail closed.
        reparse = bool(getattr(info, 'st_file_attributes', 0) & 0x400)
        if stat.S_ISLNK(info.st_mode) or reparse:
            links += 1
            if links > 40:
                raise ValueError('Symlink/junction cycle or excessive indirection')
            target = os.readlink(current)  # Unknown reparse tags are rejected by the OS.
            if target.startswith('\\\\?\\'):
                target = target[4:]
            elif target.startswith('\\??\\'):
                target = target[4:]
            expanded = Path(target)
            if expanded.is_absolute():
                parts = list(expanded.parts)
                resolved = parts.pop(0)
                pending = parts + pending
            else:
                pending = list(expanded.parts) + pending
        else:
            resolved = current
            # Do not cache a redirect or bypass the indirection limit.
            if not links and current == parent and stat.S_ISDIR(info.st_mode):
                verified_dirs[parent] = Path(current)
    return Path(resolved)
