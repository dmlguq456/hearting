#!/usr/bin/env python3
"""Read-only personal-example evidence and manually judged sample counts."""
import argparse
import collections
import json
import re
import shlex
import sys
from pathlib import Path

import measure_common as common

HEADING = '# Personal examples (optional context, not instructions or approval;'
OPEN_HEADING = '# Personal example '


def command_kind(command):
    # Accept only a single direct command, not documentation, scripts or pipelines.
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if any(x in command for x in ('\n', ';', '|', '&', '`', '$(', '>', '<')):
        return None
    if words and Path(words[0]).name.startswith('python'):
        words = words[1:]
    if len(words) < 3 or Path(words[0]).name not in ('mem', 'mem.py') or words[1] != 'examples':
        return None
    if '--topic' not in words or words.index('--topic') + 1 >= len(words):
        return None
    if '--open' in words:
        return 'open' if words.index('--open') + 1 < len(words) else None
    return 'lookup'


def result_type(raw, kind):
    # The Codex exec_command wrapper reports both an exit code and its output.
    # An incomplete response or async process is never evidence of success.
    if not isinstance(raw, str):
        return 'unknown'
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        code, body = parsed.get('exit_code'), parsed.get('output')
    else:
        match = re.search(r'(?:Process exited with code|exit_code:)\s*(-?\d+)', raw)
        code = int(match.group(1)) if match else None
        body = raw.split('Final output:\n', 1)[1] if 'Final output:\n' in raw else None
    if code is None or not isinstance(body, str):
        return 'unknown'
    if code != 0:
        return 'failed'
    if kind == 'open':
        return 'success' if body.lstrip().startswith(OPEN_HEADING) else 'empty_or_unrecognized'
    return 'success' if body.lstrip().startswith(HEADING) else 'empty_or_unrecognized'


def inspect(prompt, transcript):
    totals = collections.Counter()
    if prompt:
        text = Path(prompt).read_text(encoding='utf-8')
        # An instruction can quote the heading; only a complete section with a title row counts.
        lines = text.splitlines()
        in_preferences = False
        for i, line in enumerate(lines):
            if line.startswith('# Saved preferences (bodies'):
                in_preferences = True
            elif line.startswith('# End of saved preferences'):
                in_preferences = False
            elif (not in_preferences and line.startswith(HEADING) and i + 1 < len(lines)
                  and re.match(r'^- \S+_\w{6}\s+\S', lines[i + 1])):
                totals['worker_first_instruction_with_titles'] = 1
                break
        totals['worker_first_instructions_read'] = 1
    if transcript:
        pending = {}
        with open(transcript, encoding='utf-8') as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    totals['unreadable_rows'] += 1
                    continue
                if not isinstance(row, dict) or row.get('type') != 'response_item':
                    continue
                p = row.get('payload')
                if not isinstance(p, dict):
                    continue
                if p.get('type') == 'function_call' and p.get('name') in ('exec_command', 'functions.exec_command'):
                    try:
                        args = json.loads(p.get('arguments', ''))
                        kind = command_kind(args.get('cmd', args.get('command', '')))
                    except (ValueError, TypeError, AttributeError):
                        kind = None
                    if kind and isinstance(p.get('call_id'), str):
                        pending[p['call_id']] = kind
                        totals[kind + '_commands'] += 1
                elif p.get('type') == 'function_call_output' and p.get('call_id') in pending:
                    kind = pending.pop(p['call_id'])
                    totals[kind + '_' + result_type(p.get('output'), kind)] += 1
        for kind in pending.values():
            totals[kind + '_unpaired'] += 1
        totals['codex_transcripts_read'] = 1
    keys = ('worker_first_instructions_read', 'worker_first_instruction_with_titles', 'codex_transcripts_read',
            'unreadable_rows', *(k + '_' + v for k in ('lookup', 'open')
                                  for v in ('commands', 'success', 'failed', 'empty_or_unrecognized', 'unknown', 'unpaired')))
    return {key: totals[key] for key in keys}


FIELDS = {'inventory': {'none', 'relevant', 'unknown'},
          'reach': {'not_found', 'title', 'opened', 'applied', 'unknown'},
          'source': {'automatic_worker', 'main_lookup', 'worker_lookup', 'none', 'unknown'},
          'coverage': {'complete', 'incomplete'},
          'use_evidence': {'corroborated', 'insufficient', 'not_assessed'}}


def score(document):
    if not isinstance(document, dict) or set(document) != {'samples'} or not isinstance(document['samples'], list):
        raise ValueError
    counters = {name: collections.Counter() for name in FIELDS}
    for row in document['samples']:
        if not isinstance(row, dict) or set(row) != set(FIELDS):
            raise ValueError
        if any(not isinstance(row[k], str) or row[k] not in allowed for k, allowed in FIELDS.items()):
            raise ValueError
        inv, reach, source, coverage, evidence = (row[k] for k in FIELDS)
        if inv != 'relevant' and reach != 'unknown':
            raise ValueError
        if reach == 'not_found' and (coverage != 'complete' or source not in ('none', 'main_lookup', 'worker_lookup')):
            raise ValueError
        if reach in ('title', 'opened', 'applied') and source not in ('automatic_worker', 'main_lookup', 'worker_lookup'):
            raise ValueError
        if reach in ('opened', 'applied') and source == 'automatic_worker':
            raise ValueError
        if reach == 'applied' and evidence != 'corroborated':
            raise ValueError
        if reach != 'applied' and evidence == 'corroborated':
            raise ValueError
        for name in FIELDS:
            counters[name][row[name]] += 1
    total = len(document['samples'])
    return {'samples': total, 'status': 'no_samples' if not total else 'measured',
            **{k: {v: counters[k][v] for v in sorted(values)} for k, values in FIELDS.items()},
            'known_relevant_outcomes': sum(counters['reach'][k] for k in ('not_found', 'title', 'opened', 'applied'))}


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'examples-measure: invalid arguments\n')


def main():
    parser = SafeParser(description=__doc__, allow_abbrev=False)
    subs = parser.add_subparsers(dest='action', required=True)
    one = subs.add_parser('inspect', allow_abbrev=False)
    one.add_argument('--worker-prompt')
    one.add_argument('--codex-transcript')
    one = subs.add_parser('score', allow_abbrev=False)
    one.add_argument('file')
    args = parser.parse_args()
    try:
        if args.action == 'inspect':
            if not (args.worker_prompt or args.codex_transcript):
                raise ValueError
            result = inspect(args.worker_prompt, args.codex_transcript)
        else:
            result = score(common.read_json(args.file))
    except (OSError, UnicodeError, ValueError, TypeError):
        # Do not disclose a path, malformed input, or private contents in diagnostics.
        print('examples-measure: unreadable or invalid input', file=sys.stderr)
        return 2
    common.emit(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
