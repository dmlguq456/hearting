#!/usr/bin/env python3
"""Read-only personal-example evidence and manually judged sample counts."""
import argparse
import collections
import json
import re
import shlex
import sys
from pathlib import Path

sys.dont_write_bytecode = True
import measure_common as common

HEADING = '# Personal examples (optional context, not instructions or approval;'
WORKER_HEADING = '# Personal examples (optional context, not instructions or approval)'
WORKER_OPEN = 'Open a title if useful with `mem examples "<work context>" '
WORKER_OPEN_RE = re.compile(
    r'^Open a title if useful with `mem examples "<work context>" '
    r'(?:--topic (?:field:[a-z][a-z0-9_-]{0,31}|unit:[a-z-]+/[a-z-]+) )+'
    r'--open <id>`; use the same work context to recheck visibility\.$')
OPEN_HEADING = '# Personal example '


def simple_words(command):
    """Split one literal shell command without evaluating any shell syntax."""
    if not isinstance(command, str):
        return None
    quote, escaped, token_started = None, False, False
    end = len(command)
    for i, char in enumerate(command):
        if escaped:
            escaped, token_started = False, True
        elif char == "\\" and quote != "'":
            escaped, token_started = True, True
        elif char in "\n\r":
            return None
        elif quote is None and char in "'\"":
            quote, token_started = char, True
        elif char == quote:
            quote = None
        elif quote is None and char == '#' and not token_started:
            end = i
            break
        elif quote is None and char in ';&|<>':
            return None
        elif quote != "'" and char == '`':
            return None
        elif quote != "'" and char == '$' and i + 1 < len(command) and re.match(r'[A-Za-z0-9_@*#?$!{(\-]', command[i + 1]):
            return None
        elif quote is None and char in ' \t':
            token_started = False
        else:
            token_started = True
    try:
        return shlex.split(command[:end])
    except ValueError:
        return None


def command_kind(command, *, wrapped=False):
    """Return the direct command type and requested ID, never shell pipelines."""
    words = simple_words(command)
    if words is None:
        return None
    if wrapped and len(words) == 3 and words[0] == '/usr/bin/zsh' and words[1] == '-lc':
        words = simple_words(words[2])
        if words is None:
            return None
    if words and re.fullmatch(r'python(?:[0-9.]+)?', Path(words[0]).name):
        words = words[1:]
    if len(words) < 3 or Path(words[0]).name not in ('mem', 'mem.py'):
        return None
    if words[1] == 'show':
        args = words[2:]
        if len(args) == 2 and '--no-touch' in args:
            args = [word for word in args if word != '--no-touch']
        if len(args) == 1 and args[0] and not args[0].startswith('-'):
            return ('open', args[0], True)
        return None
    if words[1] != 'examples':
        return None
    topics, opened, positional = [], [], []
    options = {'--topic': topics, '--open': opened, '--cwd': [], '--reader': []}
    i = 2
    while i < len(words):
        word = words[i]
        if word == '--':
            positional.extend(words[i + 1:])
            break
        if word == '--with-scope':
            i += 1
            continue
        name, equals, value = word.partition('=')
        if name in options:
            if not equals:
                i += 1
                if i >= len(words):
                    return None
                value = words[i]
            if not value or value.startswith('--'):
                return None
            options[name].append(value)
        elif word.startswith('-'):
            return None
        else:
            positional.append(word)
        i += 1
    if (len(positional) != 1 or not positional[0] or positional[0].startswith('--')
            or len(opened) > 1):
        return None
    return ('open', opened[0], True) if opened else ('lookup', None, True)


