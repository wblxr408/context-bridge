"""Resolve the governed vault against the native project registry, without fixed UUIDs."""
from pathlib import Path
import sqlite3
import re
import os
from canonical import canonical_path

def default_database():
    # Match the native config directory without loading its settings (which can
    # create state). Each isolated environment must resolve its own registry.
    configured=os.environ.get('BASIC_MEMORY_CONFIG_DIR')
    if configured:return Path(configured)/'memory.db'
    xdg=os.environ.get('XDG_CONFIG_HOME')
    return (Path(xdg)/'basic-memory' if xdg else Path.home()/'.basic-memory')/'memory.db'

def main_aliases(vault,database=None):
    aliases={'main','local/main'}
    try:
        db=sqlite3.connect(Path(database or default_database()).resolve().as_uri()+'?mode=ro',uri=True,timeout=2)
        try:
            rows=db.execute('SELECT name,path,external_id FROM project WHERE is_active=1').fetchall()
            for name,path,external in rows:
                if canonical_path(path)==canonical_path(vault):
                    aliases.update({str(name).casefold(),'local/'+str(name).casefold(),str(external).casefold()})
        finally:db.close()
    except (OSError,sqlite3.Error):pass
    return aliases

def target_identity(value):
    return str(value).replace('\\','/').removeprefix('memory://').removeprefix('local/').removeprefix('main/').strip('/').removesuffix('.md').casefold()

def target_aliases(vault):
    aliases={}
    try:
        db=sqlite3.connect(default_database().resolve().as_uri()+'?mode=ro',uri=True,timeout=2)
        try:
            for path,title,file,permalink,external in db.execute('SELECT p.path,e.title,e.file_path,e.permalink,e.external_id FROM entity e JOIN project p ON p.id=e.project_id WHERE p.is_active=1'):
                if canonical_path(path)!=canonical_path(vault):continue
                canonical=target_identity(file)
                for value in (title,file,permalink,external):
                    if value:aliases.setdefault(target_identity(value),set()).add(canonical)
        finally:db.close()
    except (OSError,sqlite3.Error):pass
    return aliases

def resolve_target(value,aliases):
    value=target_identity(value);paths=aliases.get(value)
    if paths:return next(iter(paths)) if len(paths)==1 else None
    if re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',value):return None
    return value
