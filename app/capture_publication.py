"""Publish owned capture evidence as ordinary files; retain legacy originals on repair."""
import hashlib
import json
from pathlib import Path
import re
import time

from canonical import canonical_path


def filename(event_id, index):
    # Preserve existing plain SHA-256 legacy names. Namespaced IDs must bind the
    # entire identity and must never expose ':' as an NTFS alternate data stream.
    prefix = event_id[:24] if re.fullmatch(r'[0-9a-f]{64}', event_id) else 'capture-' + hashlib.sha256(event_id.encode('utf-8')).hexdigest()[:32]
    return prefix + '-' + str(index) + '.md'


def destination(config):
    vault = canonical_path(config['vault'])
    folder = vault / '40-Automatic';folder.mkdir(exist_ok=True)
    if canonical_path(folder) != folder:raise ValueError('Capture publication folder was redirected; review required')
    return folder


def render(event_id, payload, note, path, *, legacy=False):
    status = 'accepted' if note['kind'] == 'preference' or note.get('durability') == 'consequential_decision' else 'experimental'
    meta = {'title': note['title'], 'type': note['kind'], 'status': status,
            'date': payload.get('occurred_at') or time.strftime('%Y-%m-%d'), 'permalink': 'main/40-automatic/' + path.stem,
            'cwd': payload.get('cwd') or 'global', 'source_client': payload['kind'], 'source_event': event_id,
            'automatic_capture': True, 'derived_from': payload.get('_origin', {}).get('derived_from', []),
            'history_origin': 'automatic_capture'}
    meta.update(subject=note['subject'], predicate=note['predicate'], value=note['value'], applicability=note['scope'])
    if not legacy:
        # The source event, exact quote and offsets remain in admission_reviews.
        # The original paragraph already contains the conditions and exceptions.
        meta['limitations'] = note['limitations']
        if note.get('related_path'):
            meta['related_path'] = note['related_path']
    fm = '\n'.join(k + ': ' + json.dumps(v, ensure_ascii=False) for k, v in meta.items())
    if not legacy:
        return meta, f'---\n{fm}\n---\n\n{note["value"]}\n'
    # Only for byte-equivalent validation after an interrupted older publication.
    evidence = '\n'.join('- [' + q['source'] + '] ' + q['quote'].replace('\n', ' ') for q in note['evidence'])
    related = '\n\n## Related\n\n' + note['related_path'] if note.get('related_path') else ''
    text = (f'---\n{fm}\n---\n\n# {note["title"]}\n\n## Applies when\n\n{note["scope"]}\n\n## Lesson\n\n{note["value"]}'
            f'\n\n## Evidence\n\n{evidence}\n\nSource: {payload["source"]} (byte {payload["offset"]})'
            f'\n\n## Limits\n\n{note["limitations"]}\n\nAutomatically extracted from conversation; technical claims '
            f'have not been independently rerun by this listener.{related}\n')
    return meta, text


def _verified_text(path, event_id, payload, note, text):
    actual = path.read_text(encoding='utf-8')
    if actual != text and actual != render(event_id, payload, note, path, legacy=True)[1]:
        raise RuntimeError('Existing capture differs; manual review required')
    return actual


def save(config, event_id, payload, notes):
    from deferred_writes import document
    folder = destination(config);saved = []
    for index, note in enumerate(notes):
        path = folder / filename(event_id, index)
        meta, text = render(event_id, payload, note, path)
        if path.exists():
            if canonical_path(path) != path:raise ValueError('Capture destination was redirected; review required')
        else:
            with path.open('x', encoding='utf-8') as stream:stream.write(text)
        text = _verified_text(path, event_id, payload, note, text)
        saved.append({'path': str(path), 'permalink': meta['permalink'], 'title': note['title'],
                      'expected_body': document(text)['body'], 'expected_event': event_id})
    return saved


def needs_repair(event_id, files):
    return any(Path(item['path']).name == event_id[:24] + '-' + str(i) + '.md'
               and Path(item['path']).name != filename(event_id, i) for i, item in enumerate(files))


def repair(service, job, payload, files):
    """Resume an owned saved response, never reclassify or delete prior evidence."""
    event_id = job['id']
    if not needs_repair(event_id, files):return False
    from listener import validate_notes
    from learning_origin import project_candidate
    from admission import POLICY, finalize_capture
    from capture_sanitizer import sanitize_capture
    envelope = sanitize_capture(json.loads(job['result']), 'memory').value
    if envelope.get('admission_policy') != POLICY:raise ValueError('Legacy publication needs source review under the current policy')
    learning = project_candidate(payload, event_id)
    from task_experience import task_payload
    learning=task_payload(service.store.db,payload.get('_event',{}).get('id') or event_id,learning)
    notes = validate_notes(envelope['judgment'], learning, envelope['existing'])
    if len(notes) != len(files):raise ValueError('Legacy publication does not bind its complete output set')
    folder = destination(service.config)
    for index, (item, note) in enumerate(zip(files, notes)):
        path = folder / (event_id[:24] + '-' + str(index) + '.md')
        if Path(item['path']).absolute() != path:raise ValueError('Legacy publication destination is not owned by this capture')
        meta, text = render(event_id, learning, note, path)
        if item['permalink'] != meta['permalink']:
            raise ValueError('Legacy original differs from its captured response; source review required')
        _verified_text(path, event_id, learning, note, text)
    replacements = save(service.config, event_id, learning, notes)
    finalize_capture(service.config, service.home, event_id, learning, notes, replacements)
    db = service.store.db
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS capture_publication_repairs('
                   'job_id TEXT PRIMARY KEY,originals TEXT NOT NULL,replacements TEXT NOT NULL,at REAL NOT NULL)')
        db.execute('INSERT OR IGNORE INTO capture_publication_repairs VALUES(?,?,?,?)',
                   (event_id, json.dumps(files, ensure_ascii=False), json.dumps(replacements, ensure_ascii=False), time.time()))
        db.execute("UPDATE jobs SET files=?,available=?,error=NULL WHERE id=?",
                   (json.dumps(replacements), time.time() + 10, event_id))
    return True
