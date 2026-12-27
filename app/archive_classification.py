"""Derived archive cards. Presentation cannot authorize recall or delete a source."""
from collections import defaultdict
import json
import os
from pathlib import Path, PurePosixPath
import re
from uuid import uuid4

from admission import attach, canonical_scope, current_content
from conclusions import has_revision_narrative

_LIMIT = 16 * 1024 * 1024
_HISTORY = {'codex_session', 'coding_session', 'checkpoint', 'session_checkpoint', 'checkpoint_history'}
_GENERIC = {'unknown','none','unspecified','global','main','user','users','common','desktop','documents',
            'home','src','repo','repos','root','work','workspace','workspaces','default','project','projects',
            'test','tests','test_fixture','decisions','sessions','checkpoints','history','downloads','data'}


def _identity(value):
    if not isinstance(value, str):
        return None
    raw = value.strip().replace('\\','/').rstrip('/')
    if raw.casefold() in {'global', 'cross-project', 'cross_project'}:
        return ('global', '', '')
    if not re.match(r'(?i)^(?:[a-z]:/|/|project:)', raw) or '..' in raw.split('/'):
        return None
    key = canonical_scope(raw)
    label = raw.split(':',1)[-1].split('/')[-1].strip()
    if (key in ('unknown','global') or not label or label.casefold() in _GENERIC or
            label.startswith('.') or len(label) > 96 or not re.fullmatch(r'[\w. +()（）-]+', label)):
        return None
    return ('project', key, label)


def _folder(path):
    parts = PurePosixPath(path).parts
    if len(parts) >= 3 and parts[0].lower() in {'projects','codex','decisions','engineering','research'}:
        return parts[:2]


def _captured(memory, n):
    meta = n['meta']
    event = meta.get('source_event')
    if not (meta.get('automatic_capture') is True and isinstance(event,str) and event):
        return None
    row = memory.db.execute('SELECT files,payload FROM jobs WHERE id=?', (event,)).fetchone()
    if not row:
        return None
    try:
        files, payload = json.loads(row[0]), json.loads(row[1])
        # A copied source_event is not enough to establish the workspace.
        target = memory.vault / n['path']
        if isinstance(files,list) and any(isinstance(f,dict) and isinstance(f.get('path'),str)
                                           and Path(f['path']) == target for f in files):
            hint = _identity(payload.get('cwd')) if isinstance(payload,dict) else None
            if hint and hint[0] == 'project':
                return hint
    except (ValueError,TypeError):
        pass


def _infer(memory, n, folder_hints, roots):
    meta, admission = n['meta'], n['_admission']
    explicit = _identity(n['scope'])
    if admission['decision'] == 'accepted':
        return explicit
    hints = [_identity(meta.get(k)) for k in ('scope','project_scope','cwd','repository')]
    hints.append(_captured(memory,n))
    def canonical(item):
        if item and item[0]=='project':
            key = item[1]
            while key:
                if key in roots:
                    return roots[key]
                key = key.rpartition('/')[0]
        return item
    hints = {v[:2]:v for v in map(canonical,hints) if v}
    if len(hints) > 1:
        return None
    path = n['path']
    folder = _folder(path)
    hint = next(iter(hints.values()), None)
    if folder:
        bound = folder_hints.get(folder,{})
        if len(bound)==1:
            group = next(iter(bound.values()))
            if not hint or hint[1] == group[1] or (hint[0] == 'project' and group[1].startswith(hint[1]+'/')):
                return group
        if not hint and not bound and folder[0].lower() in ('projects','codex','decisions'):
            return _identity('project:'+folder[1])
    return hint


def _body(note):
    meta = note['meta']
    if note['_admission']['decision'] == 'accepted':
        text = current_content(note)
    else:
        text = note['content']
        if meta.get('automatic_capture') is True or meta.get('type') in _HISTORY:
            headings = 'Lesson|Limits|Applies when' if meta.get('automatic_capture') else 'Summary|摘要|目标与阶段结果'
            sections = re.findall(r'(?ims)^##[ \t]+(?:'+headings+r')[ \t]*\r?\n(.*?)(?=^##[ \t]|\Z)',text)
            value=meta.get('value')
            text = value if (meta.get('automatic_capture') and isinstance(value,str)
                             and value and value==text.strip()) else '\n\n'.join(sections)
        text = re.split(r'(?im)^##[ \t]+(?:evidence|relations|来源信息|来源案例|更正记录|原始对话)\s*$',text)[0]
        if has_revision_narrative(text):
            return '正文待核对，可打开原文查看。'
    lines = []
    for line in text.strip().splitlines():
        s=line.strip()
        if not s or s in ('# '+note['title'],'## Observations') or re.match(
                r'(?i)^(?:[-*]\s*)?\[(?:source|provenance|来源|出处)\]\s|^(?:Source|Evidence):',s):
            continue
        if s not in lines:
            lines.append(s)
    return '\n\n'.join(lines)[:6144] or '可打开原文核对历史资料。'


def _stamp(path):
    try:
        s=path.stat()
        return s.st_ino, s.st_mtime_ns, s.st_size
    except FileNotFoundError:
        return None