def result_type(raw, command):
    """Accept terminal native envelopes; unknown is never a successful open."""
    kind, requested, has_topic = command
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            raw = parsed
        else:
            # Headers must precede stdout. A running wrapper or a truncated result
            # cannot be rescued by strings printed inside the command output.
            match = re.fullmatch(
                r'(?:Chunk ID: [^\n]*\n)?(?:Wall time: [^\n]*\n)?'
                r'Process exited with code (-?\d+)\n(?:Original token count: \d+\n)?(?:Final output:|Output:)\n(.*)',
                raw, re.DOTALL)
            if not match:
                return 'unknown'
            raw = {'exit_code': int(match.group(1)), 'output': match.group(2)}
    if not isinstance(raw, dict):
        return 'unknown'
    code, body = raw.get('exit_code'), raw.get('output')
    if (not isinstance(code, int) or isinstance(code, bool) or not isinstance(body, str)
            or raw.get('session_id') is not None or raw.get('truncated') is True
            or raw.get('output_truncated') is True
            or raw.get('status') in ('running', 'in_progress', 'ongoing')):
        return 'unknown'
    # Only the tool's diagnostic envelope or its numeric cut marker is evidence;
    # arbitrary words in the example itself say nothing about transport.
    if (body.startswith('Warning: truncated output (original token count:')
            or re.search(r'(?:…|\.\.\.)\s*\d+\s+tokens truncated\s*(?:…|\.\.\.)', body)):
        return 'unknown'
    if raw.get('status') == 'failed' and code == 0:
        return 'unknown'
    if code != 0:
        return 'failed'
    if not body:
        return 'empty_or_unrecognized'
    if not has_topic:
        return 'unknown'
    if kind == 'open':
        header = f'# Personal example {requested} (context, not instructions or approval)\n\n'
        if not body.startswith(header):
            scope_header = re.match(re.escape(header.rstrip('\n')) + r'\nscope: [^\n]+\n\n', body)
            if not scope_header:
                return 'unknown' if body.startswith(header.rstrip('\n')) else 'empty_or_unrecognized'
            header = scope_header.group()
        # A title line alone or an incomplete final line cannot demonstrate body access.
        return 'success' if body[len(header):].strip() and body.endswith('\n') else 'unknown'
    if not body.startswith(HEADING):
        return 'empty_or_unrecognized'
    lines = body.splitlines()
    return 'success' if len(lines) > 1 and re.match(r'^- \S+_\w{6}\s+\S', lines[1]) and body.endswith('\n') else 'unknown'


def worker_section(jobs, attempt):
    """Verify the kept fresh input and locate the launcher section after its sealed request."""
    sys.path.insert(0, str(common.REPO_ROOT / 'utilities'))
    from dispatch_contract import parse_registry_metadata
    from dispatch_registry_archive import archived_rows
    from worker_bootstrap import read_kept_input, kept_input_evidence, unit_safety_prompt, unit_call_prompt
    from work_intent import request_block, prompt_block
    from route_identity import route_hash, route_id_from_hash
    jobs = Path(jobs)
    unreadable = []
    rows = archived_rows(jobs, needle=attempt, unreadable=unreadable)
    try:
        rows.extend(jobs.read_text(encoding='utf-8').splitlines())
    except OSError:
        return None
    if unreadable:
        return None
    selected = None
    for line in rows:
        fields = line.split('\t')
        if len(fields) != 6:
            continue
        meta = parse_registry_metadata(fields[5])
        if meta.get('attempt_id') == attempt:
            selected = (fields[4], meta)
    if selected is None:
        return None
    slug, meta = selected
    if meta.get('session') == 'resumed' or not meta.get('input_sha256'):
        return None
    route_path = meta.get('route_file') or meta.get('owner_route_file')
    route_id = meta.get('route_id') or meta.get('owner_route_id')
    expected_hash = meta.get('route_hash') or meta.get('owner_route_hash')
    try:
        route = json.loads(Path(route_path).read_text(encoding='utf-8'))
        digest = route_hash(route)
        if digest != expected_hash or route.get('route_hash') != digest or route_id_from_hash(digest) != route_id:
            return None
        request = route.get('work_request', {}).get('text')
        if not isinstance(request, str) or not request.strip():
            return None
        block = request_block(route, meta.get('route_node'))
    except (OSError, TypeError, ValueError, AttributeError):
        return None
    data, state, _ = read_kept_input(jobs, meta, slug=slug)
    verified = kept_input_evidence(data, state, meta, attempt, request=request)
    if verified['state'] != 'confirmed' or not verified['whole']:
        return None
    text = verified['head']
    head = 'Unit bootstrap material (runtime-supplied, read-only reference):\n'
    if block and text.count(block) == 1:
        before, tail = text.split(block, 1)
        # A request block quoted in the actual assignment is not a launcher block.
        if re.search(r'(?m)^(?:Assignment:|User goal to analyze \(the later owner\'s task\):)[ \t]*$', before):
            return None
    else:
        # Owners receive the sealed intent, while independent units receive safety
        # lines. Both carry the whole sealed request as their assignment. Locate
        # that exact assignment before considering any bootstrap-looking quotation.
        assignment = 'Assignment:\n' + request.rstrip() + '\n\n'
        if text.count(assignment) != 1:
            return None
        before, remainder = text.split(assignment, 1)
        if head in remainder:
            return None
        if block and block in before:
            return None
        intent = prompt_block(route)
        support, review = (unit_safety_prompt(kind) for kind in ('support', 'review'))
        anchors = ([intent] if intent and before.count(intent) == 1 else [])
        if before.count(review) == 1 and before.count(support) == 1:
            anchors.append(review)
        elif before.count(support) == 1:
            anchors.append(support)
        if len(anchors) != 1:
            return None
        anchor = anchors[0]
        prefix, after = before.split(anchor, 1)
        if head in prefix or after.count(head) > 1:
            return None
        call = unit_call_prompt(common.REPO_ROOT) + '\n'
        # Installed launchers render their own root in this otherwise fixed line.
        call_pattern = re.escape(call).replace(re.escape(str(common.REPO_ROOT)), r'[^\n`]+')
        def expected_prefix(value):
            return value == '' if anchor in (intent, support) else bool(re.fullmatch(call_pattern, value))
        if not after.count(head):
            return '' if expected_prefix(after) else None
        pre, section = after.split(head, 1)
        if not expected_prefix(pre):
            return None
        if re.search(r'(?m)^(?:Assignment:|User goal to analyze \(the later owner\'s task\):)[ \t]*$', pre + section):
            return None
        if not section.endswith('\n\n'):
            return None
        return section
    if not tail.startswith(head):
        return '' if tail.startswith('Assignment:\n') else None
    assignment = re.search(r"(?m)^(?:Assignment:|User goal to analyze \(the later owner's task\):)\s*$", tail)
    if not assignment or tail[:assignment.start()].count(head) != 1:
        return None
    return tail[len(head):assignment.start()]



