"""Derived archive cards. Presentation cannot authorize recall or delete a source."""
from collections import defaultdict
import json
import os
from pathlib import Path, PurePosixPath
import re
from uuid import NAMESPACE_URL, uuid4, uuid5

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
    meta = n['meta']
    explicit = _identity(n['scope'])
    if n['decision'] == 'accepted':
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


def _card_record(note):
    """Retain display inputs without a second copy of the catalog and its proofs."""
    from knowledge_lifecycle import METHOD_TYPES,trust
    from method_equivalence import conclusion_key
    decision=note['_admission']['decision']
    meta=note['meta']
    card=dict(path=note['path'], scope=note['scope'], meta=meta, date=note.get('date'),
              occurred_at=note.get('time_provenance',{}).get('occurred_at'),
              decision=decision, preview=_body(note))
    if meta.get('automatic_capture') is True:
        # The legacy limitation and duplicate checks need the original text.
        card['content']=note['content']
    if decision in ('reference','accepted') and canonical_scope(note['scope'])=='global':
        effective={**meta,**note.get('_effective_meta',{})}
        if effective.get('type') in METHOD_TYPES:
            body=current_content(note).strip()
            if body and len(body)<=6144 and not has_revision_narrative(body):
                # Use the full reviewed note, including every qualifier.
                card['method']=(body,conclusion_key(note,body),trust(note))
    return card


