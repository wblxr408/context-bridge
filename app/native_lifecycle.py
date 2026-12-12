"""Native query semantics stay native; lifecycle filtering precedes client pagination."""
import copy
import json
from memory_integration import mcp_result
from admission import POLICY


def readback(source):
    """A tools/call payload. Check the current scope and review_id before reuse."""
    return {'name':'memory_governance','arguments':{'identifier':source,'refresh':False}}


def value(result):
    data=result.get('structuredContent')
    if data is None:
        data=json.loads(next(c['text'] for c in result.get('content',[]) if c.get('type')=='text'))
    while isinstance(data,dict) and 'result' in data:data=data['result']
    return data


class NativeLifecycle:
    def __init__(self,memory):
        self.memory=memory;self.searches={};self.reads={};self.contexts={}
        from project_identity import main_aliases
        self.main_banks=main_aliases(self.memory.vault)

    def records(self,scope=None,*,history=False):
        records=self.memory.governance(deduplicate=False)['records']
        if scope:
            from memory_runtime import scope_matches
            resolved=self.memory.resolve_scope(scope)
            records=[dict(r,usable_as_current=(r['usable_as_current'] or history) and scope_matches(r.get('scope'),resolved),
                          _query_scope=scope) for r in records]
        return records

    def main_project(self,project):
        return project is None or str(project).casefold().rstrip('/') in self.main_banks

    def validate_source(self,source):
        citations=source.get('evidence_sources') or [source.get('source')]
        if any(not isinstance(c,str) or not c for c in citations):return False
        bindings=self.memory.source_bindings(citations)
        return set(b['source'] for b in bindings)==set(citations) and self.memory.validate_sources(bindings)

    def batch(self, sources, scope):
        """Read the originals once after the last native page arrives."""
        citations = {c for source in sources for c in source['evidence_sources']}
        if not citations:return {}, {}
        with self.memory.lock,self.memory._catalog_read():
            bindings = self.memory.source_bindings(citations)
            if not self.memory.validate_sources(bindings):
                # Synchronizing an unannounced change can invalidate only part
                # of the batch. Preserve independently verified replacements.
                current=self.memory.source_bindings(citations)
                unchanged={(b['source'],b['path'],b['version']) for b in current}
                bindings=[b for b in bindings if (b['source'],b['path'],b['version']) in unchanged]
                if not self.memory.validate_sources(bindings):return {}, {}
            verified = {item['source'] for item in bindings}
            governance = {r['path']:r for r in self.records(scope)
                          if r['usable_as_current'] and set(r['evidence_sources'])<=verified}
            notes = {n['path']:n for n in self.memory.notes() if n['path'] in governance}
        return governance,notes

    def bind(self,row,source,*,batch=None,compact=False,lines=None):
        """The index is a locator, never authority for current content."""
        from memory_runtime import parse_note
        from canonical import canonical_path
        path=self.memory.vault/source['path']
        if not canonical_path(path).is_relative_to(self.memory.vault):return None
        try:
            if batch is None:
                batch=self.batch([source],source.get('_query_scope'))
            current=batch[0].get(source['path'])
            if current is None:return None
            note=parse_note(path,self.memory.vault) if '/observations/' in source['path'] else batch[1].get(source['path'])
            if note is None:return None
        except (OSError,ValueError,StopIteration):return None
        if not current['usable_as_current']:return None
        if source.get('admission',{}).get('review_id')!=current.get('admission',{}).get('review_id'):return None
        if not '/observations/' in source['path'] and current.get('admission',{}).get('review_id')!=note.get('_admission',{}).get('review_id'):return None
        from admission import current_content
        from knowledge_lifecycle import duplicate_identity,trust,governance_summary
        body=current_content(note)
        whole=body==note['content']
        if whole:
            cleaned={k:v for k,v in row.items() if k not in {
                'content','excerpt','matched_chunk','windows','observations','relations','metadata','frontmatter',
                'snippet','text','narrative','summary','answer','quote','value','description','original_readback'}}
        else:
            # Index snippets, edge labels and raw frontmatter can describe a
            # different, unapproved part of the document. Only keep locators.
            cleaned={k:v for k,v in row.items() if k in {
                'type','score','external_id','entity_id','observation_id','relation_id','created_at','updated_at',
                'project','project_id','project_external_id','project_name'}}
        cleaned.update(title=note['title'],permalink=note['permalink'],file_path=note['path'],
            content_length=len(body),content_basis='approved_projection',
            content_complete=not compact,content_truncated=bool(compact),readback=readback(current['source']),
            governance=governance_summary(current),evidence_sources=current['evidence_sources'],
            _dedup=duplicate_identity(note),_trust=trust(note))
        if not compact:
            metadata=note['meta'] if whole else {}
            cleaned.update(content=body,frontmatter={**metadata,**note.get('_effective_meta',{})})
        elif whole:
            proof=current.get('admission',{}).get('evidence')
            if not isinstance(proof,dict) or 'current_spans' not in proof:
                cleaned['original_readback']={'name':'bm_read','arguments':{
                    'project':'main','identifier':current['path'],'output_format':'json'}}
        if lines is not None:
            # Native line windows refer to the raw document. Rebuild them on
            # approved spans so an excluded neighboring line cannot leak in.
            from dataclasses import asdict
            from basic_memory.markdown.line_scanning import scan_lines
            import shlex
            try:words=shlex.split(lines['query'])
            except ValueError:words=lines['query'].split()
            terms=[word.strip('()').lstrip('-') for word in words
                   if word.upper() not in {'AND','OR','NOT'} and not word.startswith('tag:')]
            matches=scan_lines(body,[word for word in terms if word],context_lines=lines.get('lines') or 0,
                               max_matches=lines.get('max_matches') or 10)
            if not matches.match_count:return None
            cleaned.update(asdict(matches),line_basis='approved_projection')
        return cleaned

    @staticmethod
    def lookup(records,row):
        # Exact source identities only. Text containing an old title is not itself obsolete.
        fields=('permalink','file_path','path','entity')
        ids={str(row[k]).removeprefix('memory://').strip('/') for k in fields if isinstance(row.get(k),str)}
        matched=[r for r in records if ids & {r['source'],r['path'],'main/'+r['path']}]
        if not matched and not ids and row.get('title'):
            matched=[r for r in records if r['title']==row['title']]
        return matched[0] if len(matched)==1 else None

    def request(self,message):
        params=message.get('params',{});args=params.get('arguments',{});name=params.get('name')
        if name not in {'bm_search','bm_context','build_context','recent_activity','bm_read'}:return
        from project_identity import main_aliases
        self.main_banks=main_aliases(self.memory.vault)
        project=args.get('project')
        if name in {'bm_search','bm_context','build_context'} and isinstance(project,str) and project.rstrip('/').endswith('/main') and not self.main_project(project) and not args.get('include_history'):
            raise ValueError('Unresolved main bank qualification; select the discovered external project ID or explicitly read history')
        if project=='local/main':args['project']='main'
        scope=args.pop('scope',None) if name in {'bm_search','bm_context','build_context'} else None
        if name=='bm_read' and self.main_project(project):
            self.reads[message['id']]=args.get('identifier','')
        if name in {'bm_context','build_context','recent_activity'} and self.main_project(args.get('project')):
            history=args.pop('include_history',False)
            if type(history) is not bool:raise ValueError('include_history must be boolean')
            if type(args.get('compact',False)) is not bool:raise ValueError('compact must be boolean')
            if not history or scope:
                self.contexts[message['id']]=(self.records(scope,history=history),history,args.get('compact',False))
                args['output_format']='json'
        if name!='bm_search':return
        history=args.pop('include_history',False)
        if type(history) is not bool:raise ValueError('include_history must be boolean')
        if history and not scope:return
        page=args.get('page',1);size=args.get('page_size',10)
        if type(page) is not int or page<1 or type(size) is not int or not 1<=size<=100:
            raise ValueError('Search page must be positive and page_size must be 1..100')
        # Other banks keep their native contract. Mixed-bank results are filtered only for main identities.
        all_projects=args.get('all_projects',args.get('search_all_projects',False))
        direct=self.main_project(args.get('project')) and not args.get('projects') and not all_projects
        if not direct and not all_projects and not any(self.main_project(p) for p in (args.get('projects') or [])):return
        if type(args.get('compact',False)) is not bool:raise ValueError('compact must be boolean')
        original=copy.deepcopy(message)
        records=self.records(scope,history=history)
        single=bool(args.get('identifier') or args.get('file_path'))
        self.searches[message['id']]={'original':original,'records':records,'rows':[],
            'scope':scope,'history':history,'single':single,
            'seen':set(),'page':1,'scanned':0,'direct':direct,'filtered':0}
        args['output_format']='json'
        if not single:args.update(page=1,page_size=100)

    def response(self,message,send):
        identity=message.get('id');state=self.searches.get(identity)
        context=self.contexts.pop(identity,None)
        if context is not None and 'result' in message and not message['result'].get('isError'):
            records,history,compact=context
            def filtered(item):
                if isinstance(item,list):
                    from knowledge_lifecycle import consolidate_rows
                    return consolidate_rows([clean for row in item if (clean:=filtered(row)) is not None])
                if not isinstance(item,dict):return None if isinstance(item,str) else item
                source=self.lookup(records,item)
                if source and not source['usable_as_current']:return None
                if source:
                    if history:return item
                    return self.bind(item,source,compact=compact)
                # Unknown source-bearing rows cannot acquire authority through a graph edge.
                if any(k in item for k in ('permalink','file_path','path','entity','content','excerpt','matched_chunk','text','narrative','summary','answer','quote','value','title')) and not isinstance(item.get('entity'),dict):return None
                clean={k:filtered(v) for k,v in item.items()}
                if ('primary_result' in item and clean['primary_result'] is None) or ('entity' in item and isinstance(item['entity'],dict) and clean['entity'] is None):return None
                if source:clean['governance']=source
                return clean
            try:
                data=filtered(value(message['result'])) or {'results':[]}
                def clean_private(item):
                    if isinstance(item,list):return [clean_private(x) for x in item]
                    if isinstance(item,dict):return {k:clean_private(v) for k,v in item.items() if k not in {'_dedup','_trust'}}
                    return item
                data=clean_private(data)
                if isinstance(data.get('metadata'),dict):
                    data['metadata']['counts_are_unfiltered']=True
                    data['metadata']['returned_primary_results']=len(data.get('results',[]))
                data.update(governance_policy=POLICY,total_is_exact=False,lifecycle_filtered=True)
                message['result']=mcp_result(data)
            except (TypeError,ValueError,StopIteration):
                message['result']={'isError':True,'content':[{'type':'text','text':'Unstructured current context withheld; use exact bm_read.'}]}
        if state:
            result=message.get('result',{})
            if 'error' in message or result.get('isError'):
                self.searches.pop(identity,None);return message
            try:data=value(result)
            except (ValueError,StopIteration,TypeError):
                self.searches.pop(identity,None)
                message['result']={'isError':True,'content':[{'type':'text','text':'Cannot apply lifecycle policy to unstructured native search response.'}]}
                return message
            rows=data.get('results',[])
            for row in rows:
                project=row.get('project_name') or row.get('project')
                bank=row.get('project_external_id') or project
                row_identity=str(row.get('permalink') or row.get('entity','')).removeprefix('memory://')
                # A newly allocated registry ID may not yet be in our alias
                # snapshot. Honor the selected main bank and explicit name.
                # Foreign banks in a mixed result may use the same permalink.
                if state['direct']:
                    is_main=True
                elif bank is not None:
                    is_main=self.main_project(bank) or (project is not None and self.main_project(project))
                else:
                    is_main=row_identity.casefold().startswith(tuple(alias+'/' for alias in self.main_banks))
                source=self.lookup(state['records'],row) if is_main else None
                if is_main and (source is None or not source['usable_as_current']):
                    state['filtered']+=1;continue
                unique=(bank,row.get('external_id') or row.get('permalink') or row.get('file_path') or json.dumps(row,sort_keys=True,default=str),row.get('type'))
                if unique in state['seen']:continue
                state['seen'].add(unique)
                state['rows'].append((row,source))
            state['scanned']+=len(rows)
            has_more=data.get('has_more')
            if has_more is None:has_more=state['page']*100<data.get('total',0)
            if not state['single'] and has_more and rows and state['scanned']<1000 and state['page']<10:
                followup=copy.deepcopy(state['original']);state['page']+=1
                followup['params']['arguments'].update(page=state['page'],page_size=100,output_format='json')
                send(followup);return None
            original=state['original']['params']['arguments'];page=original.get('page',1);size=original.get('page_size',10)
            from knowledge_lifecycle import consolidate_rows
            sources=[source for _,source in state['rows'] if source]
            batch=None if state['history'] else self.batch(sources,state['scope'])
            lines=original if state['single'] or original.get('lines') is not None else None
            accepted=[]
            for row,source in state['rows']:
                if source and not state['history']:
                    row=self.bind(row,source,batch=batch,compact=original.get('compact'),lines=lines)
                if row is None:state['filtered']+=1
                else:accepted.append(row)
            rows=consolidate_rows(accepted);partial=bool(has_more)
            if original.get('compact'):
                rows=[{k:v for k,v in row.items() if k!='content'} for row in rows]
            message['result']=mcp_result({**data,'results':rows[(page-1)*size:page*size],
                'current_page':page,'page_size':size,'total':len(rows),'total_is_exact':not partial,
                'has_more':len(rows)>page*size,'partial':partial,'scanned':state['scanned'],
                **({'next_action':'narrow_query'} if partial and len(rows)<=page*size else {}),
                'lifecycle_filtered':state['filtered'],'governance_policy':POLICY,
                'history_hint':'Use include_history=true to search historical source records.'})
            self.searches.pop(identity,None)
        read=self.reads.pop(identity,None)
        if read is not None and 'result' in message and not message['result'].get('isError'):
            try:
                data=value(message['result'])
                if isinstance(data,dict):
                    identifier=data.get('file_path') or data.get('permalink') or read
                    source=self.memory.governance(identifier=identifier)
                    if source.get('source'):
                        self.validate_source(source)
                        source=self.memory.governance(identifier=identifier)
                    if source.get('usable_as_current'):
                        from memory_runtime import parse_note
                        path=self.memory.vault/source['path']
                        try:
                            note=parse_note(path,self.memory.vault)
                            from admission import current_content
                            reviewed=current_content(dict(note,_admission=source.get('admission',{})))
                            body=data.get('content')
                            full_read=not any(k in data for k in ('start_line','end_line','continue_line')) and not data.get('truncated')
                            normalize=lambda value:json.loads(json.dumps(value,default=str))
                            metadata_matches='frontmatter' not in data or normalize(data['frontmatter'])==normalize(note['meta'])
                            body_matches=isinstance(body,str) and body.lstrip('\r\n') in (note['content'].lstrip('\r\n'),path.read_text(encoding='utf-8-sig').lstrip('\r\n'))
                            full_review=reviewed.strip()==note['content'].strip()
                            bound=full_read and full_review and metadata_matches and body_matches and self.validate_source(source)
                        except (OSError,ValueError):bound=False
                        if not bound:
                            source=dict(source,state='native_revision_unbound',usable_as_current=False,
                                        reason='Exact native response is preserved; a different version, slice or partially reviewed raw source is not wholly current knowledge. Use governed search for reviewed spans.')
                    message['result']=mcp_result({**data,'governance':source})
            except (ValueError,StopIteration,TypeError):pass  # Preserve native media responses.
        return message