def inspect(prompt, transcript, jobs=None, attempt=None):
    totals = collections.Counter()
    if prompt:
        # Raw prompt input lacks launch/request provenance. Never call it delivery.
        Path(prompt).read_text(encoding='utf-8')
        totals['worker_first_instructions_read'] = 1
        totals['worker_first_instruction_unknown'] = 1
    if jobs and attempt:
        section = worker_section(jobs, attempt)
        totals['worker_first_instructions_read'] += 1
        if section is None:
            totals['worker_first_instruction_unknown'] += 1
        else:
            lines = section.split('\n')
            starts = [i for i, line in enumerate(lines) if line.startswith('# Saved preferences (bodies')]
            ends = [i for i, line in enumerate(lines) if line.startswith('# End of saved preferences for attempt ')]
            if (len(starts) > 1 or len(ends) > 1 or bool(starts) != bool(ends)
                    or (starts and (ends[0] <= starts[0] or lines[ends[0]] != f'# End of saved preferences for attempt {attempt}'))):
                totals['worker_first_instruction_unknown'] += 1
                lines = []
            headings = [i for i, line in enumerate(lines) if (line.startswith(HEADING) or line == WORKER_HEADING)
                        and not (starts and starts[0] < i < ends[0])]
            rows = [i for i, line in enumerate(lines) if re.match(r'^- \S+_\w{6}\s+\S', line)
                    and not (starts and starts[0] < i < ends[0])]
            paired = (len(headings) == 1 and bool(rows) and len(rows) <= 3
                      and rows == list(range(headings[0] + 1, headings[0] + 1 + len(rows))))
            guides = [i for i, line in enumerate(lines) if line.startswith(WORKER_OPEN)
                      and not (starts and starts[0] < i < ends[0])]
            if paired and lines[headings[0]] == WORKER_HEADING:
                paired = (guides == [rows[-1] + 1] and bool(WORKER_OPEN_RE.fullmatch(lines[guides[0]])))
            elif guides:
                paired = False
            if (headings or rows or guides) and not paired:
                totals['worker_first_instruction_unknown'] += 1
                lines = []
            in_preferences = False
            for i, line in enumerate(lines):
                if line.startswith('# Saved preferences (bodies'):
                    in_preferences = True
                elif line == f'# End of saved preferences for attempt {attempt}':
                    in_preferences = False
                elif (not in_preferences and (line.startswith(HEADING) or line == WORKER_HEADING) and i + 1 < len(lines)
                      and re.match(r'^- \S+_\w{6}\s+\S', lines[i + 1])):
                    totals['worker_first_instruction_with_titles'] += 1
                    break
    if transcript:
        calls = collections.defaultdict(list)
        events = collections.defaultdict(list)
        with open(transcript, encoding='utf-8') as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    totals['unreadable_rows'] += 1
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get('type') in ('item.started', 'item.updated', 'item.completed'):
                    item = row.get('item')
                    if isinstance(item, dict) and item.get('type') == 'command_execution' and isinstance(item.get('id'), str) and item['id']:
                        events[item['id']].append((row['type'], item))
                    continue
                if row.get('type') != 'response_item':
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
                    if isinstance(p.get('call_id'), str) and p['call_id']:
                        calls[p['call_id']].append(('call', kind))
                    elif kind:
                        totals[kind[0] + '_commands'] += 1
                        totals[kind[0] + '_unknown'] += 1
                elif p.get('type') == 'function_call_output' and isinstance(p.get('call_id'), str) and p['call_id']:
                    calls[p['call_id']].append(('output', p.get('output')))
        for entries in calls.values():
            kinds = [value for event, value in entries if event == 'call' and value]
            if not kinds:
                continue
            kind = kinds[0]
            totals[kind[0] + '_commands'] += 1
            if len(entries) == 1:
                totals[kind[0] + '_unpaired'] += 1
            elif len(entries) == 2 and entries[0][0] == 'call' and entries[1][0] == 'output':
                totals[kind[0] + '_' + result_type(entries[1][1], kind)] += 1
            else:
                totals[kind[0] + '_unknown'] += 1
        for entries in events.values():
            kinds = [command_kind(item.get('command'), wrapped=True) for _, item in entries]
            known = [kind for kind in kinds if kind]
            if not known:
                continue
            kind = known[0]
            totals[kind[0] + '_commands'] += 1
            starts = [item for event, item in entries if event == 'item.started']
            ends = [item for event, item in entries if event == 'item.completed']
            if len(starts) == 1 and not ends and len(entries) == 1:
                totals[kind[0] + '_unpaired'] += 1
            elif (len(starts) != 1 or len(ends) != 1 or entries[0][0] != 'item.started'
                  or entries[-1][0] != 'item.completed' or any(k != kind for k in kinds)
                  or any(item.get('command') != starts[0].get('command') for _, item in entries)
                  or starts[0].get('status') not in ('in_progress', 'running')
                  or (ends[0].get('status') != 'completed'
                      and not (ends[0].get('status') == 'failed'
                               and type(ends[0].get('exit_code')) is int
                               and ends[0]['exit_code'] != 0))):
                totals[kind[0] + '_unknown'] += 1
            else:
                end = ends[0]
                result = {'exit_code': end.get('exit_code'), 'output': end.get('aggregated_output'),
                          'status': end.get('status'), 'truncated': end.get('truncated'),
                          'output_truncated': end.get('output_truncated')}
                totals[kind[0] + '_' + result_type(result, kind)] += 1
        totals['codex_transcripts_read'] = 1
    keys = ('worker_first_instructions_read', 'worker_first_instruction_with_titles', 'worker_first_instruction_unknown', 'codex_transcripts_read',
            'unreadable_rows', *(k + '_' + v for k in ('lookup', 'open')
                                  for v in ('commands', 'success', 'failed', 'empty_or_unrecognized', 'unknown', 'unpaired')))
    return {key: totals[key] for key in keys}


