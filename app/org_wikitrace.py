"""Read one selected WikiTrace compilation and turn from the local host."""
import json
from pathlib import Path
import re

STEP = re.compile(r'step-[0-9]{4,12}')
RAW_FILE = re.compile(r'[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,90}\.jsonl')


def records(root, relative):
    from org_rules import RegistryError
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise RegistryError(400,'Corpus path leaves the selected directory')
    with path.open('rb') as stream:
        while line := stream.readline(2**20 + 1):
            if len(line) > 2**20:
                raise RegistryError(400,'A corpus record exceeds one MiB')
            yield json.loads(line)


def load(args):
    from org_rules import RegistryError
    if not STEP.fullmatch(args.step) or args.line < 1 or not RAW_FILE.fullmatch(args.raw_file):
        raise RegistryError(400,'Choose a valid step, JSONL filename and one-based line')
    root = Path(args.corpus).resolve()
    try:
        selected = None
        for row in records(root, 'compilation/compilations.jsonl'):
            if not isinstance(row,dict):
                raise RegistryError(400,'A compilation must be an object')
            if row.get('step_id') == args.step:
                if selected is not None:
                    raise RegistryError(400,'The corpus contains duplicate compilation steps')
                selected = row
        if selected is None:
            raise RegistryError(404,'Missing selected compilation')
        relative = f'raw/{args.step}/{args.raw_file}'
        turns = records(root, relative)
        try:
            for number, turn in enumerate(turns, 1):
                if number == args.line:
                    return dict(rule=args.rule,version=args.version,evidence=args.evidence,record=selected,
                                raw_turn=dict(file=args.raw_file,line=number,data=turn))
        finally:
            turns.close()
    except (OSError,ValueError,RecursionError) as exc:
        raise RegistryError(400,'Cannot read the selected WikiTrace corpus as JSONL') from exc
    raise RegistryError(404,'Missing selected trajectory line')


def contains_original(turn, original):
    pending = [turn]
    while pending:
        value = pending.pop()
        if isinstance(value,str) and original in value:
            return True
        if isinstance(value,list):
            pending.extend(value)
        elif isinstance(value,dict):
            pending.extend(value.values())
    return False