class ArchiveIndex:
    """Use the listener's catalog delta, never scan workspaces or reinterpret Markdown as authority."""
    def __init__(self, home):
        self.path=home/'archive-classification.json'
        self.seen=None
        self.records={}

    def refresh(self, memory, *, reconcile=False):
        path=self.path
        stamp=_stamp(path)
        with memory.lock:
            revision=memory.db.execute('SELECT revision FROM memory_catalog_state WHERE singleton=1').fetchone()[0]
            if not reconcile and self.seen==(revision,stamp):
                return
            if stamp and (stamp[2]>_LIMIT or path.resolve().parent!=path.parent.resolve()):
                raise ValueError('Unsafe archive index')
            data=json.loads(path.read_text(encoding='utf-8-sig')) if stamp else {
                'version':1,'vault':str(memory.vault),'entries':{}}
            if (not isinstance(data,dict) or data.get('version')!=1
                    or not isinstance(data.get('vault'),str) or Path(data['vault'])!=memory.vault
                    or not isinstance(data.get('entries'),dict)):
                raise ValueError('Archive manifest does not match the catalog')
            with memory.catalog.transaction(deferred=True):
                records=self._records(memory)
                roots={canonical_scope(k):_identity(v) for k,v in
                       memory.db.execute('SELECT alias,identity FROM admission_scope_aliases') if _identity(v)}
                rows=self._render(memory, data['entries'], records, roots)
        if rows!=data['entries']:
            raw=json.dumps(dict(data,entries=rows),ensure_ascii=False,separators=(',',':')).encode('utf8')
            if len(raw)>_LIMIT:
                raise ValueError('Archive manifest exceeds viewer budget')
            temporary=path.with_name('.archive-'+uuid4().hex+'.tmp')
            try:
                temporary.write_bytes(raw)
                if _stamp(path)!=stamp:
                    return
                os.replace(temporary,path)
                stamp=_stamp(path)
            finally:
                temporary.unlink(missing_ok=True)
        self.records=records
        self.seen=(revision,stamp)

    def _records(self,memory):
        previous=self.records
        records={}
        changed={}
        for path,version,stamp,review in memory.db.execute(
                'SELECT path,version,stamp,(SELECT max(id) FROM admission_reviews r WHERE r.path=c.path) '
                'FROM memory_catalog_notes c'):
            key=(version,stamp,review)
            if path in previous and previous[path][0]==key:
                records[path]=previous[path]
            else:
                changed[path]=key
        paths=list(changed)
        for i in range(0,len(paths),100):
            batch=paths[i:i+100]
            sql='SELECT note FROM memory_catalog_notes WHERE path IN ('+','.join('?'*len(batch))+')'
            notes=[json.loads(r[0]) for r in memory.db.execute(sql,batch)]
            for n in attach(memory.db,notes):
                path=n['path']
                records[path]=changed[path],n
        return records

    def _render(self,memory,prior,records,roots):
        # Generated pages deliberately do not enter the recall catalog. They
        # have a separate owner and must keep their reviewed preview/binding.
        result={k:v for k,v in prior.items() if isinstance(v,dict) and
                {'knowledge-pages','observations'}.intersection(PurePosixPath(k).parts)}
        folders=defaultdict(dict)
        sessions=defaultdict(list)
        labels=defaultdict(set)
        manual_labels={}
        for path,((version,stamp,review),n) in records.items():
            old=prior.get(path)
            mtime,size=json.loads(stamp)[:2]
            if not isinstance(old,dict) or old.get('size')!=size or old.get('mtime_ns')!=mtime:
                continue
            if old.get('catalog_version',version)!=version or old.get('review',review)!=review:
                continue
            if old.get('automatic_group') or old.get('memory_scope')=='unknown':
                continue
            result[path]=dict(old,catalog_version=version,review=review)
            if old.get('memory_scope')=='project' and _identity(old.get('project_key')):
                group=('project',old['project_key'],old['scope_label'])
                manual_labels[group[1]]=group[2]
                if _folder(path):
                    folders[_folder(path)][group[1]]=group
        for path,((version,stamp,review),n) in records.items():
            meta=n['meta']
            if path not in result:
                mtime,size=json.loads(stamp)[:2]
                scope,key,label=_infer(memory,n,folders,roots) or ('unknown','','')
                result[path]=dict(memory_scope=scope,project_key=key,scope_label=label,
                                  mtime_ns=mtime,size=size,display_content=_body(n),
                                  automatic_group=True,catalog_version=version,review=review)
            item=result[path]
            if item.pop('superseded_snapshot',False):
                item.pop('archived',None)
                item.pop('archive_kind',None)
            if item['memory_scope']!='project':
                continue
            project=item['project_key']
            if project in manual_labels:
                item['scope_label']=manual_labels[project]
            labels[item['scope_label'].casefold()].add(project)
            if meta.get('automatic_capture') is True and meta.get('value')==n['content'].strip() and n['date']:
                # Identical publications can share a card, never evidence or permissions.
                # Preserve distinct limits, overrides, decisions and unpublished claims.
                fields={k:v for k,v in meta.items() if k not in
                        ('permalink','source_event','date','title','source_client','cwd')}
                evidence=n['_admission']
                identity=json.dumps([fields,evidence['decision'],item['display_content']],sort_keys=True,default=str)
                sessions['capture',project,identity].append((str(n['date']),item))
            if meta.get('type') not in _HISTORY:
                continue
            session=meta.get('session_id')
            at=n.get('time_provenance',{}).get('occurred_at')
            if meta.get('status') in ('obsolete','superseded','complete','completed'):
                item.update(archived=True,archive_kind='stage' if meta['status'] in ('complete','completed') else 'snapshot')
            if isinstance(session,str) and session and at:
                sessions[item['project_key'],session].append((at,item))
        for item in result.values():
            if (item.get('automatic_group') and item.get('memory_scope')=='project'
                    and len(labels[item['scope_label'].casefold()])>1):
                item['scope_label']+=' · '+(item['project_key'].rpartition('/')[0] or '项目')
        for group in sessions.values():
            last=max(at for at,_ in group)
            for at,item in group:
                if at<last and not item.get('archived'):
                    item.update(archived=True,archive_kind='snapshot',superseded_snapshot=True)
        return result
