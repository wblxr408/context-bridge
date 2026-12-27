"""Incremental source-bound review in the existing reconciliation owner; no truth by timestamp."""
import json,time
from admission import POLICY,document,review

def reconcile(memory,limit=32):
    db=memory.db
    db.execute('CREATE TABLE IF NOT EXISTS memory_candidate_triage(path TEXT PRIMARY KEY,document TEXT,policy TEXT,outcome TEXT,reason TEXT,at REAL)');db.commit()
    examined=0;outcomes={}
    for n in memory.notes():
        decision=n.get('_admission',{}).get('decision','candidate')
        if decision not in {'candidate','accepted'}:continue
        prior=db.execute('SELECT document,policy FROM memory_candidate_triage WHERE path=?',(n['path'],)).fetchone()
        raw=document(n)
        if prior and tuple(prior)==(raw,POLICY):continue
        if examined>=limit:break
        examined+=1;meta=n['meta'];outcome=decision;reason='Existing deliberate review retained; no broader inference'
        evidence={'policy':POLICY,'source_path':n['path'],'prior_review':n.get('_admission',{}).get('review_id')}
        # Review existing automatic captures against the retained original job,
        # never against a self-reported frontmatter authority alone.
        if decision=='candidate':
            outcome='needs_review';reason='Original authority, full evidence and applicability require review; not auto-promoted'
            if meta.get('type') in {'codex_session','coding_session'}:outcome='history';reason='Deliberate session snapshot, not current policy'
            elif meta.get('is_example') is True:outcome='example';reason='Explicit example veto'
            elif meta.get('memory_event') or meta.get('automatic_capture'):
                event=meta.get('memory_event') or meta.get('source_event')
                try:row=db.execute('SELECT payload,result,files FROM jobs WHERE id=?',(event,)).fetchone()
                except Exception:row=None
                if row and row['result']:
                    try:
                        from listener import validate_notes
                        from learning_origin import project_candidate
                        from admission import finalize_capture
                        from pathlib import Path
                        envelope=json.loads(row['result']);p=project_candidate(json.loads(row['payload']),event)
                        notes=validate_notes(envelope['judgment'],p,envelope.get('existing',[]))
                        # Existing source body must be a canonical capture before re-review.
                        # Unknown or changed manual content never inherits a job's authority.
                        if meta.get('memory_event'):
                            stored=meta.get('memory_payload',{})
                            from memory_integration import cited_sources
                            if stored.get('sources') not in ({'user':p['user'],'final':p['final']}, cited_sources(p, notes)):
                                raise ValueError('Retained sources differ')
                            from memory_runtime import markdown
                            expected='\n\n'.join(c['value']+'\n\n> '+c['quote'] for c in stored['claims'])
                            if n['content'].strip()!=expected.strip():raise ValueError('Retained body differs')
                            if any(c['value'] not in {x['value'] for x in notes} for c in stored['claims']):raise ValueError('Unreviewed retained claim')
                            outcome='accepted' if notes and all(x['kind']=='preference' for x in notes) else 'needs_review'
                            reason='Validated original completed event and exact retained source; technical claims still require validation'
                            evidence.update(event_id=event,notes=notes)
                        else:
                            # Human-readable automatic notes are reprocessed only via normal queued saving.
                            reason='Legacy automatic note requires current canonical capture; original job preserved'
                    except (ValueError,KeyError,TypeError):reason='Legacy capture fails current complete-evidence admission contract'
            review(db,n,outcome,n.get('scope') or 'unknown',reason,evidence)
        with db:db.execute('INSERT OR REPLACE INTO memory_candidate_triage VALUES(?,?,?,?,?,?)',(n['path'],raw,POLICY,outcome,reason,time.time()))
        outcomes[outcome]=outcomes.get(outcome,0)+1
    return {'examined':examined,'outcomes':outcomes,'policy':POLICY}