def _combine(rows, records, reviewed):
    """Rebuild the reversible display groups. Never trust a note's own merge claims."""
    eligible=set()
    for path,(_,note) in records.items():
        row=rows[path]
        for field in ('merged_into','merged_display','merge_sources'):
            row.pop(field,None)
        if (row.get('memory_scope')=='global' and not row.get('archived')
                and note['decision'] in ('reference','accepted')):
            eligible.add(path)

    def join(primary, members, summary):
        rows[primary].update(merged_display=summary,merge_sources=sorted(members-{primary}))
        for path in members-{primary}:
            rows[path]['merged_into']=primary
        eligible.difference_update(members)

    # Complementary conclusions require a local review of the entire group.
    # An edit or revocation of any member invalidates the synthesis as a unit.
    for primary,plan in (reviewed.items() if isinstance(reviewed,dict) else ()):
        if not isinstance(plan,dict):
            continue
        versions,summary=plan.get('versions'),plan.get('summary')
        if (not isinstance(versions,dict) or primary not in versions or len(versions)<2
                or not set(versions)<=eligible or not isinstance(summary,str)
                or not summary.strip() or len(summary)>6144 or has_revision_narrative(summary)):
            continue
        if all(records[path][1]['decision']=='reference' and
               [rows[path]['catalog_version'],rows[path]['review']]==version
               for path,version in versions.items()):
            join(primary,set(versions),summary)

    groups=defaultdict(set)
    for path in sorted(eligible):
        note=records[path][1]
        method=note.get('method')
        if not method or method[0]!=rows[path]['display_content'].strip():
            continue
        # No matching by title, truncated previews or similar scores. Keep structured
        # fields, targets, order and even unrecognized qualifiers distinct.
        key=(note['decision'],method[1])
        groups[key].add(path)
    for members in groups.values():
        if len(members)>1:
            primary=min(members)
            if records[primary][1]['decision']=='accepted':
                primary=max(members,key=lambda path:records[path][1]['method'][2])
            join(primary,members,rows[primary]['display_content'])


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
            folder=memory.vault/'engineering'/'observations'
            pages=memory.vault/'engineering'/'knowledge-pages'
            directory_stamp=(_stamp(folder),_stamp(pages))
            revision=memory.db.execute('SELECT revision FROM memory_catalog_state WHERE singleton=1').fetchone()[0]
            if not reconcile and self.seen==(revision,stamp,directory_stamp):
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
                _combine(rows,records,data.get('reviewed_merges'))
                if directory_stamp[0] is not None and folder.resolve()==folder:
                    self._observations(memory,folder,rows)
                if directory_stamp[1] is not None and pages.resolve()==pages:
                    self._pages(memory,pages,rows,roots)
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
        self.seen=(revision,stamp,directory_stamp)

    def _pages(self,memory,folder,rows,roots):
        # A cached search result can contain relevant and unrelated citations.
        # Use the existing publication ledger, never re-emit its body as a lesson.
        from memory_runtime import parse_note
        db=memory.db
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='memory_page_versions'").fetchone():
            return
        found=set()
        for name,rev,current in db.execute('SELECT v.name,v.id,c.version FROM memory_page_versions v '
                                           'LEFT JOIN memory_page_current c ON v.name=c.name'):
            if not isinstance(rev,str) or not re.fullmatch('[0-9a-f]{32}',rev):
                continue
            stable=uuid5(NAMESPACE_URL,name).hex
            files=[folder/stable/'versions'/(rev+'.md')]
            if rev==current:
                files.append(folder/(stable+'.md'))
            for file in files:
                key=file.relative_to(memory.vault).as_posix()
                stamp=_stamp(file)
                if not stamp:
                    continue
                found.add(key)
                old=rows.get(key,{})
                same=stamp[1:]==(old.get('mtime_ns'),old.get('size'))
                if same and old.get('managed_page'):
                    continue
                if not same:
                    rows[key]=dict(memory_scope='unknown',project_key='',scope_label='',
                                   display_content='正文待核对，可打开原文查看。',mtime_ns=stamp[1],size=stamp[2])
                if file.resolve()!=file or stamp[2]>_LIMIT:
                    continue
                note=parse_note(file,memory.vault)
                meta=note['meta']
                if (meta.get('type')!='knowledge_page' or meta.get('managed_by')!='engineering-memory'
                        or meta.get('source_event')!='knowledge-page:'+stable or meta.get('version')!=rev):
                    continue
                value=json.loads(db.execute('SELECT payload FROM memory_page_versions WHERE name=? AND id=?',
                                            (name,rev)).fetchone()[0])
                expected=('# '+json.loads(name)[0]+'\n\n'+value['content']+'\n\n## 来源\n\n'
                          +'\n'.join('- '+c for c in value['citations']))
                if (value['citations']!=meta.get('citations') or expected.strip()!=note['content'].strip()
                        or _stamp(file)!=stamp):
                    continue
                group=_identity(meta.get('scope'))
                if same and old.get('memory_scope')=='project' and _identity(old.get('project_key')):
                    project,label=old['project_key'],old['scope_label']
                elif group and group[0]=='project':
                    _,project,label=roots.get(group[1],group)
                else:
                    project,label='project:search-history','跨项目 · 检索历史'
                kind='检索缓存' if file.parent==folder else '检索结果的历史版本'
                text=f"{kind}，引用 {len(value['citations'])} 份资料。打开原文可追溯当时的检索结果。"
                rows[key]=dict(memory_scope='project',project_key=project,scope_label=label,display_content=text,
                               archived=True,archive_kind='snapshot',managed_page=True,mtime_ns=stamp[1],size=stamp[2])
        for key in list(rows):
            if rows[key].get('managed_page') and key not in found:
                del rows[key]

    def _observations(self,memory,folder,rows):
        # These derived notes are intentionally outside recall's source
        # catalog. Reuse the publisher's exact projection for changed cards.
        from observation_projection import document
        from memory_runtime import parse_note
        expected=None
        found=set()
        for file in folder.glob('*.md'):
            if not re.fullmatch('[0-9a-f]{32}[.]md',file.name) or file.resolve()!=file:
                continue
            key=file.relative_to(memory.vault).as_posix()
            found.add(key)
            stamp=_stamp(file)
            old=rows.get(key,{})
            if not stamp or stamp[1:]==(old.get('mtime_ns'),old.get('size')):
                continue
            if expected is None:
                expected={name:(meta,body) for name,meta,body in map(document,memory.observations())}
            if file.stem not in expected:
                continue
            meta,body=expected[file.stem]
            note=parse_note(file,memory.vault)
            if note['meta']!=meta or note['content']!=body or _stamp(file)!=stamp:
                continue
            scope,project,label=_identity(meta['scope']) or ('unknown','','')
            if project and canonical_scope(old.get('project_key'))==project:
                label=old.get('scope_label') or label
            value=meta['value']
            if not value or has_revision_narrative(value):
                value='正文待核对，可打开原文查看。'
            rows[key]=dict(memory_scope=scope,project_key=project,scope_label=label,display_content=value[:6144],
                           mtime_ns=stamp[1],size=stamp[2],managed_observation=True)
        for key in list(rows):
            if (key.startswith('engineering/observations/') and
                    rows[key].get('managed_observation') and key not in found):
                del rows[key]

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
                records[path]=changed[path],_card_record(n)
        return records

    def _render(self,memory,prior,records,roots):
        # Generated pages deliberately do not enter the recall catalog. They
        # have a separate owner and must keep their reviewed preview/binding.
        result={k:v for k,v in prior.items() if isinstance(v,dict) and
                {'knowledge-pages','observations'}.intersection(PurePosixPath(k).parts)}
        folders=defaultdict(dict)
        sessions=defaultdict(list)
        captures=defaultdict(list)
        facts=[]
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
                                  mtime_ns=mtime,size=size,display_content=n['preview'],
                                  automatic_group=True,catalog_version=version,review=review)
            item=result[path]
            if (meta.get("type")=="checkpoint_history" and meta.get("historical") is True
                    and meta.get("auto_inject") is False and meta.get("checkpoint_group")
                    and path.startswith("engineering/checkpoint-history/")):
                # Display assignment only. The scope/ACL remains the original working directory.
                group=_identity(meta.get("archive_project_key"))
                if group and group[0]=="project" and item.get("automatic_group"):
                    label=meta.get("archive_project_label") or group[2]
                    item.update(memory_scope="project", project_key=group[1],
                                scope_label=label if isinstance(label,str) else group[2])
                if item["memory_scope"]=="project":
                    item.update(archived=True,archive_kind="snapshot")
            if item.pop('superseded_snapshot',False):
                item.pop('archived',None)
                item.pop('archive_kind',None)
            if item['memory_scope']!='project':
                continue
            project=item['project_key']
            if project in manual_labels:
                item['scope_label']=manual_labels[project]
            labels[item['scope_label'].casefold()].add(project)
            if (meta.get('automatic_capture') is True and isinstance(meta.get('source_event'),str)
                    and meta['source_event'] and n['decision']=='accepted'):
                captures[project,meta['source_event']].append((meta,n['content'],item))
            elif meta.get('type')=='memory_fact' and isinstance(meta.get('memory_event'),str):
                data=meta.get('memory_payload')
                claims=data.get('claims') if isinstance(data,dict) else None
                if isinstance(claims,list) and len(claims)==1 and isinstance(claims[0],dict):
                    facts.append(((project,meta['memory_event']),claims[0],item))
            if meta.get('automatic_capture') is True and meta.get('value')==n['content'].strip() and n['date']:
                # Identical publications can share a card, never evidence or permissions.
                # Preserve distinct limits, overrides, decisions and unpublished claims.
                fields={k:v for k,v in meta.items() if k not in
                        ('permalink','source_event','date','title','source_client','cwd')}
                identity=json.dumps([fields,n['decision'],item['display_content']],sort_keys=True,default=str)
                sessions['capture',project,identity].append((str(n['date']),item))
            if meta.get('type') not in _HISTORY:
                continue
            session=meta.get('session_id')
            at=n['occurred_at']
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
        for event,claim,item in facts:
            for meta,content,card in captures.get(event,()):
                # Two storage representations of one event, not independent evidence.
                # Legacy capture files keep limitations in a Markdown section.
                limit=claim.get('limitations')
                if (not item.get('archived') and not card.get('archived')
                        and meta.get('type')==claim.get('kind')
                        and all(claim.get(k) and claim[k]==meta.get(k) for k in ('subject','predicate','value'))
                        and (meta.get('limitations')==limit or ('limitations' not in meta
                             and isinstance(limit,str) and limit in content))):
                    item.update(archived=True,archive_kind='snapshot',superseded_snapshot=True)
                    break
        return result
