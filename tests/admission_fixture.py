"""Explicit source review for isolated tests that need current knowledge."""
from datetime import datetime, timezone
from admission import review
from memory_runtime import parse_note


def admit_note(memory, path, scope=None):
    note = parse_note(path, memory.vault)
    review(memory.db, note, 'accepted', scope or note['scope'],
           'Isolated fixture: source and applicability reviewed',
           {'current_spans': [note['content']], 'effective_metadata': {
               'status': 'verified', 'type': 'pattern',
               'verified_at': datetime.now(timezone.utc).isoformat()}})