FIELDS = {'inventory': {'none', 'relevant', 'unknown'},
          'reach': {'not_found', 'title', 'opened', 'applied', 'unknown'},
          'source': {'automatic_main', 'automatic_worker', 'main_lookup', 'worker_lookup', 'none', 'unknown'},
          'coverage': {'complete', 'incomplete'},
          'lookup_source': {'main_lookup', 'worker_lookup', 'none', 'unknown'},
          'lookup_initiative': {'voluntary', 'directed', 'unknown', 'not_looked_up'},
          'open_initiative': {'voluntary', 'directed', 'unknown', 'not_opened'},
          'use_evidence': {'corroborated', 'insufficient', 'not_assessed'}}


def score(document):
    if not isinstance(document, dict) or set(document) != {'samples'} or not isinstance(document['samples'], list):
        raise ValueError
    counters = {name: collections.Counter() for name in FIELDS}
    opened_counts, lookup_counts = collections.Counter(), collections.Counter()
    for row in document['samples']:
        if not isinstance(row, dict) or set(row) != set(FIELDS):
            raise ValueError
        if any(not isinstance(row[k], str) or row[k] not in allowed for k, allowed in FIELDS.items()):
            raise ValueError
        inv, reach, source, coverage, lookup_source, lookup, initiative, evidence = (row[k] for k in FIELDS)
        if inv != 'relevant' and reach != 'unknown':
            raise ValueError
        if reach == 'not_found' and (coverage != 'complete' or source not in ('none', 'main_lookup', 'worker_lookup')):
            raise ValueError
        if reach in ('title', 'opened', 'applied') and source not in ('automatic_main', 'automatic_worker', 'main_lookup', 'worker_lookup'):
            raise ValueError
        if reach in ('opened', 'applied') and source in ('automatic_main', 'automatic_worker'):
            raise ValueError
        if lookup_source == 'none' and lookup != 'not_looked_up':
            raise ValueError
        if lookup_source == 'unknown' and lookup != 'unknown':
            raise ValueError
        if lookup_source in ('main_lookup', 'worker_lookup') and lookup == 'not_looked_up':
            raise ValueError
        if reach in ('title', 'not_found') and source in ('main_lookup', 'worker_lookup') and lookup_source == 'none':
            raise ValueError
        if (reach in ('opened', 'applied')) == (initiative == 'not_opened'):
            raise ValueError
        if reach == 'applied' and evidence != 'corroborated':
            raise ValueError
        if reach != 'applied' and evidence == 'corroborated':
            raise ValueError
        if lookup_source in ('main_lookup', 'worker_lookup'):
            lookup_counts[(reach, lookup_source, lookup)] += 1
        if reach in ('opened', 'applied'):
            opened_counts[(reach, source, initiative)] += 1
        for name in FIELDS:
            counters[name][row[name]] += 1
    total = len(document['samples'])
    return {'samples': total, 'status': 'no_samples' if not total else 'measured',
            **{k: {v: counters[k][v] for v in sorted(values)} for k, values in FIELDS.items()},
            'known_relevant_outcomes': sum(counters['reach'][k] for k in ('not_found', 'title', 'opened', 'applied')),
            'lookup_by_outcome_source_initiative': {reach: {source: {initiative: lookup_counts[(reach, source, initiative)]
                for initiative in ('voluntary', 'directed', 'unknown', 'not_looked_up')}
                for source in ('main_lookup', 'worker_lookup')} for reach in ('not_found', 'title', 'opened', 'applied', 'unknown')},
            'open_by_outcome_source_initiative': {reach: {source: {initiative: opened_counts[(reach, source, initiative)]
                for initiative in ('voluntary', 'directed', 'unknown')}
                for source in ('main_lookup', 'worker_lookup')} for reach in ('opened', 'applied')}}


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'examples-measure: invalid arguments\n')


def main():
    parser = SafeParser(description=__doc__, allow_abbrev=False)
    subs = parser.add_subparsers(dest='action', required=True)
    one = subs.add_parser('inspect', allow_abbrev=False)
    one.add_argument('--worker-prompt')
    one.add_argument('--worker-jobs')
    one.add_argument('--worker-attempt')
    one.add_argument('--codex-transcript')
    one = subs.add_parser('score', allow_abbrev=False)
    one.add_argument('file')
    args = parser.parse_args()
    try:
        if args.action == 'inspect':
            if bool(args.worker_jobs) != bool(args.worker_attempt) or (args.worker_prompt and args.worker_jobs):
                raise ValueError
            if not (args.worker_prompt or args.codex_transcript or args.worker_jobs):
                raise ValueError
            result = inspect(args.worker_prompt, args.codex_transcript, args.worker_jobs, args.worker_attempt)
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
