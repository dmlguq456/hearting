"""SD-157: one proof-bound successor per proven-dead execution.

The jobs lock owns the claim and lineage. Launching stays in the checked adapter;
its existing registration/spawn fence handles a lost launcher response. Original
terminal rows are evidence and are never rewritten into replacement outcomes.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import dataclasses
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import Callable

import dispatch_contract as DC
from artifact_receipt import _write_once
from dispatch_attempt_policy import SAME_PROVIDER_REFUSAL, content_refusal, readable_result
from dispatch_registry_cache import (demand_replacement_rows, registry_file_lines, registry_lines,
                                     registry_view)
import route_authority

ROOT = Path(__file__).resolve().parents[1]
DEATH_NOTES = frozenset({
    'dead-exact-pid', 'dead-namespace-absent', 'dead-worker-silent-exit',
    'dead-missing-result', 'dead-parent-orphaned', 'dead-governor-reservation-transfer',
    'dead-no-progress', 'dead-timeout',
})
# An owner whose runtime died under it: the process exited (`dead-runtime-exit`), the runtime
# returned an error envelope such as a provider 5xx (`dead-runtime-error`), or the provider refused
# the session (`dead-auth`). An explicit `start` replaces each settled failed attempt through the
# same checked path without a count cutoff; the parent's bound completion carrier replaces one
# observed column set once. Same set as `dispatch_supervisor_terminal.RUNTIME_END_NOTES`.
RUNTIME_DEATH_NOTES = frozenset({'dead-runtime-exit', 'dead-runtime-error', 'dead-auth'})
SCHEMA = 'automatic-dead-replacement-v1'
# D2: a frame leg whose `top` the frame rule assigned is replaced once, one profile lower, when it
# stops at a usage limit. The claim carries exactly this value; nothing else may.
FRAME_CAPACITY = 'frame-capacity'
# Stops whose existing explicit-resume behavior is retained: a usage limit, an owner its launcher
# closed before spawning, or an owner that ended BLOCKED and has since been answered. Each pause
# opens its own family (`after_capacity` keeps the digests of existing capacity families unchanged).
CORRECTED = 'corrected'
# The parent supplied a pending request for an interrupted recorded unit turn.
UNIT_CORRECTED = 'unit-corrected'
# An owner that ended BLOCKED (or with a handoff-format error) while no person has answered and no
# declared gate holds it: the runtime carries its original result and report to a replacement owner
# as observations, never as an answer. It is a pause of its own family, taken once per owner.
OBSERVED = 'observed'
# A frame leg the person stopped alone: relaunched only by the person's next explicit `start`
# of its route, never by a carrier or tick, in a family of its own like the other pauses.
STOPPED = 'stopped'
PAUSE_KINDS = frozenset({'capacity', 'unlaunched', CORRECTED, UNIT_CORRECTED, OBSERVED, STOPPED})
# The predecessor never reached its API server and the host still does not answer: a bound parent
# carrier holds its one automatic replacement inside its own wait instead of launching into the outage.
NETWORK_WAIT = 'replacement-network-wait'
FRAME_TRANSITION = {'from': 'top', 'to': 'deep', 'reason': 'capacity', 'ordinal': 1, 'origin': 'frame-rule'}
CONTINUATION_WAIT_NOTE = (
    'This route has already used its one automatic continuation. If you raise a human gate later, '
    'wait for the person: call the bounded workflow-supervisor.py await-release again after each timeout, '
    'and do not end the turn at the gate; ending there leaves the work for a person to restart.\n')


def _bytes(value):
    def canonical(item, path=()):
        if isinstance(item, dict):
            preserve = any(path[index:index + 2] in {
                               ("applied_permissions", "opencode_permission"),
                               ("applied_permissions", "opencode_selected_agent_permission"),
                           }
                           for index in range(max(0, len(path) - 1)))
            keys = list(item) if preserve else sorted(item)
            return {key: canonical(item[key], (*path, key)) for key in keys}
        if isinstance(item, list):
            return [canonical(value, path) for value in item]
        return item

    return (json.dumps(canonical(value), sort_keys=False, ensure_ascii=False,
                       separators=(',', ':'))+'\n').encode()


def _digest(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'att-[A-Za-z0-9._-]{1,240}', value):
        raise DC.DispatchContractError('replacement-attempt-invalid')
    return value


def never_started(status, metadata):
    """A terminal row whose launch fence proves no payload ever began.

    Some standard owners retain the launcher/carrier PID after the payload was
    refused. Keep that identity usable only when its existing exact teardown
    receipt proves the process group and attempt descendants were cleaned up.
    The launch and process guards still reobserve liveness before replacement.
    """
    return (status == 'done' and metadata.get('launch_outcome') == 'never-launched'
            and metadata.get('launch_started') != '1'
            and (not metadata.get('pid') or DC._settled_cleanup_receipt(metadata)))


def _once(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = _bytes(value)
    if path.is_symlink() or (not _write_once(path.parent, path, raw) and path.read_bytes() != raw):
        raise DC.DispatchContractError('replacement-record-conflict', str(path))


def _read(path):
    if path.is_symlink():
        raise DC.DispatchContractError('replacement-record-symlink', str(path))
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise DC.DispatchContractError('replacement-record-unreadable', str(path)) from exc
    if not isinstance(value, dict):
        raise DC.DispatchContractError('replacement-record-invalid', str(path))
    return value


def _directory(jobs):
    return Path(jobs).resolve().parent / 'automatic-replacements'


def registry_text(jobs):
    """The registry text as ``Path.read_text().splitlines()`` from the pass observation.

    Inside ``registry_read_scope`` this is that pass's one pinned generation;
    outside it is one stable read, the same contract ``registry_lines`` already
    has. A generation ``read_text`` could not decode is not text: keep the
    existing failure (the readers treat it as unreadable) instead of handing
    them replacement characters.
    """
    path = Path(jobs)
    lines = registry_lines(path)
    if registry_view(path).has_invalid_utf8:
        raise UnicodeError("registry-invalid-utf8")
    return lines


def _rows(lines):
    """Rows of exactly these lines by attempt id; each call owns the rows it gets.

    A row whose text the shared index (``registry_rows``) already parsed is copied from
    there instead of parsed again, so a process holds one parsed registry however often it
    asks and nothing is kept for the next call. The answer comes from ``lines`` alone: a
    row the index has not seen, or saw with other text, is parsed here."""
    held = _REGISTRY_ROWS_MEMO[1] or {}
    return _parse_rows(lines, known={fields[5]: meta for fields, meta in held.values()})


_REGISTRY_ROWS_MEMO = [None, None, None]


def registry_rows(jobs):
    """Read-only rows by attempt id of one registry file, parsed once per file generation.

    For lookups that never change the rows: Fleet's per-tick notice checks and the
    replacement controller's reads that are not of the lock holder's own lines. The rows
    come from the shared registry view, so a generation another reader already parsed is
    not split or parsed again, and a rewrite that kept the leading rows keeps their rows.
    A file the view cannot answer exactly as ``read_text`` would (other line separators,
    invalid UTF-8) is read and parsed as text, memoized by its stat. Callers must not mutate the returned rows."""
    path = Path(jobs)
    demand_replacement_rows()
    view = registry_view(path)
    found = view.replacement_rows()
    if found is not None:
        memo_key, rows, duplicate = _REGISTRY_ROWS_MEMO
        if memo_key is not view:
            rows, duplicate = found
            _REGISTRY_ROWS_MEMO[:] = [view, rows, duplicate]
        if duplicate is not None:
            raise DC.DispatchContractError('replacement-attempt-ambiguous', duplicate)
        return rows
    before = path.stat()
    key = (str(path), before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
           before.st_ctime_ns)
    memo_key, cached, _duplicate = _REGISTRY_ROWS_MEMO
    if cached is not None and memo_key == key:
        return cached
    cached = _parse_rows(path.read_text(encoding='utf-8').splitlines())
    after = path.stat()
    if (str(path), after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
            after.st_ctime_ns) == key:
        _REGISTRY_ROWS_MEMO[:] = [key, cached, None]
    return cached


def _parse_rows(lines, *, keep_fields=True, known=None):
    """Rows by attempt id: ``(fields, meta)``, or ``(line index, meta)`` without fields.

    ``known`` maps a row's metadata text to its already parsed metadata."""
    result = {}
    for index, line in enumerate(lines):
        fields = line.split('\t')
        if len(fields) != 6:
            continue
        held = known.get(fields[5]) if known else None
        meta = DC.parse_registry_metadata(fields[5]) if held is None else dict(held)
        aid = meta.get('attempt_id')
        if aid:
            if aid in result:
                raise DC.DispatchContractError('replacement-attempt-ambiguous', aid)
            result[aid] = (fields if keep_fields else index, meta)
    return result


@contextmanager
def _locked(jobs):
    jobs = Path(jobs).resolve()
    DC.ensure_global_registry_writable(jobs)
    with Path(str(jobs)+'.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield jobs.read_text().splitlines()


INPUT_OPTIONS = frozenset({'--start', '--register', '--dry-run', '--attempt-id',
    '--jobs', '--worktree', '--prompt-file', '--prompt-text', '--automatic-retry-of'})
RESOLVED_INPUT_KEYS = ('capability', 'capability_mode', 'unit', 'worker_type',
    'worker_mode', 'assigned_contract', 'dispatch_depth', 'intensity', 'qa',
    'sandbox', 'permission_mode', 'parent_harness', 'parent_transport',
    'parent_sandbox', 'launch_authority', 'parent_session_id', 'parent_attempt_id',
    'execution_surface', 'registered_worker', 'fallback_hop', 'model_role',
    'model_profile', 'model', 'reasoning', 'resolved_model_settings', 'runtime_dir',
    'resolved_completion_delivery', 'parent_completion_delivery')


def _applied_permissions(args):
    result = {}
    posture = getattr(args, 'resolved_permission_posture', None)
    if isinstance(posture, dict):
        result['claude'] = {key:posture.get(key) for key in
                           ('mode','mode_flag','allowed_tools','inherited_default_mode')}
    if hasattr(args, 'replacement_runtime_sandbox'):
        result['runtime_sandbox'] = args.replacement_runtime_sandbox
    grant = getattr(args, 'execution_access_grant', None)
    if grant is not None:
        result['execution_access'] = json.loads(json.dumps(dataclasses.asdict(grant), default=str))
    config = getattr(args, 'opencode_config_content', None)
    if config:
        import opencode_runtime
        result['opencode_permission'] = opencode_runtime.opencode_permission_from_config(config)
        selected_agent = getattr(args, 'agent', None)
        if selected_agent:
            selected_permission = opencode_runtime.opencode_agent_permission_from_config(
                config, selected_agent)
            result['opencode_selected_agent_permission'] = {
                'agent': selected_agent,
                'permission': opencode_runtime.opencode_permission_ordered_view(
                    selected_permission),
                # Keep the native ordered mapping as well: recovery address
                # checks must compose global rules followed by this override.
                'local_policy': selected_permission,
            }
    for key in ('launch_lifecycle','nested_headless_network'):
        if hasattr(args,key): result[key] = getattr(args,key)
    if hasattr(args, 'approval'):
        result['approval'] = args.approval
    import commit_policy
    projection = commit_policy.launch_permission_projection(args)
    result['commit_policy'] = {'may_commit': bool(projection.get('may_commit'))}
    return result


def seal_launch_input(args, harness: str, task: str) -> str:
    """Called after wrapper validation, before its first registry mutation.

    Only raw caller input is retained: the rendered worker prompt embeds old
    identities and must never be replayed. No credentials/environment snapshot.
    """
    argv = getattr(args, 'replacement_input_argv', None)
    if argv is None or not getattr(args, 'attempt_id', None):
        return ''  # Legacy callers remain observable but cannot invent replay input.
    aid = _id(args.attempt_id)
    if harness not in {'claude', 'codex', 'opencode'} or not isinstance(task, str):
        raise DC.DispatchContractError('replacement-input-invalid')
    jobs = Path(args.jobs_path).resolve()
    defaults = {'--'+key.replace('_','-'): str(getattr(args,key))
                for key in ('parent_session_id','parent_attempt_id','parent_harness',
                            'parent_transport','parent_sandbox','launch_authority',
                            'sandbox','permission_mode','reviewed_evidence') if getattr(args,key,None)}
    normalized = _canonical_argv(_replace_options(list(argv), defaults, remove=INPUT_OPTIONS))
    payload = {
        'schema': SCHEMA, 'attempt_id': aid, 'harness': harness,
        'jobs': str(jobs), 'worktree': str(Path(args.worktree).resolve()),
        'argv': normalized, 'task': task,
        'resolved': {key: getattr(args, key) for key in RESOLVED_INPUT_KEYS
                     if hasattr(args, key)},
        'launch_home': str(ROOT), 'applied_permissions': _applied_permissions(args),
        'route_id': getattr(args, 'route_id', None) or '',
        'route_node': getattr(args, 'route_node', None) or '',
        'owner_route_id': getattr(getattr(args, 'owner_route_binding', None), 'route_id', ''),
    }
    if getattr(args, 'replacement_retry_brief', ''):
        payload['retry_brief'] = args.replacement_retry_brief
    if getattr(args, 'child_correction_refs', None):
        payload['correction_refs'] = args.child_correction_refs
    # The temp folder a non-Git start chose; recovery reuses only this value
    # (`dispatch_wrapper_common.recorded_worker_temp_dir`). Absent otherwise.
    if getattr(args, 'worker_temp_dir', ''):
        payload['worker_temp_dir'] = str(args.worker_temp_dir)
    # Why the launch had no separate raw_data_dir; display only, never compared on restart.
    if getattr(args, 'raw_data_source', ''):
        payload['raw_data_source'] = str(args.raw_data_source)
    path = _directory(jobs)/'inputs'/(aid+'.json')
    try:
        _once(path, payload)
    except DC.DispatchContractError as exc:
        if exc.reason != 'replacement-record-conflict':
            raise
        with _locked(jobs) as lines:
            if not _reseal_allowed(jobs, aid, path, payload, lines=lines,
                                   prior=getattr(args, 'automatic_retry_of', None)):
                raise
            _replace_record(path, payload)
    return ',replacement_input_digest='+_digest(payload)


# A later launcher of the same attempt may run from a newer release or another place (inside
# the parent's sandbox or on the host) and resolve afresh (admission still checks that against
# the source). The work and the permissions it is granted must not change
# (`route_authority.same_sealed_work`).
_RESEAL_STABLE_KEYS = route_authority.RESEAL_STABLE_KEYS


def _reseal_allowed(jobs, aid, path, payload, *, lines=None, prior=None):
    """A launcher stopped before its claim sealed this input; the next one may reseal it.

    Nothing ran under the seal of an owner recovery that no registry row names, so that seal
    binds nobody: the new one is judged against the original owner when it registers
    (`_validate_launch`), exactly as a first one is."""
    previous = _read(path)
    if not previous:
        return False
    lines = jobs.read_text(encoding='utf-8', errors='replace').splitlines() if lines is None else lines
    rows = []
    for line in lines:
        fields = line.split('\t')
        if len(fields) == 6:
            meta = DC.parse_registry_metadata(fields[5])
            if meta.get('attempt_id') == aid:
                rows.append((fields[1], meta))
    reservation = source_reservation(jobs, prior) if prior else None
    record = _read(_record_path(jobs, reservation['family_id'])) if reservation else None
    if record and record.get('replacement_attempt_id') != aid:
        record = None
    if not rows and record and (record.get('logical_node') or {}).get('node') == '__owner__':
        return True
    stored = json.loads(_bytes(payload))  # compare in the stored form: a tuple reads back as a list
    same_work = route_authority.same_sealed_work(previous, stored)
    if not same_work:
        detail = route_authority.permission_mismatch_detail(previous, stored)
        if record:
            _, source, replay = validate_claim_source(jobs, lines, record)
            _, current_route = _route(jobs, prior, source)
            same_work = route_authority.same_sealed_work(
                previous, stored, recovery=(record, source, replay, current_route))
        if not same_work:
            if detail:
                raise DC.DispatchContractError('replacement-input-tuple-mismatch',
                                               f"compared with this attempt's earlier preparation: {detail}")
            return False
    if not rows:
        return True
    if len(rows) != 1:
        return False
    status, meta = rows[0]
    return (status == 'open' and meta.get('launch_claimed') == '0'
            and meta.get('launch_started') != '1' and not meta.get('pid'))


def _replace_record(path, value):
    temporary = path.with_name('.'+path.name+'.'+os.urandom(8).hex()+'.tmp')
    try:
        with temporary.open('xb') as handle:
            handle.write(_bytes(value))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def launch_input(jobs, aid, meta):
    value = _read(_directory(jobs)/'inputs'/(_id(aid)+'.json'))
    if (value is None or value.get('schema') != SCHEMA or value.get('attempt_id') != aid
            or not DC.same_registry(value.get('jobs'), jobs)
            or _digest(value) != meta.get('replacement_input_digest')):
        raise DC.DispatchContractError('replacement-input-unproven', aid)
    return value


_CARRY_CHAIN_LIMIT = 64


def _sealed_owner(jobs, rows, attempt):
    """The sealed input of an owner attempt, or ``None`` when it is not provably one."""
    if attempt not in rows:
        return None
    _fields, meta = rows[attempt]
    if meta.get('worker_type') != 'owner':
        return None
    try:
        return launch_input(jobs, attempt, meta)
    except DC.DispatchContractError:
        return None


def _sealed_claude_owner(jobs, rows, attempt):
    sealed = _sealed_owner(jobs, rows, attempt)
    return sealed if sealed is not None and sealed.get('harness') == 'claude' else None


def launch_work(args):
    """The worktree and route a launch works on, as ``_same_owner_work`` compares them."""
    route = getattr(args, 'owner_route_binding', None) or args
    return {'worktree': args.worktree,
            'route': {key: getattr(route, key, None) for key in ('route_id', 'route_hash')}}


def _same_owner_work(jobs, attempt, sealed, *, worktree, route):
    """Whether the launch takes over work this owner really had: its worktree and its route.

    The caller names the predecessor itself, so a seal of other work hands it nothing. An owner
    that moved to a continuation route is replaced on that route, and its own move is on record
    (``current_owner_route``); a route that only names the owner's as its source proves none."""
    route_id = route.get('route_id')
    if not route_id or sealed.get('worktree') != str(Path(worktree).resolve()):
        return False
    if (sealed.get('owner_route_id') or sealed.get('route_id')) == route_id:
        return True
    from owner_route_binding import current_owner_route
    try:
        current, _status = current_owner_route(jobs, owner_attempt_id=attempt)
    except (OSError, ValueError):
        return False
    return current is not None and (current.route_id, current.route_hash) == (route_id, route.get('route_hash'))


def sealed_publish_branch(jobs, attempt, *, worktree, route):
    """The branch an owner attempt's sealed rules let it publish, "" when they publish nothing.

    ``worktree`` and ``route`` are the launch that names the attempt (``launch_work``).
    ``None`` when no seal answers: not provably an owner of the same work, a Codex seal, whose
    sandbox grants name no branch, or one taken while a Git operation withheld every commit and
    push."""
    import commit_policy
    sealed = _sealed_owner(jobs, _rows(registry_text(jobs)), attempt)
    if sealed is None or not _same_owner_work(jobs, attempt, sealed, worktree=worktree, route=route):
        return None
    applied = sealed.get('applied_permissions') or {}
    if (applied.get('commit_policy') or {}).get('may_commit') is False:
        return None
    if sealed.get('harness') == 'claude':
        tools = (applied.get('claude') or {}).get('allowed_tools')
        commands = None if tools is None else [
            rule[len('Bash('):-1] for rule in tools if rule.startswith('Bash(') and rule.endswith(')')]
    elif sealed.get('harness') == 'opencode' and applied.get('opencode_permission') is not None:
        import opencode_runtime
        commands = [pattern for pattern, effect in opencode_runtime.opencode_permission_rules_for_action(
            applied['opencode_permission'], 'bash') or () if effect == 'allow']
    else:
        commands = None
    return None if commands is None else commit_policy.published_branch(commands)


def carried_allowed_tools(jobs, retry_of, *, harness, worker_type, agent_home, worktree, route,
                          current_home=None):
    """The sealed Claude allow list an owner replacement keeps after a release move.

    A replacement owner of the same harness is held to the permissions its predecessor was
    sealed with (``route_authority.require_recovery_work``). The launcher computes the Claude
    allow list again from the release it runs on, so a release that grants more than the one
    that sealed the lineage (task-branch publication, for example) would make every
    replacement differ from its sealed predecessor. When the sealed Claude owner lineage ran
    on another release than ``current_home`` (the predecessor's own input, or any earlier
    link's), this returns the predecessor's sealed list with the spellings of its release
    moved to ``agent_home``: no rule is added and none is removed, so nothing a release grants
    later reaches the replacement. ``None`` leaves the ordinary launch computation in place:
    no predecessor, a stage or other harness, a sealed input that does not prove itself or is of
    other work than this launch's ``worktree`` and ``route`` (``_same_owner_work``), a
    lineage that stayed on one release (which computes the same list again, for the branch
    ``sealed_publish_branch`` names), or a list that names no path in its release (one sealed
    while a Git operation was in progress), which has nothing to move."""
    if not retry_of or worker_type != 'owner' or harness != 'claude':
        return None
    current = os.path.realpath(str(ROOT if current_home is None else current_home))
    rows = _rows(registry_text(jobs))
    previous = _sealed_claude_owner(jobs, rows, retry_of)
    if previous is None or not _same_owner_work(jobs, retry_of, previous, worktree=worktree, route=route):
        return None
    claude = (previous.get('applied_permissions') or {}).get('claude')
    tools = claude.get('allowed_tools') if isinstance(claude, dict) else None
    sealed_home = previous.get('launch_home')
    if (not isinstance(tools, list) or not all(isinstance(rule, str) for rule in tools)
            or not isinstance(sealed_home, str) or not sealed_home):
        return None
    moved = False
    attempt, seen, sealed = retry_of, set(), previous
    while sealed is not None and attempt not in seen and len(seen) < _CARRY_CHAIN_LIMIT:
        seen.add(attempt)
        home = sealed.get('launch_home')
        if isinstance(home, str) and home and os.path.realpath(home) != current:
            moved = True
            break
        attempt = rows[attempt][1].get('automatic_retry_of')
        sealed = _sealed_claude_owner(jobs, rows, attempt) if attempt else None
    if not moved or not route_authority.release_root_aliases(json.dumps(tools), sealed_home):
        return None
    return route_authority.readdress_release_roots(tools, sealed_home, agent_home)


def terminal_observation(fields, meta):
    from codex_dispatch_terminal import inspect_terminal_attempt
    return inspect_terminal_attempt(meta.get('log_file'), worktree=fields[3],
                                    artifact_root_metadata=meta.get('artifact_root'),
                                    artifact_binding=meta)


def _terminal_absent(fields, meta, *, capacity=False, runtime=False):
    return route_authority._replacement_terminal_absent(fields, meta, capacity=capacity, runtime=runtime)


def _frame_rule_top(jobs, meta):
    """Did the frame rule itself assign this leg's `top`, and did the leg run at it?

    A `top` the person chose (a pin carrying a model or effort, or a per-node explicit profile) is
    theirs and is never lowered automatically; a pin naming only a harness chooses no profile.
    Anything unreadable answers no, which leaves the ordinary needs-attention in place."""
    if (meta.get('worker_type') != 'frame' or meta.get('dispatch_depth') != '1'
            or meta.get('model_profile') != 'top' or meta.get('replacement_original_attempt_id')
            or not meta.get('route_file') or not meta.get('route_node')):
        return False
    try:
        route = _read(Path(meta['route_file']))
    except DC.DispatchContractError:
        return False
    if not route or route.get('route_id') != meta.get('route_id'):
        return False
    node = next((n for n in route.get('nodes') or [] if isinstance(n, dict) and n.get('id') == meta['route_node']), None)
    if not node or node.get('model_profile') != 'top' or node.get('worker_type') != 'frame':
        return False
    if (route.get('explicit_profiles') or {}).get(meta['route_node']):
        return False
    pins = route_authority.route_in_force(route).get('selection_pins') or {}
    pin = pins.get(route_authority.pin_target('frame')) or {}
    return not (pin.get('model') or pin.get('effort'))


def _frame_model_pinned(meta):
    """Did the frame leg's route parent pin a model? Its relaunch runs that model, never a lower one."""
    try:
        route = _read(Path(meta['route_file'])) or {}
    except (KeyError, DC.DispatchContractError):
        return False
    return route.get('route_id') == meta.get('route_id') and bool(route_authority.selection_pin_rows(route).get('frame', {}).get('model'))


def _frame_pair_rotation_verified(jobs, meta):
    """Verify the exact launch input and sibling behind a rotated alternative."""
    if (meta.get('worker_type') != 'frame' or meta.get('dispatch_depth') != '1'
            or meta.get('route_node') != 'frame-alternative'
            or meta.get('model_diversity') != 'rotated'
            or not meta.get('route_file') or not meta.get('attempt_id')
            or not meta.get('harness') or not meta.get('model_profile')):
        return False
    try:
        route = _read(Path(meta['route_file']))
        if not route or route.get('route_id') != meta.get('route_id') or route.get('route_hash') != meta.get('route_hash'):
            return False
        node = next((n for n in route.get('nodes', [])
                     if isinstance(n, dict) and n.get('id') == 'frame-alternative'), None)
        if not node or node.get('worker_type') != 'frame':
            return False
        pins = route_authority.selection_pin_rows(route)
        frame_pin = pins.get('frame') or {}
        if frame_pin.get('model'):
            return False
        source = launch_input(jobs, meta['attempt_id'], meta)
        argv = source.get('argv')
        if not isinstance(argv, list):
            return False
        hint = None
        for index, value in enumerate(argv[:-1]):
            if value == '--pair-model-profile':
                hint = argv[index + 1]
                break
            if value.startswith('--pair-model-profile='):
                hint = value.split('=', 1)[1]
                break
        if not hint:
            return False
        siblings = []
        for fields, row in _rows(Path(jobs).read_text().splitlines()).values():
            if (row.get('route_id') == meta.get('route_id')
                    and row.get('route_hash') == meta.get('route_hash')
                    and row.get('route_node') == 'frame'
                    and row.get('worker_type') == 'frame'
                    and row.get('harness') == meta.get('harness') and row.get('model')):
                siblings.append(row)
        if len(siblings) != 1:
            return False
        from model_config import resolve_config
        from model_profile import pair_model_rotation
        config, _ = resolve_config(meta['harness'], source_root=ROOT)
        candidate = pair_model_rotation(
            meta['harness'], config, str(node.get('model_profile')), str(siblings[0]['model']))
        return bool(candidate and candidate['profile'] == hint == meta.get('model_profile'))
    except (DispatchContractError, OSError, ValueError, KeyError, TypeError):
        return False


def _same_role_successful_frame_peer_harness(jobs, meta, *, lines=None):
    """Return an exact successful peer's harness when the same sealed persona permits reuse."""
    if (meta.get('worker_type') != 'frame' or meta.get('dispatch_depth') != '1'
            or meta.get('route_node') not in {'frame', 'frame-alternative'}
            or not meta.get('attempt_id') or not meta.get('route_file')
            or not meta.get('route_id') or not meta.get('route_hash')
            or not meta.get('model_role') or not meta.get('model_profile')
            or not meta.get('harness')):
        return None
    try:
        route = _read(Path(meta['route_file']))
        if (not route or route.get('route_id') != meta.get('route_id')
                or route.get('route_hash') != meta.get('route_hash')):
            return None
        nodes = {node.get('id'): node for node in route.get('nodes', [])
                 if isinstance(node, dict) and node.get('id') in {'frame', 'frame-alternative'}}
        source_node = nodes.get(meta['route_node'])
        peer_id = 'frame-alternative' if meta['route_node'] == 'frame' else 'frame'
        peer_node = nodes.get(peer_id)
        if (not source_node or not peer_node or source_node.get('worker_type') != 'frame'
                or peer_node.get('worker_type') != 'frame'
                or source_node.get('role') != meta.get('model_role')
                or source_node.get('model_profile') != meta.get('model_profile')
                or peer_node.get('role') != meta.get('model_role')
                or peer_node.get('model_profile') != meta.get('model_profile')):
            return None
        in_force = route_authority.route_in_force(route)
        pins = route_authority.selection_pin_rows(in_force)
        pin = pins.get(route_authority.pin_target('frame')) or {}
        # A concrete model/effort is an exact user choice. A harness-only pin
        # may use the peer only when it names that peer's harness.
        if pin.get('model') or pin.get('effort'):
            return None
        supported = route_authority.depth1_supported_harnesses(route, worker_type='frame')
        current_lines = Path(jobs).read_text().splitlines() if lines is None else lines
        rows = _rows(current_lines)
        source_row = rows.get(meta['attempt_id'])
        peer_rows = [(fields, row) for fields, row in rows.values()
                     if row.get('route_id') == meta.get('route_id')
                     and row.get('route_hash') == meta.get('route_hash')
                     and row.get('route_node') == peer_id
                     and row.get('worker_type') == 'frame']
        if (source_row is None or source_row[1] != dict(meta)
                or source_row[0][1] != 'done' or len(peer_rows) != 1):
            return None
        peer_fields, peer = peer_rows[0]
        peer_harness = peer.get('harness')
        policy = peer_node.get('harness_policy')
        if (peer_fields[1] != 'done' or peer.get('note') != 'completed-marker'
                or not DC.verdict_pass(peer)
                or not peer_harness or peer_harness not in supported
                or (pin.get('harness') and pin.get('harness') != peer_harness)
                or isinstance(policy, dict) and peer_harness not in {
                    harness for band in ('primary', 'relief', 'last_resort')
                    for harness in (policy.get(band) or [])}
                or peer_harness == meta.get('harness')
                or peer.get('model_role') != meta.get('model_role')
                or peer.get('model_profile') != meta.get('model_profile')):
            return None
        return peer_harness
    except (DC.DispatchContractError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def created_as(jobs, meta):
    """The death kind of the claim that created this replacement row, or ''."""
    family = meta.get('replacement_family_id')
    if not family or not meta.get('replacement_original_attempt_id') or jobs is None:
        return ''   # a source row's own family fields describe the claim it started, not how it was created
    record = _read(_record_path(jobs, family))
    return str(((record or {}).get('proof') or {}).get('death_kind') or '')


def observed_retry_spent(jobs, meta, *, lines=None):
    """Count the observation across replacements since the last answer or gate release."""
    rows, seen = None, set()
    while True:
        kind = created_as(jobs, meta)
        if kind == OBSERVED:
            return True
        if kind in {CORRECTED, 'parked'} or not (prior := meta.get('replacement_original_attempt_id')):
            return False
        if not kind or prior in seen:
            return True  # a missing claim or cycle cannot renew the allowance
        if rows is None:
            rows = registry_rows(jobs) if lines is None else _rows(lines)
        if prior not in rows:
            return True
        seen.add(prior)
        meta = rows[prior][1]


def death_kind(fields, meta, *, jobs=None, lines=None):
    return route_authority._replacement_kind(fields[1], meta, jobs=jobs, lines=lines)


def death_proof(fields, meta, *, jobs=None, lines=None, unchanged_failure=None):
    """No broad dead-* permission; a semantic result still owns settlement."""
    kind = death_kind(fields, meta, jobs=jobs, lines=lines)
    if unchanged_failure:
        if kind is not None:
            raise DC.DispatchContractError('replacement-observation-changed')
        kind = OBSERVED
    from route_parent_close import owner_continuation_processes
    proof, preserved = owner_continuation_processes(meta, jobs)
    decision = route_authority.decide_continuation(action="replacement", jobs=jobs,
        status=fields[1], metadata=meta,
        facts={"process": proof, "death_kind": kind, "fields": fields, "terminal_conflict": DC.terminal_conflict_pending(meta)})
    if not decision.allowed and decision.reason.startswith("replacement-process-"):
        raise _process_error(proof, meta)
    route_authority.require_continuation(decision)
    result = {'state': proof.state, 'reason': proof.reason, 'death_kind': kind,
              'note': meta.get('note', ''), 'cleanup_receipt_digest': meta.get('cleanup_receipt_digest', ''),
              'cancellation_receipt_digest': meta.get('cancellation_receipt_digest', '')}
    if preserved:
        result['preserved_resources'] = preserved
    if kind == 'parked':
        parked = owner_parked_gate(jobs, meta.get('attempt_id'), lines=lines)
        if not parked:
            raise DC.DispatchContractError('replacement-not-silent-death')
        result.update({'parked_gate': parked['gate'], 'gate_epoch': parked['epoch']})
    if kind == CORRECTED:
        # The answers the continuation receives are pinned here, by id and digest.
        result['corrections'] = [{'id': item['id'], 'digest': item['digest']}
                                 for item in _retained_corrections(jobs, meta.get('attempt_id'))]
        handoff = _blocked_handoff(fields, meta)
        if handoff:
            result['handoff'] = handoff
        if route_authority.runtime_owner_can_resume(fields[1], meta):
            result['source_result'] = 'EXITED'
        elif route_authority.owner_result_format_only_end(fields[1], meta):
            result['source_result'] = 'CONTRACT'
    elif kind == UNIT_CORRECTED:
        marker = _read(DC._route_module().completion_dir(meta['route_id'], jobs=Path(jobs)) / 'unit.json')
        if (marker and marker.get('route_hash') == meta['route_hash']
                and marker.get('attempt_id') == meta['attempt_id']):
            raise DC.DispatchContractError('replacement-result-settlement-required')
        request = pending_unit_correction(jobs, meta, lines=lines)
        if request is None:
            raise DC.DispatchContractError('replacement-task-mismatch')
        result['unit_correction'] = {key: request[key] for key in ('id', 'digest')}
    elif kind == OBSERVED:
        # Observations only: the original result and where its report or log is. No person answered,
        # so nothing is written to the owner input store and no correction is carried.
        failure = unchanged_failure or (unchanged_failure_claim(jobs, meta) or {}).get('proof')
        if failure:
            result.update({key: failure[key] for key in ('source_result', 'launch_clean_head', 'handoff')})
        else:
            result['source_result'] = ('INCOMPLETE' if DC.verdict_pass(meta)
                                       else 'CONTRACT' if route_authority.owner_result_format_only_end(fields[1], meta)
                                       else 'BLOCKED')
            handoff = _blocked_handoff(fields, meta)
            if handoff:
                result['handoff'] = handoff
            else:
                result['log_file'] = meta.get('log_file', '')
    elif kind == 'unlaunched' and jobs is not None:
        carried = _unstarted_replacement_claim(jobs, meta.get('attempt_id'))
        carried_proof = (carried or {}).get('proof') or {}
        if carried and (carried_proof.get('death_kind') == CORRECTED or carried_proof.get('parked_gate')):
            source_lines = Path(jobs).read_text().splitlines() if lines is None else lines
            validate_claim_source(jobs, source_lines, carried)
        if carried and carried_proof.get('death_kind') == CORRECTED:
            source_attempt = carried['original_attempt_id']
            _correction_context(jobs, source_attempt, carried_proof)
            result['carried_continuation'] = {
                'attempt_id': source_attempt,
                'family_id': carried['family_id'],
                'claim_digest': _digest(carried),
                'corrections': [
                    {'id': item['id'], 'digest': item['digest']}
                    for item in _retained_corrections(jobs, source_attempt)
                ],
            }
    return result


def _retained_corrections(jobs, aid):
    from dispatch_owner_input import retained
    return retained(Path(jobs), aid) if jobs is not None and aid else []


def parent_corrected(jobs, review, owner=None):
    """Whether a correction the route's parent session sent after this review started has restarted
    the review's owner, up to `owner` (default: the last owner that launched).

    Read from the launched replacement lineage, the claim that created each owner and the correction
    that claim pinned. The owner's own restart, an automatic retry, a capacity or human-gate
    continuation and the runtime's own notice are not one; evidence that cannot be read proves none."""
    from dispatch_owner_input import _path, correction_receipt
    first, seen = review.get('parent_attempt_id'), set()
    try:
        rows = registry_rows(jobs)
        since = _instant(rows[review['attempt_id']][0][0]).timestamp()
        aid = owner or next(iter(effective_attempts(jobs, {first})[0]))
        while aid != first and aid not in seen:
            seen.add(aid)
            meta = rows[aid][1]
            family = meta['replacement_family_id']
            record = _check_record(_read(_record_path(jobs, family)), family, meta)
            aid = record['original_attempt_id']
            pinned = {(item['id'], item['digest']) for item in record['proof'].get('corrections') or []}
            if any((item['id'], item['digest']) in pinned and item.get('from_route_parent') is True
                   and item['events'][0]['time'] > since
                   for item in correction_receipt(_path(jobs, aid)).get('requests', [])):
                return True
    except (DC.DispatchContractError, OSError, ValueError, KeyError, TypeError, IndexError):
        return False
    return False


def _blocked_handoff(fields, meta):
    """The report a BLOCKED owner named in its own terminal result, or None."""
    try:
        from codex_dispatch_terminal import inspect_terminal_attempt
        result = inspect_terminal_attempt(meta.get('log_file'), worktree=fields[3],
                                          artifact_root_metadata=meta.get('artifact_root'),
                                          worker_type='owner', artifact_binding=meta)
        return _handoff_path(result)
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


def _handoff_path(result):
    import base64
    if result.get('artifact_state') == 'readable' and (encoded := result.get('artifact_path_b64')):
        return base64.urlsafe_b64decode(str(encoded) + '=' * (-len(str(encoded)) % 4)).decode()
    return None


def _process_error(proof, meta, attempt_id=None):
    """`replacement-process-<state>`; a live one says what is still alive."""
    blocker = getattr(proof, 'blocker', '')   # display only: the unreadable process the wait is on
    error = DC.DispatchContractError('replacement-process-'+proof.state,
                                     f"{proof.reason}:{blocker}" if blocker else proof.reason)
    error.next_action = 'same-command'
    error.retry_when = ('Once the exact owner and its unregistered children are seen to have exited '
                        '(registered resource runs may keep running).')
    if proof.state == 'live':
        reason = str(proof.reason)
        kind = ('tagged-descendant' if 'descendant' in reason
                else 'pgid' if 'group' in reason or 'pgid' in reason else 'pid')
        pid = getattr(proof, 'pid', None)
        error.live = {'live_attempt_id': attempt_id or meta.get('attempt_id', ''), 'live_kind': kind,
                      'live_pids': ([f"{pid}:{meta['pid_start']}" if pid and str(pid) == meta.get('pid')
                                     and meta.get('pid_start') else str(pid)] if pid else [])[:8]}
    return error


def _owned_children(rows, owner):
    owned = {owner}
    changed = True
    while changed:
        changed = False
        for aid, (_, meta) in rows.items():
            if meta.get('parent_attempt_id') in owned and aid not in owned:
                owned.add(aid); changed = True
    return sorted(owned-{owner})


def _settle_terminal_cleanup(jobs, rows, aid, source):
    """Let `start` finish a cleanup receipt the runtime could already prove.

    The same signal-free, compare-and-set authority the join and reconcile use.
    A live process, an open row or an unproven cleanup is left untouched; the lock-held
    `death_proof` and `_children_quiescent` still make the only decision. One exception:
    an open child whose death the process proof already shows (for example a host
    reboot) is closed first through the same exact-dead reconcile a hand run uses, so
    that check can pass; anything the proof cannot show stays for it to refuse.
    """
    targets = [aid] + (_owned_children(rows, aid) if source.get('worker_type') == 'owner' else [])
    for target in targets:
        fields, meta = rows[target]
        if fields[1] in {'open', 'running'}:
            # The source attempt itself is judged by the death proof; only its
            # proven-dead open children are closed here.
            if target == aid:
                continue
            if DC.attempt_process_quiescence(meta).state != 'quiescent':
                continue
            fresh = _rows(Path(jobs).read_text(encoding='utf-8').splitlines()).get(target)
            if not fresh or fresh[0][1] not in {'open', 'running'}:
                continue
            try:
                import dispatch_completion_join as JOIN
                settled = JOIN.reconcile_exact_dead_attempt(
                    Path(jobs), JOIN.exact_attempt_row(Path(jobs), target))
            except (OSError, ValueError, TypeError, RuntimeError):
                continue
            if settled.get('closed'):
                DC.resolve_attempt_cleanup(jobs, target, apply=True)
            continue
        if fields[1] not in {'done', 'cancelled', 'killed'}:
            continue
        if DC.attempt_process_quiescence(meta, terminal_receipt=True).state in {'quiescent', 'live'}:
            continue
        DC.resolve_attempt_cleanup(jobs, target, apply=True)


def _children_quiescent(rows, owner):
    unsettled = None
    for aid in _owned_children(rows, owner):
        fields, meta = rows[aid]
        proof = DC.attempt_process_quiescence(meta, terminal_receipt=fields[1] in {'done','cancelled','killed'})
        if fields[1] in {'open','running'} or proof.state != 'quiescent':
            unsettled = aid
            break
    route_authority.require_continuation(route_authority.decide_continuation(action='replacement-budget',
        status='done', facts={'death_kind': 'claimed', 'child_unsettled': unsettled}))


def _route(jobs, aid, meta):
    from owner_route_binding import resolve_owner_route_lifecycle
    if meta.get('worker_type') == 'owner':
        binding, _ = resolve_owner_route_lifecycle(jobs, owner_attempt_id=aid)
        if binding is None and not meta.get('route_file'):
            raise DC.DispatchContractError('replacement-owner-route-unproven')
        path = Path(binding.route_file if binding else meta['route_file'])
    else:
        path = Path(meta.get('route_file') or '')
    if not path.is_file():
        raise DC.DispatchContractError('replacement-route-unreadable')
    route = _read(path)
    DC._route_module().verify_route(route)
    # The closed route is immutable history, not an executable obligation.
    if path.with_suffix('.outcome.json').exists():
        raise DC.DispatchContractError('replacement-route-closed')
    return path, route


def reopen_unit_recovery(jobs, route, path, aid, closed):
    """Set aside the exact unproven closure of a corrected open turn."""
    from unit_continue import reopen
    if (closed.get('terminal_gate_proven') is not False or closed.get('autoclose') is not None
            or closed.get('inline_finish_id') or closed.get('finish_pending') or closed.get('terminal_commit_id')
            or closed.get('disposition') in {'abandoned', 'operator-decision', 'cancelled'}
            or closed.get('terminal_owner_attempt_id') not in {None, aid}):
        return None
    with _locked(jobs) as lines:
        rows = _rows(lines)
        fields, source = rows[aid]
        if (source.get('route_hash') != route['route_hash'] or source.get('route_id') != route['route_id']
                or Path(source.get('route_file') or '').resolve() != path
                or death_kind(fields, source, jobs=jobs, lines=lines) != UNIT_CORRECTED):
            return None
        _authorized(jobs, rows, source)
        proof = death_proof(fields, source, jobs=jobs, lines=lines)
        _source_fences(jobs, source, route['route_id'], aid)
        _reuse_snapshot(jobs, route, lines, proof=proof)
        return reopen(path, expected=closed)


def restore_unit_recovery(jobs, path, aid, set_aside):
    from unit_continue import restore_closure
    with _locked(jobs) as lines:
        rows = _rows(lines)
        binding = source_binding(jobs, rows[aid][1])
        if not binding or binding[1] not in rows:
            restore_closure(path, set_aside)


def _instant(value):
    moment = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if moment.tzinfo is None:
        raise ValueError('instant-without-timezone')
    return moment


def _source_scope_matches(path, scopes):
    import fnmatch
    from artifact_context import classify_scope
    path = path.replace('\\', '/')
    if any(part in {'.agent_reports', '.claude_reports', '.codex_reports',
                    '.opencode_reports', 'artifacts'} for part in path.split('/')):
        return False
    in_tests = path.startswith('tests/')
    for scope in scopes or ():
        if classify_scope(scope) != 'source':
            continue
        if scope.startswith('tests/'):
            if in_tests and fnmatch.fnmatchcase(path, scope):
                return True
        elif not in_tests:
            # `source/**` and `source-alternative/**` denote source files in
            # the route worktree; they are scope vocabulary, not disk paths.
            return True
    return False


def _git_readonly(worktree, *args, timeout=3):
    import artifact_context
    try:
        return subprocess.run(
            ['git', '-C', str(worktree), *args], capture_output=True,
            env=artifact_context._readonly_git_env(), timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def clean_source_head(worktree, artifact_root):
    """HEAD from the same Git status that found zero source changes, or None."""
    try:
        cwd = Path(worktree).resolve(strict=True)
        artifacts = Path(artifact_root).resolve()
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
    excluded = {'.agent_reports', '.claude_reports', '.codex_reports', '.opencode_reports'}
    if artifacts != cwd and artifacts.is_relative_to(cwd):
        excluded.add(artifacts.relative_to(cwd).as_posix())
    status = _git_readonly(
        cwd, '-c', 'core.fsmonitor=false', 'status', '--porcelain=v2', '--branch', '-z',
        '--no-renames', '--untracked-files=all', '--ignore-submodules=none', '--', '.',
        *(f':(exclude,literal){path}' for path in sorted(excluded)),
    )
    if status is None or status.returncode or status.stderr:
        return None
    records = status.stdout.split(b'\0')
    if records[-1] or any(not row.startswith(b'# ') for row in records[:-1]):
        return None
    match = re.fullmatch(rb'# branch\.oid ([0-9a-f]{40}|[0-9a-f]{64})', records[0])
    if match and b'# branch.head (detached)' not in records:
        return match[1].decode('ascii')
    return None


def commits_after(worktree, launch_head, *, timeout=3):
    """``[(commit, subject)]`` after ``launch_head`` up to HEAD, by read-only Git; None when unobservable.

    The one commit-range observation of a prior attempt: a timed-out stage's
    replacement and a judged stage's next round (``worker_bootstrap.attempt_changes``)
    both read it here.
    """
    result = _git_readonly(worktree, 'log', '--format=%H%x00%s%x1e', f'{launch_head}..HEAD',
                           timeout=timeout)
    if result is None or result.returncode != 0:
        return None
    commits = []
    for record in result.stdout.split(b'\x1e'):
        fields = record.strip(b'\r\n').split(b'\0')
        if len(fields) != 2:
            continue
        commit, subject = fields
        if not re.fullmatch(rb'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})', commit):
            continue
        commits.append((commit.decode('ascii'),
                        subject.decode('utf-8', 'replace').replace('\n', ' ')[:160]))
    return commits


def _stage_progress_block(jobs, aid, fields, meta, lines):
    """Bounded factual observations for a failed stage attempt; never a completion claim."""
    if (meta.get('worker_type') != 'stage'
            or fields[1] not in {'done', 'cancelled', 'killed'}
            or meta.get('note') not in {'dead-timeout', 'dead-no-progress'}):
        return ''
    observations = [f'- prior attempt: {aid}']
    for key in ('note', 'failure_class', 'process_exit', 'exit_code', 'status'):
        if meta.get(key) is not None:
            observations.append(f'- recorded {key}: {str(meta[key])[:240]}')
    start = None
    try:
        start = _instant(fields[0])
    except (ValueError, TypeError, IndexError):
        pass
    end = None
    for key in ('terminal_event_at', 'terminal_receipt_at', 'ended_at', 'completed_at'):
        if meta.get(key):
            try:
                end = _instant(meta[key])
                break
            except (ValueError, TypeError):
                continue
    observed = datetime.now(timezone.utc)
    if end:
        observations.append(f'- recorded terminal time: {end.astimezone(timezone.utc).isoformat()}')
    else:
        observations.append(f'- end unavailable; observed at {observed.isoformat()}')
    if start:
        upper = end or observed
        elapsed = max(0.0, (upper - start).total_seconds())
        label = 'elapsed to recorded terminal time' if end else 'interval since recorded start'
        observations.append(f'- {label}: {elapsed:.1f} seconds')
    else:
        observations.append('- elapsed unavailable: recorded start time is invalid or absent')

    route = None
    route_path = meta.get('route_file')
    try:
        if route_path:
            route = _read(Path(route_path))
        if not isinstance(route, dict):
            raise ValueError('route unavailable')
        DC._route_module().verify_route(route)
    except Exception:
        route = None
    node = next((item for item in (route or {}).get('nodes', [])
                 if item.get('id') == meta.get('route_node')), None)
    worktree = (route or {}).get('cwd')
    scopes = (node or {}).get('write_scope') or []
    unversioned = bool(route and route.get('source_commit') == 'unversioned')
    head = None
    if unversioned:
        observations.append('- git 아닌 폴더 — 커밋·미커밋 관찰 해당 없음')
    elif worktree:
        result = _git_readonly(worktree, 'rev-parse', 'HEAD')
        if result is not None and result.returncode == 0:
            head = result.stdout.decode('ascii', 'replace').strip()
            observations.append(f'- current worktree HEAD: {head or "(empty response)"}')
        else:
            observations.append('- current worktree HEAD unavailable (Git observation failed)')
    else:
        observations.append('- worktree unavailable from the sealed route')

    launch_head = meta.get('launch_head')
    if unversioned:
        observations.append('- commit range: 해당 없음 (unversioned route)')
    elif not launch_head:
        observations.append('- launch_head unavailable; commit range not observed')
    elif not worktree or not head:
        observations.append(f'- launch_head recorded ({launch_head}); commit range unavailable')
    else:
        commits = commits_after(worktree, launch_head)
        if commits is None:
            observations.append(f'- commit range {launch_head}..HEAD unavailable (Git observation failed)')
        else:
            observations.append(f'- commits after launch_head: {len(commits)} observed')
            for commit, subject in commits[:20]:
                observations.append(f'  - {commit} {subject}')
            if len(commits) > 20:
                observations.append(f'  - truncated; {len(commits) - 20} more commit(s)')

    if worktree and not unversioned:
        result = _git_readonly(worktree, 'status', '--porcelain=v1', '-z',
                               '--untracked-files=all')
        if result is None or result.returncode != 0:
            observations.append('- scoped uncommitted paths unavailable (Git status failed)')
        else:
            records = [item for item in result.stdout.split(b'\0') if item]
            paths = []
            index = 0
            while index < len(records):
                entry = records[index]
                index += 1
                status = entry[:2].decode('ascii', 'replace')
                path = entry[3:].decode('utf-8', 'replace')
                candidates = [path]
                if 'R' in status or 'C' in status:
                    if index < len(records):
                        candidates.append(records[index].decode('utf-8', 'replace'))
                        index += 1
                for candidate in candidates:
                    if _source_scope_matches(candidate, scopes):
                        paths.append((status, candidate))
            paths.sort(key=lambda item: item[1])
            observations.append(f'- scoped uncommitted paths: {len(paths)} observed')
            for status, path in paths[:40]:
                observations.append(f'  - {status} {path}')
            if len(paths) > 40:
                observations.append(f'  - truncated; {len(paths) - 40} more path(s)')
    elif unversioned:
        observations.append('- scoped uncommitted paths: 해당 없음 (unversioned route)')

    try:
        import artifact_context
        context = artifact_context.resolve_context(
            environ={}, route=route, node_id=meta.get('route_node'),
            explicit={'artifact_root': (route or {}).get('artifact_root')},
        ) if route else None
        output = context.output_dir if context else None
        if output is None:
            observations.append('- cycle outputs unavailable (no bound canonical cycle output)')
        elif output.is_symlink():
            observations.append('- cycle outputs unavailable (canonical output path is a symlink)')
        elif not start:
            observations.append('- cycle outputs unavailable (attempt start time unavailable)')
        else:
            declarations = [value for value in [*(node or {}).get('outputs', ()), *scopes]
                            if artifact_context.classify_scope(value) == 'artifact'
                            and not artifact_context.is_semantic_output(value)]
            changed = []
            seen = 0
            truncated_scan = False
            for base, dirs, files in os.walk(output, followlinks=False):
                dirs[:] = sorted(name for name in dirs
                                 if not (Path(base) / name).is_symlink())
                for name in sorted(files):
                    path = Path(base) / name
                    seen += 1
                    if seen > 5000:
                        truncated_scan = True
                        break
                    if path.is_symlink():
                        continue
                    relative = path.relative_to(output).as_posix()
                    if not artifact_context.scope_matches(relative, declarations):
                        continue
                    try:
                        mtime = datetime.fromtimestamp(path.stat(follow_symlinks=False).st_mtime,
                                                       timezone.utc)
                    except OSError:
                        continue
                    if start <= mtime <= (end or observed):
                        changed.append((mtime.isoformat(), relative))
                if truncated_scan:
                    break
            changed.sort(key=lambda item: (item[0], item[1]))
            observations.append(f'- scoped cycle output paths changed in observed interval: {len(changed)}')
            for timestamp, relative in changed[:40]:
                observations.append(f'  - {timestamp} {relative}')
            if len(changed) > 40:
                observations.append(f'  - truncated; {len(changed) - 40} more path(s)')
            if truncated_scan:
                observations.append('- cycle scan incomplete after 5000 files')
            if not end:
                observations.append('- mtime upper bound is observation time; mtime is not authorship proof and cannot show deleted or timestamp-preserved changes')
    except Exception as exc:
        observations.append(f'- cycle output observation unavailable: {type(exc).__name__}')
    observations.extend([
        '- These are observations only; commits are not a test/pass/completion or authorship claim.',
        '- Empty observations describe only the current readable state; unavailable observations are stated separately.',
    ])
    return '\n\n## Observed prior-attempt progress\n' + '\n'.join(observations) + '\n'


def owner_parked_gate(jobs, aid, *, lines=None):
    """Read-only: the human gate a BLOCKED owner is resting at, or None.

    A typed BLOCKED owner handoff is a pause, not a failure, when this owner raised
    a human gate after it started and the nodes the gate holds back have not begun.
    So is a PASS owner whose gate still holds the operation it executed itself (refine's
    `transaction` behind `preview-disposition`): its result is a proposal until the person
    answers. That recognition only describes the wait; a passed owner is never replaced.
    Never raises; every unproven condition answers None.
    """
    try:
        rows = _rows(lines if lines is not None else registry_file_lines(jobs, errors="strict"))
        fields, meta = rows[aid]
        blocked = meta.get('note') == 'dead-worker-blocked'
        proposal = (not blocked and DC.verdict_pass(meta) and meta.get('workflow_completion') == 'runtime-v1')
        if (fields[1] != 'done' or meta.get('worker_type') != 'owner'
                or not (blocked or proposal) or DC.terminal_conflict_pending(meta)):
            return None
        path, route = _route(jobs, aid, meta)
        import workflow_state as WS
        ledger = WS.WorkflowLedger(route['route_id'], route['route_hash'], jobs=jobs)
        entries = ledger.journal()
        started = _instant(fields[0])
        chosen = None
        for gate in sorted({b['gate'] for b in route.get('human_gate_bindings', [])}):
            raisers = [n for n in route['nodes'] if WS.node_raises_human_gate(n, gate)]
            if not raisers or any(n.get('worker_type') == 'frame' for n in raisers):
                continue
            res = WS.human_gate_resolution(entries, gate)
            if res['status'] == 'not-raised':
                continue
            try:
                raised = _instant(res['raised_at'])
            except (ValueError, TypeError):
                continue
            if raised <= started:
                continue
            if chosen is None or raised > chosen[0]:
                chosen = (raised, gate, res, raisers)
        if chosen is None:
            return None
        _, gate, res, raisers = chosen
        gated = sorted({s for n in raisers for s in WS.route_successors(route, str(n['id']))})
        if proposal and not any(DC._route_module().owner_executed_terminal(n) for n in route['nodes']
                                if n.get('id') in gated):
            return None
        inline = [str(n['id']) for n in raisers if gate in n.get('inline_human_gates', [])]
        completion = DC.dispatch_state_root(jobs)/'completion'/route['route_id']
        if any((completion/(node+'.json')).exists() for node in gated+inline):
            return None
        if any(node in ledger._rebuild(entries)['nodes'] for node in gated):
            return None
        for _, (_, other) in rows.items():
            if (other.get('route_id') == route['route_id'] and other.get('route_node') in gated
                    and other.get('worker_type') != 'owner'):
                return None
        return {'gate': gate, 'status': res['status'], 'epoch': res['epoch'],
                'raised_at': res['raised_at'], 'artifact': res.get('artifact'),
                'route_file': str(path), 'route_id': route['route_id'],
                'route_hash': route['route_hash'], 'gated_nodes': gated}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _logical_key(route, meta):
    # Sealed continuation lineage carries its original route through generations.
    from route_lineage import verified_route_lineage
    lineage = verified_route_lineage(route)
    origin = lineage[-1]['route_id']
    node = '__owner__' if meta.get('worker_type') == 'owner' else meta.get('route_node')
    if not origin or not node:
        raise DC.DispatchContractError('replacement-logical-node-unproven')
    return {'root_route_id': origin, 'node': node}


def _record_path(jobs, family):
    if not re.fullmatch(r'[0-9a-f]{64}', family):
        raise DC.DispatchContractError('replacement-family-invalid')
    return _directory(jobs)/'claims'/(family+'.json')


def source_reservation(jobs, aid):
    """The first durable write consumes the budget even before row annotation."""
    index = _read(_directory(jobs)/'by-source'/(_id(aid)+'.json'))
    if index is not None and (index.get('schema') != SCHEMA
            or index.get('original_attempt_id') != aid
            or not re.fullmatch(r'[0-9a-f]{64}', index.get('family_id', ''))):
        raise DC.DispatchContractError('replacement-claim-invalid')
    return index


def _reserve_source(jobs, aid, family):
    _once(_directory(jobs)/'by-source'/(_id(aid)+'.json'),
          {'schema': SCHEMA, 'original_attempt_id': aid, 'family_id': family})


def source_binding(jobs, meta):
    """(family_id, replacement_attempt_id, claim_digest) of the claim this row is the source of.

    A replacement row's own family fields describe how it was created, so when such a
    row becomes a source again the by-source index and claim record are the evidence.
    """
    if not meta.get('replacement_original_attempt_id'):
        family = meta.get('replacement_family_id')
        return (family, meta.get('replacement_attempt_id', ''),
                meta.get('replacement_claim_digest', '')) if family else None
    index = source_reservation(jobs, _id(meta.get('attempt_id')))
    if not index:
        return None
    record = _read(_record_path(jobs, index['family_id']))
    if record is None:
        return index['family_id'], '', ''
    return index['family_id'], record.get('replacement_attempt_id', ''), _digest(record)


def _is_capacity_record(record):
    return 'after_capacity' in ((record or {}).get('logical_node') or {})


def _transition_of(record):
    """The one profile transition a claim may carry, or None. A claim that says more or less than the
    frame rule is refused: the value is also what lets a launch run below its sealed profile."""
    kind = (record.get('proof') or {}).get('death_kind')
    transition = record.get('profile_transition')
    if transition is None:
        if kind == FRAME_CAPACITY:
            raise DC.DispatchContractError('replacement-profile-transition-invalid')
        return None
    if transition != FRAME_TRANSITION or kind != FRAME_CAPACITY or _is_capacity_record(record):
        raise DC.DispatchContractError('replacement-profile-transition-invalid')
    return dict(transition)


def read_profile_transition(jobs, *, route, node, attempt_id, lines=None):
    """The verified frame-rule `top`->`deep` transition this attempt is the replacement for, or None.

    The one reader every seam that lets a launch run below its node's sealed profile asks. It finds the
    claim through the source row's own binding, then runs the admission-time source proof
    (`validate_claim_source`), so a claim only counts while its source still is a proven capacity death
    on this exact route, node and claim. No claim means None and the sealed profile stays the only one
    allowed; a malformed claim raises. Nothing is written."""
    lines = Path(jobs).read_text().splitlines() if lines is None else lines
    sources = [(fields, meta) for fields, meta in _rows(lines).values()
               if meta.get('replacement_attempt_id') == attempt_id]
    if len(sources) != 1:
        return None
    _, source = sources[0]
    binding = source_binding(jobs, source)
    if not binding or not binding[0]:
        return None
    record = _check_record(_read(_record_path(jobs, binding[0])), binding[0],
                           {'replacement_claim_digest': binding[2] or None})
    transition = _transition_of(record)
    if transition is None:
        return None
    if (record['replacement_attempt_id'] != attempt_id
            or (record.get('logical_node') or {}).get('node') != node
            or (route or {}).get('route_id') != record['route_id']
            or (route or {}).get('route_hash') != record['route_hash']):
        raise DC.DispatchContractError('replacement-profile-transition-mismatch')
    validate_claim_source(jobs, lines, record)
    return transition


def _replacement_in_flight(jobs, rows, source):
    """Has this source's replacement already launched and is it still running or done well?"""
    binding = source_binding(jobs, source)
    row = rows.get(binding[1]) if binding and binding[1] else None
    if not row or row[1].get('launch_claimed') != '1':
        return False
    return row[0][1] in {'open','running'} or DC.verdict_pass(row[1])


def _in_capacity_family(jobs, meta):
    """Is this replacement row the launch of a capacity family (a pause, not a budget)?"""
    family = meta.get('replacement_family_id')
    return bool(family and meta.get('replacement_original_attempt_id')
                and _is_capacity_record(_read(_record_path(jobs, family))))


def _check_record(record, family, source=None):
    if (not record or record.get('schema') != SCHEMA or record.get('family_id') != family
            or _digest(record.get('logical_node')) != family
            or record.get('replacement_attempt_id') != 'att-'+hashlib.sha256(
                ('replacement:'+family).encode()).hexdigest()[:48]
            or record.get('ordinal') != 1):
        raise DC.DispatchContractError('replacement-lineage-unproven')
    if source and source.get('replacement_claim_digest') not in {None, _digest(record)}:
        raise DC.DispatchContractError('replacement-claim-drift')
    return record


def unit_correction_claim(jobs, target):
    """The correction pinned to this exact replacement row, if any."""
    family = target.get('replacement_family_id')
    prior = target.get('replacement_original_attempt_id')
    if not family or not prior:
        return None
    record = _check_record(_read(_record_path(jobs, family)), family, target)
    if record['proof'].get('death_kind') != UNIT_CORRECTED:
        return None
    if (record['original_attempt_id'] != prior or target.get('automatic_retry_of') != prior
            or target.get('continues_attempt_id') != prior
            or target.get('attempt_id') != record['replacement_attempt_id']
            or target.get('replacement_claim_digest') != _digest(record)
            or any(target.get(key) != record[key] for key in ('route_id', 'route_hash'))):
        raise DC.DispatchContractError('replacement-lineage-unproven', target.get('attempt_id', ''))
    return record


def unit_correction_attempts(jobs, turns):
    """Which kept requests reached the launch fence in a same-turn successor."""
    consumed = {}
    for aid, _, meta in turns:
        if meta.get('launch_started') == '1' and (claim := unit_correction_claim(jobs, meta)):
            ref = claim['proof']['unit_correction']
            consumed[ref['id'], ref['digest']] = aid
    return consumed


def delivered_correction_refs(jobs, attempt, meta):
    """The `[source, id, digest]` corrections a launched replacement's first prompt carried.

    Its sealed launch refs, plus the answers its claim pinned from the replaced owner (their receipt
    keeps them `retained`, so the state alone does not say they reached anyone). Missing or unproven
    evidence, in whatever shape it is damaged, adds nothing."""
    if meta.get('launch_started') != '1':
        return []
    refs = []
    if meta.get('replacement_input_digest'):
        try:
            refs.extend(launch_input(jobs, attempt, meta).get('correction_refs') or [])
        except Exception:  # noqa: BLE001
            pass
    family, prior = meta.get('replacement_family_id', ''), meta.get('replacement_original_attempt_id')
    if prior and re.fullmatch(r'[0-9a-f]{64}', family):
        try:
            from dispatch_owner_input import _path
            claim = _check_record(_read(_record_path(jobs, family)), family, meta)
            if (claim['replacement_attempt_id'], claim.get('original_attempt_id')) == (attempt, prior):
                refs.extend([[str(_path(jobs, prior)), item['id'], item['digest']]
                             for item in claim['proof'].get('corrections') or []])
        except Exception:  # noqa: BLE001
            pass
    return [ref for ref in refs if isinstance(ref, list) and len(ref) == 3
            and all(isinstance(value, str) for value in ref)]


def pending_unit_correction(jobs, source, *, lines=None):
    from unit_continue import entries, pending_requests, route_rows
    route_id, node = source['route_id'], source['route_node']
    requests = entries(jobs, route_id)
    if not requests:
        return None
    turns = (route_rows(jobs, route_id) if lines is None else
             {aid: (fields[1], meta) for aid, (fields, meta) in _rows(lines).items()
              if meta.get('route_id') == route_id})
    return next(iter(pending_requests(jobs, route_id, node, turns, requests=requests)), None)


def _unit_turn_options(jobs, record, source, replay):
    from unit_continue import entries, interrupted_turn_options, _digest as text_digest
    correction = None
    ref = record['proof'].get('unit_correction')
    if record['proof'].get('death_kind') == UNIT_CORRECTED:
        correction = next((item['text'] for item in entries(jobs, record['route_id'])
                           if ref == {'id': item['id'], 'digest': item['digest']}
                           and text_digest(item['text']) == item['digest']), None)
        if correction is None:
            raise DC.DispatchContractError('replacement-task-mismatch')
    return interrupted_turn_options(source, replay['argv'], correction=correction)


def legacy_budget_exhausted(jobs, lines, source, *, route=None):
    """Read SD106 and SD157 consumption from the caller's jobs-lock snapshot.

    SD157 permits its own by-source reservation to resume. The SD106 caller that
    also counted the family reservation itself went with its writer (#1170).
    No registry, route, or index is written and no second jobs lock is taken.
    """
    rows = _rows(lines)
    aid = _id(source.get('attempt_id'))
    references = [(fields, meta) for fields, meta in rows.values()
                  if meta.get('retry_attempt_id') == aid]
    if len(references) > 1:
        raise DC.DispatchContractError('replacement-legacy-budget-ambiguous')
    if references:
        _, prior = references[0]
        if (prior.get('retry_ordinal') != '1' or not prior.get('recovery_id')
                or DC._stable_recovery_attempt_id(prior['recovery_id']) != aid
                or not route_authority.replacement_parent_matches(prior, source, jobs, lineage=True)
                or any(prior.get(key) != source.get(key) for key in
                       ('route_node',
                        'worker_type', 'dispatch_depth'))):
            raise DC.DispatchContractError('replacement-legacy-budget-link-unproven')
        # The current SD104/106 gap executes on the original source route.
        if (prior.get('route_id') and prior.get('route_hash')
                and (prior['route_id'], prior['route_hash'])
                == (source.get('route_id'), source.get('route_hash'))):
            return True

    reference_ids = {meta.get('attempt_id') for _, meta in references}
    candidates = []
    for fields, meta in rows.values():
        other = meta.get('attempt_id')
        same_node = (meta.get('worker_type') == 'owner'
                     if source.get('worker_type') == 'owner'
                     else meta.get('worker_type') != 'owner'
                     and meta.get('route_node') == source.get('route_node'))
        if not same_node and other not in reference_ids and meta.get('automatic_retry_of') != aid:
            continue
        # The original row can be unchanged after an index-first crash.
        # Delay unrelated index errors until the row's lineage is established.
        attention = reservation = None
        index_error = None
        try:
            attention = _read(Path(jobs).parent / 'recovery-attention' /
                              'by-source' / (_id(other) + '.json'))
            if attention is not None and (
                    attention.get('original_attempt_id') != other
                    or not attention.get('recovery_id')):
                raise DC.DispatchContractError('replacement-recovery-attention-invalid')
            reservation = source_reservation(jobs, other)
        except (DC.DispatchContractError, OSError, ValueError, TypeError) as exc:
            index_error = exc
        legacy = (meta.get('retry_ordinal') == '1'
                  or meta.get('recovery_exhausted') == '1'
                  or (meta.get('start_permitted') == '0' and meta.get('recovery_id'))
                  or attention is not None)
        family_hint = (reservation or {}).get('family_id')
        if (family_hint and other != aid
                and _read(_record_path(jobs, family_hint)) is None):
            index_error = DC.DispatchContractError('replacement-claim-pending')
        # SD157's own reservation is a replay, not a second consumption.
        # Its own SD106 exhaustion, however, is always a veto.
        # Automatic transport succession has no cumulative family budget.
        if (legacy or index_error or other in reference_ids
                or meta.get('automatic_retry_of') == aid):
            candidates.append((fields, meta, bool(legacy), index_error))
    if not candidates and not references:
        # Preserve legacy route-less first-claim callers: no consumption
        # evidence means no reason to require a historical route here.
        return False

    from route_lineage import verified_route_lineage

    def historical_route(meta):
        path = meta.get('owner_route_file') or meta.get('route_file')
        if not path:
            return None
        value = _read(Path(path))
        if value is None:
            return None
        expected_id = meta.get('owner_route_id') or meta.get('route_id')
        expected_hash = meta.get('owner_route_hash') or meta.get('route_hash')
        if value.get('route_id') != expected_id or value.get('route_hash') != expected_hash:
            raise DC.DispatchContractError('replacement-legacy-budget-route-unproven')
        verified_route_lineage(value)
        return value

    if route is None:
        route = historical_route(source)
    if route is None:
        # An exact predecessor reference cannot be waved away as unrelated.
        if references or any(meta.get('attempt_id') == aid and (legacy or error)
                             for _, meta, legacy, error in candidates):
            raise DC.DispatchContractError('replacement-legacy-budget-link-unproven')
        return False
    logical = _logical_key(route, source)
    lineage = {r['route_id']: r for r in verified_route_lineage(route)}

    for _, prior, legacy, index_error in candidates:
        other = prior.get('attempt_id')
        prior_id = prior.get('owner_route_id') or prior.get('route_id')
        prior_hash = prior.get('owner_route_hash') or prior.get('route_hash')
        previous = lineage.get(prior_id)
        direct = (previous is not None or other in reference_ids or other == aid
                  or prior.get('automatic_retry_of') == aid)
        if prior.get('automatic_retry_of') == aid and (
                not route_authority.replacement_parent_matches(source, prior, jobs, lineage=True)
                or any(prior.get(key) != source.get(key) for key in
                       ('route_id', 'route_hash', 'route_node', 'worker_type', 'dispatch_depth'))):
            raise DC.DispatchContractError('replacement-legacy-budget-link-unproven')
        try:
            if previous is not None:
                if previous['route_hash'] != prior_hash:
                    raise DC.DispatchContractError('replacement-legacy-budget-route-unproven')
            else:
                # Other streams share both a registry and common node names.
                # Their unavailable/corrupt history does not poison this stream.
                previous = historical_route(prior)
            if previous is None:
                if direct:
                    raise DC.DispatchContractError('replacement-legacy-budget-link-unproven')
                continue
            same_logical = _logical_key(previous, prior) == logical
        except (DC.DispatchContractError, OSError, ValueError, TypeError) as exc:
            if direct:
                raise DC.DispatchContractError('replacement-legacy-budget-link-unproven') from exc
            continue
        if not same_logical:
            if other in reference_ids:
                raise DC.DispatchContractError('replacement-legacy-budget-link-unproven')
            continue
        # From here on the prior row belongs to this exact logical family.
        if index_error:
            raise DC.DispatchContractError('replacement-legacy-budget-link-unproven') from index_error
        if legacy:
            return True
    if references:
        raise DC.DispatchContractError('replacement-legacy-budget-link-unproven')
    return False


def _budget_exhausted(jobs, source, *, lines=None, route=None, capacity=False):
    """`capacity`: the source stopped at a usage limit; only its SD106 signals count."""
    aid = _id(source.get('attempt_id'))
    index = _read(Path(jobs).parent/'recovery-attention/by-source'/(aid+'.json'))
    if index is not None:
        if index.get('original_attempt_id') != aid or not index.get('recovery_id'):
            raise DC.DispatchContractError('replacement-recovery-attention-invalid')
        return True
    if (source.get('retry_ordinal') == '1'
            or source.get('recovery_exhausted') == '1' or source.get('start_permitted') == '0'):
        return True
    recovery = source.get('recovery_id')
    if recovery:
        path = Path(jobs).parent/'recovery-attention'/(hashlib.sha256(recovery.encode()).hexdigest()+'.json')
        record = _read(path)
        if record is not None:
            if record.get('recovery_id') != recovery or record.get('original_attempt_id') != source.get('attempt_id'):
                raise DC.DispatchContractError('replacement-recovery-attention-invalid')
            return True
    if capacity:
        return False
    if lines is None:
        lines = Path(jobs).read_text().splitlines() if Path(jobs).exists() else []
    return legacy_budget_exhausted(jobs, lines, source, route=route)


def refused_candidate(source):
    """The selected harness and model of an observed content refusal."""
    if source.get("note") == "dead-capacity" or source.get("failure_class") == "capacity":
        return None
    if not content_refusal(source.get("provider_failure_kind")):
        return None
    harness = source.get("harness")
    model = source.get("model")
    if model in {None, "", "inherit", "unknown", "-"}:
        model = source.get("resolved_model")
    if harness in {"claude", "codex", "opencode"} and model not in {None, "", "inherit", "unknown", "-"}:
        return harness, model
    return None


def refused_profile_harness(source, profile, *, pin=None, source_root=ROOT):
    """Identify an unchanged pair in the ordinary selector's current profile."""
    pair = refused_candidate(source)
    if pair is None:
        return None
    harness, model = pair
    from model_profile import ModelProfileError, resolve_runtime_profile
    chosen = (pin or {}).get("model") if (pin or {}).get("harness") == harness else None
    if not chosen:
        try:
            chosen = resolve_runtime_profile(harness, profile, source_root=source_root)[0]["model"]
        except ModelProfileError:
            return None
    if chosen in {model, source.get("resolved_model")}:
        return harness
    return None


def replacement_source(jobs, prior, successor):
    """Find the exact claim's predecessor for the ordinary owner selector."""
    if not prior or not successor:
        return {}
    try:
        record, error = registry_view(Path(jobs)).completion_attempt(prior)
    except FileNotFoundError:
        return {}
    if error or record is None or record.status != "done":
        return {}
    source = record.completion_metadata()
    if not refused_candidate(source):
        return {}
    binding = source_binding(jobs, source)
    if not binding or binding[1] != successor:
        return {}
    claim = _read(_record_path(jobs, binding[0])) or {}
    if (claim.get("original_attempt_id") == prior and claim.get("replacement_attempt_id") == successor
            and (claim.get("proof") or {}).get("death_kind") in {"silent", "runtime"}):
        return source
    return {}


PROVIDER_REFUSAL_NO_ALTERNATIVE = "provider-refusal-no-alternative"


def _fixed_provider_refusal(kind, source):
    return (kind in {"silent", "runtime"} and source.get("worker_type") != "owner"
            and refused_candidate(source) is not None)


def _refusal_reselect(jobs, aid, source):
    """A settled no-alternative refusal: the parent's next explicit start may run its exact claim
    again with a new pin or model (the selector still leaves the refused pair out)."""
    attention = _read(_directory(jobs) / "attention/by-source" / (_id(aid) + ".json")) or {}
    return (refused_candidate(source) is not None
            and (attention.get("attention") or {}).get("reason") == PROVIDER_REFUSAL_NO_ALTERNATIVE)


def _provider_refusal_attention(source):
    return {"state": "needs-attention", "reason": PROVIDER_REFUSAL_NO_ALTERNATIVE,
            "source_attempt_id": source["attempt_id"], "node": source.get("route_node") or "__owner__",
            "failure": source["provider_failure_kind"], "detail": SAME_PROVIDER_REFUSAL}


def _same_runtime_end(jobs, rows, source, *, explicit=False):
    """Whether `source` is itself a `runtime` replacement that ended on the same observed columns.

    The columns are the supervisor's recorded observation (`failure_class`, `terminal_event`,
    harness, model profile), never a note or reason name. A repeat means the cause did not
    change, so the default budget stops a further automatic replacement; any changed column
    (another harness, protocol instead of runtime) is a changed cause and replaces once more.
    An explicit `start` keeps the owner runtime death's no-cutoff policy (SD-157).
    """
    prior_id, family = source.get('replacement_original_attempt_id'), source.get('replacement_family_id')
    if not prior_id or not family or prior_id not in rows:
        return False
    if (explicit and source.get('worker_type') == 'owner'
            and source.get('note') in RUNTIME_DEATH_NOTES):
        return False   # an explicit `start` keeps its no-cutoff replacement policy (SD-157)
    if explicit and source.get('capability') == 'unit':
        from dispatch_supervisor_terminal import api_unreachable
        if api_unreachable(source):
            return False   # another outage is not a repeated cause in the unit's own work
    record = _read(_record_path(jobs, family))
    if (record or {}).get('proof', {}).get('death_kind') != 'runtime':
        return False
    prior = rows[prior_id][1]
    failed_pair, prior_pair = refused_candidate(source), refused_candidate(prior)
    if failed_pair or prior_pair:
        # The selector leaves out a refused pair, so a repeated pair cannot stop
        # a refusal chain. A second refusal in a row returns to the parent.
        return bool(failed_pair and prior_pair)
    return all(source.get(key, '') == prior.get(key, '')
               for key in ('failure_class', 'terminal_event', 'harness', 'model_profile'))


def stage_completed_since(jobs, fields, meta):
    """Whether another attempt published this stage's completion after ``meta``'s attempt began.

    A worker stage only: the owner already ran it inline, or a later attempt finished it, so a
    replacement of this dead attempt would only repeat finished work (84b68e). Anything that
    cannot be read answers False and leaves the ordinary decision unchanged.
    """
    node, route_id = meta.get('route_node'), meta.get('route_id')
    if meta.get('worker_type') == 'owner' or not node or not route_id:
        return False
    try:
        marker = _read(DC.resolve_dispatch_state_root(DC.resolve_agent_home(), Path(jobs))
                       / 'completion' / route_id / f'{node}.json')
        return bool(marker and marker.get('route_hash') == meta.get('route_hash')
                    and marker.get('attempt_id') not in {None, '', meta.get('attempt_id')}
                    and _instant(marker.get('completed_at')) > _instant(fields[0]))
    except (DC.DispatchContractError, OSError, ValueError, TypeError, AttributeError):
        return False


# One slot: the rows object the successor sets below were built from (held, so its identity is not
# reused) and the sets. ``registry_rows`` hands out the same rows object for as long as one registry
# generation lasts, so the scan of every row happens once per generation, not once per question.
_SUCCESSOR_SETS = [None, None, 0]


def _successor_sets(rows):
    """``(attempts a plain retry continues, attempts a live replacement row names as its original)``."""
    held = _SUCCESSOR_SETS
    if held[0] is rows and held[2] == len(rows):
        return held[1]
    plain, replaced = set(), set()
    for fields, meta in rows.values():
        if not meta.get('replacement_family_id'):
            for key in ('automatic_retry_of', 'prior_attempt_id'):
                if meta.get(key) is not None:
                    plain.add(meta[key])
        original = meta.get('replacement_original_attempt_id')
        if original is not None:
            try:
                live = fields[1] in {'open', 'running', 'done'}
            except (TypeError, IndexError, KeyError):
                live = False
            if live:
                replaced.add(original)
    held[:] = [rows, (plain, replaced), len(rows)]
    return held[1]


def _plain_retry_successor(rows, aid):
    """Does an ordinary same-node retry, not a replacement claim, already continue this attempt?"""
    return aid in _successor_sets(rows)[0]


def _replacement_row_of(rows, aid):
    """Does a replacement row that is open, running or done name this attempt as its original?"""
    return aid in _successor_sets(rows)[1]


def _no_competing_successor(rows, aid, replacement=None):
    competing = any(other != replacement and (candidate.get('automatic_retry_of') == aid
                    or candidate.get('prior_attempt_id') == aid) for other, (_, candidate) in rows.items())
    route_authority.require_continuation(route_authority.decide_continuation(action='replacement-budget',
        status='done', facts={'death_kind': 'claimed', 'competing_successor': competing}))


def _failed_owner_with_baseline(status, meta):
    return (status == 'done' and readable_result(meta) == 'FAIL'
            and meta.get('registered_worker') == '1' and meta.get('dispatch_depth') == '1'
            and meta.get('worker_type') == 'owner' and meta.get('capability', '').startswith('autopilot-')
            and meta.get('launch_started') == '1' and bool(meta.get('launch_clean_head')))


def _is_unchanged_failure(record):
    proof = (record or {}).get('proof') or {}
    return (isinstance(proof, dict) and proof.get('death_kind') == OBSERVED
            and proof.get('source_result') == 'FAIL')


def unchanged_failure_claim(jobs, source):
    """The existing observed claim for this particular unchanged FAIL, if one was recorded."""
    if (not _failed_owner_with_baseline('done', source)
            or not (binding := source_binding(jobs, source)) or not all(binding)):
        return None
    claim = _claim_for_binding(jobs, source, binding)
    if _is_unchanged_failure(claim) and claim['proof'].get('launch_clean_head') == source['launch_clean_head']:
        return claim
    return None


def _route_unchanged_failure_claim(jobs, rows, route_id, route_hash, *, exclude=None):
    for aid, (_, source) in rows.items():
        if (aid != exclude and (source.get('owner_route_id') or source.get('route_id')) == route_id
                and (source.get('owner_route_hash') or source.get('route_hash')) == route_hash):
            if record := unchanged_failure_claim(jobs, source):
                return record
    return None


def unchanged_failure_continuation(jobs, *, route=None, source_attempt_id=None):
    """Project the single existing claim for status, the completion report and its carrier."""
    try:
        rows = registry_rows(jobs)
        if source_attempt_id:
            if source_attempt_id not in rows:
                return None
            record = unchanged_failure_claim(jobs, rows[source_attempt_id][1])
        elif route and route.get('capability', '').startswith('autopilot-'):
            record = _route_unchanged_failure_claim(jobs, rows, route['route_id'], route['route_hash'])
        else:
            return None
        if not record:
            return None
        prior, successor = record['original_attempt_id'], record['replacement_attempt_id']
        target = rows.get(successor)
        if target and target[1].get('launch_started') == '1':
            _require_replacement_target(jobs, rows[prior][1], target[1], record)
            state = 'started'
        elif (recovery_delivery_state(jobs, prior) == 'accepted'
                and not Path(record['route_file']).with_suffix('.outcome.json').exists()):
            state = 'pending'
        else:
            return None
        return {'source_attempt_id': prior, 'replacement_attempt_id': successor, 'state': state}
    except (DC.DispatchContractError, OSError, ValueError, KeyError, TypeError):
        return None


def release_unchanged_failure(jobs, aid):
    """Settle a continuation whose parent ended, so the FAIL it holds back reaches the parent's supervisor.

    Only the parent may start it, and the supervisor holds no authority over the job."""
    try:
        source = registry_rows(jobs)[aid][1]
        if unchanged_failure_claim(jobs, source) and recovery_delivery_state(jobs, aid) == 'accepted':
            _settle_recovery_attention(jobs, aid, {'reason': 'replacement-parent-ended'})
    except (DC.DispatchContractError, OSError, ValueError, KeyError, TypeError):
        return


def _has_registered_children(rows, aid):
    return any(aid in (meta.get('parent_attempt_id'), meta.get('caller_attempt_id'))
               for _, meta in rows.values())


def _observe_unchanged_failure(jobs, fields, source, rows):
    """Read source and report outside the jobs lock. Unknown keeps the original FAIL delivery."""
    from route_parent_close import linked_resources, row_requested
    aid = source['attempt_id']
    if (row_requested(source, jobs) or _has_registered_children(rows, aid)
            or observed_retry_spent(jobs, source)):
        return None
    path, route = _route(jobs, aid, source)
    if (_route_unchanged_failure_claim(jobs, rows, route['route_id'], route['route_hash'], exclude=aid)
            or clean_source_head(fields[3], source.get('artifact_root')) != source['launch_clean_head']
            or linked_resources(route, path, jobs, {aid})):
        return None
    terminal = terminal_observation(fields, source)
    if terminal.get('state') == 'valid' and terminal.get('verdict') == 'FAIL':
        if report := _handoff_path(terminal):
            return {'source_result': 'FAIL', 'launch_clean_head': source['launch_clean_head'], 'handoff': report}
    return None


def claim(jobs: Path, aid: str, *, resume_capacity=False, failure_observation=None) -> dict:
    """Lock-held death, children and terminal-fence checks precede one claim."""
    aid = _id(aid)
    with _locked(jobs) as lines:
        rows = _rows(lines)
        if aid not in rows:
            raise DC.DispatchContractError('replacement-source-missing', aid)
        fields, meta = rows[aid]
        DC.validate_attempt_metadata(meta)
        binding = source_binding(jobs, meta)
        if not binding and not resume_capacity and meta.get('worker_type') == 'owner':
            carried = _unstarted_replacement_claim(jobs, aid)
            if carried and _identity_refusal_reentry(
                    jobs, lines, carried['original_attempt_id'], carried):
                raise DC.DispatchContractError('replacement-duty-settled')
        if binding:
            old_family, _, claim_digest = binding
            record = _check_record(_read(_record_path(jobs, old_family)), old_family,
                                   {'replacement_claim_digest': claim_digest or None})
            if not record or aid not in {record['original_attempt_id'], record['replacement_attempt_id']}:
                raise DC.DispatchContractError('replacement-lineage-unproven')
            if aid != record['original_attempt_id']:
                raise DC.DispatchContractError('replacement-lineage-unproven')
            _no_competing_successor(rows, aid, record['replacement_attempt_id'])
            return record
        unchanged = None
        if failure_observation:
            from route_parent_close import row_requested
            observed_fields, unchanged = failure_observation
            if (fields != observed_fields or not _failed_owner_with_baseline(fields[1], meta)
                    or unchanged['launch_clean_head'] != meta['launch_clean_head']
                    or row_requested(meta, jobs) or _has_registered_children(rows, aid)
                    or observed_retry_spent(jobs, meta, lines=lines)):
                raise DC.DispatchContractError('replacement-observation-changed')
        proof = death_proof(fields, meta, jobs=jobs, lines=lines, unchanged_failure=unchanged)
        capacity = proof.get('death_kind') in PAUSE_KINDS
        path, route = _route(jobs, aid, meta)
        if unchanged and _route_unchanged_failure_claim(
                jobs, rows, route['route_id'], route['route_hash'], exclude=aid):
            raise DC.DispatchContractError('automatic-replacement-exhausted')
        if proof.get('death_kind') == CORRECTED and route_authority.answerable_owner_end(fields[1], meta) == 'FAIL':
            # The approved fix answers each failed check's last FAIL: one closure-check round each,
            # within the verdict ceiling cap + 1. A check that already used it gets no new round.
            proof['answers'], proof['fallback_nodes'] = route_authority.fix_answers(route, lines, jobs)
            proof['source_result'] = 'FAIL'
        logical = _logical_key(route, meta)
        if capacity:
            # Every usage-limit stop opens its own family without changing old pause keys.
            logical = {**logical, 'after_capacity': aid}
        family = _digest(logical)
        old = _read(_record_path(jobs, family))
        if old and old.get('original_attempt_id') != aid:
            # Retain the old logical-node claim and give the next exact
            # predecessor its own edge. The by-source reservation arbitrates
            # repeated calls and crash recovery without a family count cutoff.
            _check_record(old, family)
            logical = {**logical, 'after_death': aid}
            family = _digest(logical)
            old = _read(_record_path(jobs, family))
        if old:
            _check_record(old, family)
            route_authority.require_continuation(route_authority.decide_continuation(action='replacement-budget',
                facts={'budget_exhausted': old.get('original_attempt_id') != aid}))
            _no_competing_successor(rows, aid, old['replacement_attempt_id'])
            _reserve_source(jobs, aid, family)
            _bind_source(jobs, lines, aid, old)
            return old
        route_authority.require_continuation(route_authority.decide_continuation(route,
            action="replacement", status=fields[1], metadata=meta,
            facts={"death_kind": proof['death_kind'],
                   "budget_exhausted": _budget_exhausted(jobs, meta, lines=lines, route=route, capacity=capacity)
                   or (proof['death_kind'] == 'runtime'
                       and _same_runtime_end(jobs, rows, meta, explicit=resume_capacity))}))
        _no_competing_successor(rows, aid)
        owner = aid if meta.get('worker_type') == 'owner' else meta.get('parent_attempt_id') or aid
        _source_fences(jobs, meta, route['route_id'], aid)
        if meta.get('worker_type') == 'owner':
            _children_quiescent(rows, aid)
        replay = launch_input(jobs, aid, meta)
        replacement = 'att-'+hashlib.sha256(('replacement:'+family).encode()).hexdigest()[:48]
        record = {'schema': SCHEMA, 'family_id': family, 'logical_node': logical,
                  'original_attempt_id': aid, 'replacement_attempt_id': replacement, 'ordinal': 1,
                  'route_file': str(path), 'route_id': route['route_id'], 'route_hash': route['route_hash'],
                  'input_digest': _digest(replay), 'proof': proof, 'proof_digest': _digest(proof),
                  'reuse': _reuse_snapshot(jobs, route, lines, proof=proof)}
        if unchanged and any(gate['status'] == 'blocked' for gate in record['reuse'].get('gates', [])):
            raise DC.DispatchContractError('replacement-human-gate-pending')
        if proof.get('death_kind') == FRAME_CAPACITY:
            record['profile_transition'] = dict(FRAME_TRANSITION)
        moved = route_authority.moved_owner_harness(route, replay.get('harness')) \
            if meta.get('worker_type') == 'owner' else None
        if moved:
            # Historical observation; the ordinary owner selector reads the pin at launch.
            record['harness'] = moved
        access = _access_in_force(jobs, route) if meta.get('worker_type') == 'owner' else None
        if access:
            # The route's parent handed the next owner an access request: the replacement runs with it.
            record['execution_access'] = access
        # Index first: every retry admission sees the consumed budget after a crash.
        _reserve_source(jobs, aid, family)
        _once(_record_path(jobs, family), record)
        _bind_source(jobs, lines, aid, record)
        return record


# Parent proofs whose completion carrier is also a bound replacement controller:
# the Claude rewake hook (`runtime-hook`) and Codex managed completion
# (`native-session`) pass `authority_check` to `advance`. A carrier proven only
# by its environment (`carrier-env`, the OpenCode turn plugin) delivers notices
# but never launches a replacement.
REPLACEMENT_CARRIER_PROOFS = frozenset({'runtime-hook', 'native-session'})


def _parent_carrier_replaces(metadata):
    """Whether the row's declared parent carrier can launch its automatic replacement.

    A carrier no adapter declares (an owner supervisor, a worker parent) keeps the
    reservation, as before; only a declared parent carrier without a controller
    is excluded.
    """
    carrier = metadata.get('parent_completion_delivery')
    if not carrier:
        return True
    try:
        from harness_capabilities import HARNESSES, parent_completion
        declared = [parent_completion(name) for name in HARNESSES]
    except (ImportError, OSError, ValueError, KeyError):
        return True
    for completion in declared:
        if completion.get('carrier') == carrier:
            return completion.get('parent_proof') in REPLACEMENT_CARRIER_PROOFS
    return True


def accept_terminal_delivery_duty(jobs, aid):
    """Publish an eligible automatic recovery claim before its notice is materialized.

    The caller runs after the terminal registry transaction releases its lock.
    Capacity pauses remain user resumed; a resultless death (including an
    answered correction) gets the same exact-edge claim the existing controller
    will later launch or settle. An unchanged FAIL uses an observed claim that
    hands the same start to the parent through the supervision notice.
    """
    jobs = Path(jobs)
    try:
        rows = registry_rows(jobs)
    except (OSError, UnicodeError, DC.DispatchContractError):
        return None
    row = rows.get(aid)
    if row is None:
        return None
    if row[1].get('capability') == 'unit':
        # The existing parent notice carries this pause after the drain proof. It lets
        # every session carrier schedule the ordinary start under the parent's identity.
        if unit_capacity_pause(jobs, aid):
            from dispatch_supervision import UNIT_CAPACITY_PAUSE, materialize
            materialize(jobs, {aid}, reason=UNIT_CAPACITY_PAUSE)
        return None
    fields, source = row
    if source.get('delivery_intent') != '1':
        return None
    if _failed_owner_with_baseline(fields[1], source):
        try:
            from dispatch_completion_join import materialize_backstop_due
            from dispatch_supervision import retain_parent_continuation
            record = unchanged_failure_claim(jobs, source)
            if (not record and materialize_backstop_due(jobs.parent, source['parent_sid'], source['delivery_id'])
                    and (proof := _observe_unchanged_failure(jobs, fields, source, rows))):
                record = claim(jobs, aid, failure_observation=(fields, proof))
            if _is_unchanged_failure(record) and parent_resume_obligation(jobs, aid) is not None:
                if not retain_parent_continuation(jobs, aid, 'no-progress'):
                    _settle_recovery_attention(jobs, aid, {'reason': 'replacement-parent-notice-unavailable'})
            return record
        except (DC.DispatchContractError, OSError, ValueError, KeyError, TypeError):
            return None
    if not _parent_carrier_replaces(source):
        # Nothing bound to this parent would launch the reservation, and it would
        # only defer the notice: the parent gets the death notice and its `start`.
        return None
    try:
        kind = death_kind(fields, source, jobs=jobs)
        if kind is None or kind in PAUSE_KINDS or _fixed_provider_refusal(kind, source):
            return None
        return claim(jobs, aid)
    except DC.DispatchContractError:
        # Ineligible or unproven terminal rows retain their ordinary notice;
        # the controller owns any later recovery attempt.
        return None


def recovery_delivery_state(jobs, aid):
    """Return the existing exact-edge duty state used by terminal delivery.

    ``accepted`` is revocable and never an acknowledgement: the controller may
    still launch or re-enter the same stable claim. ``settled`` requires the
    existing replacement-attention record to name that exact claim. Missing or
    conflicting evidence stays ``unknown`` for the normal recovery path.
    """
    try:
        rows = registry_rows(jobs)
        index = source_reservation(jobs, aid)
        row = rows.get(aid)
        if row is None:
            return 'unknown' if index else 'none'
        _, meta = row
        binding = source_binding(jobs, meta)
        family = (index or {}).get('family_id') or (binding or ('',))[0]
        if not family:
            return 'none'
        record = _check_record(_read(_record_path(jobs, family)), family)
        if record.get('original_attempt_id') != aid:
            return 'unknown'
        saved = _read(_directory(jobs)/'attention/by-source'/(_id(aid)+'.json'))
        if saved is not None:
            proof = saved.get('proof') or {}
            attention = saved.get('attention') or {}
            reason = attention.get('reason')
            if (set(saved) == {'attention', 'proof'}
                    and set(proof) == {'family_id', 'claim_digest'}
                    and proof.get('family_id') == family
                    and proof.get('claim_digest') == _digest(record)
                    and set(attention) == {'source_attempt_id', 'state', 'reason', 'node', 'failure'}
                    and attention.get('source_attempt_id') == aid
                    and attention.get('state') == 'needs-attention'
                    and isinstance(reason, str)
                    and re.fullmatch(r'[a-z0-9][a-z0-9:-]{0,159}', reason)
                    and attention.get('node') == (meta.get('route_node') or '__owner__')
                    and isinstance(attention.get('failure'), str)):
                return 'settled'
            return 'unknown'
        return 'accepted'
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, DC.DispatchContractError):
        return 'unknown'


def _identity_refusal_reentry(jobs, lines, aid, record=None, *, allow_registered=False,
                              allow_launch_claimed=False, owned_launch=None):
    """Whether the same exact replacement duty may be re-entered after an
    identity-only refusal. This proves lineage and source eligibility; it does
    not grant launch authority or replace the current parent check.
    """
    try:
        rows = _rows(lines)
        if aid not in rows or recovery_delivery_state(jobs, aid) != 'settled':
            return False
        fields, source = rows[aid]
        binding = source_binding(jobs, source)
        reservation = source_reservation(jobs, aid)
        family = (reservation or {}).get('family_id') or (binding or ('',))[0]
        if not family or not binding or (reservation or {}).get('family_id') != family:
            return False
        canonical = _read(_record_path(jobs, family))
        if record is not None and record != canonical:
            return False
        record = _check_record(canonical, family)
        digest = _digest(record)
        if (record.get('original_attempt_id') != aid
                or binding != (family, record.get('replacement_attempt_id'), digest)):
            return False
        target = rows.get(record.get('replacement_attempt_id'))
        exact_successor = target is None
        successor_unstarted = target is None
        if target is not None:
            target_fields, target_meta = target
            exact_successor = (
                target_meta.get('attempt_id') == record['replacement_attempt_id']
                and target_meta.get('automatic_retry_of') == aid
                and target_meta.get('replacement_original_attempt_id') == aid
                and target_meta.get('replacement_family_id') == family
                and target_meta.get('replacement_ordinal') == '1'
                and target_meta.get('replacement_claim_digest') == digest
                and route_authority.replacement_parent_matches(source, target_meta, jobs, lineage=True)
                and all(target_meta.get(key) == source.get(key) for key in ('worker_type', 'dispatch_depth'))
            )
            successor_unstarted = exact_successor and (
                never_started(target_fields[1], target_meta)
                or allow_registered and target_fields[1] in {'open', 'running'}
                and target_meta.get('launch_started') != '1'
                and not target_meta.get('pid')
                and (allow_launch_claimed or target_meta.get('launch_claimed') != '1'))
            if owned_launch is not None:
                # This is the same published PID behind the still-closed gate,
                # not eligibility for a second launch of an identified row.
                successor_unstarted = exact_successor and (
                    target_meta == owned_launch and target_fields[1] in {'open', 'running'}
                    and target_meta.get('launch_claimed') == '1'
                    and target_meta.get('launch_started') != '1'
                    and bool(target_meta.get('pid') and target_meta.get('pid_start')))
        if not exact_successor:
            return False
        _no_competing_successor(rows, aid, record['replacement_attempt_id'])
        saved = _read(_directory(jobs) / 'attention/by-source' / (_id(aid) + '.json'))
        attention = (saved or {}).get('attention') or {}
        proof = (saved or {}).get('proof') or {}
        expected_node = source.get('route_node') or '__owner__'
        exact_attention = (
            set(saved or {}) == {'attention', 'proof'}
            and set(proof) == {'family_id', 'claim_digest'}
            and proof.get('family_id') == family
            and proof.get('claim_digest') == digest
            and set(attention) == {'source_attempt_id', 'state', 'reason', 'node', 'failure'}
            and attention.get('source_attempt_id') == aid
            and attention.get('state') == 'needs-attention'
            and attention.get('reason') == 'replacement-parent-identity-unproven'
            and attention.get('node') == expected_node
            and isinstance(attention.get('failure'), str)
        )
        if not exact_attention:
            return False
        source_proof = death_proof(fields, source, jobs=jobs, lines=lines)
        decision = route_authority.decide_continuation(action='identity-refusal-reentry',
            status=fields[1], metadata=source, facts={
                'exact_claim': True,
                'identity_refusal': True,
                'source_replacement_eligible': bool(source_proof.get('death_kind')),
                'successor_unstarted_or_absent': successor_unstarted,
            })
        return decision.allowed
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, DC.DispatchContractError):
        return False


def _settle_recovery_attention(jobs, aid, result):
    """Settle one accepted duty in the existing attention ledger after a known refusal."""
    try:
        jobs = Path(jobs)
        with _locked(jobs) as lines:
            rows = _rows(lines)
            row = rows.get(aid)
            if row is None:
                return
            _, meta = row
            index = source_reservation(jobs, aid)
            binding = source_binding(jobs, meta)
            family = (index or {}).get('family_id') or (binding or ('',))[0]
            if not family:
                return
            record = _check_record(_read(_record_path(jobs, family)), family)
            if record.get('original_attempt_id') != aid:
                return
            target_row = rows.get(record['replacement_attempt_id'])
            if target_row is not None:
                target = target_row[1]
                if (target.get('replacement_claim_digest') != _digest(record)
                        or target.get('replacement_family_id') != family
                        or target.get('automatic_retry_of') != aid
                        or target.get('launch_started') == '1'):
                    return
            reason = result.get('reason') or 'replacement-observation-unavailable'
            if not isinstance(reason, str) or not re.fullmatch(r'[a-z0-9][a-z0-9:-]{0,159}', reason):
                reason = 'replacement-observation-unavailable'
            attention = {
                'source_attempt_id': aid,
                'state': 'needs-attention',
                'reason': reason,
                'node': meta.get('route_node') or '__owner__',
                'failure': meta.get('note') or meta.get('failure_class') or 'terminal-failure',
            }
            proof = {'family_id': family, 'claim_digest': _digest(record)}
            path = _directory(jobs)/'attention/by-source'/(_id(aid)+'.json')
            existing = _read(path)
            candidate = {'attention': attention, 'proof': proof}
            if existing is not None:
                if existing.get('proof') == proof:
                    return
                raise DC.DispatchContractError('replacement-attention-conflict')
            _once(path, candidate)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, DC.DispatchContractError):
        # A failed settlement write leaves the accepted claim visible and retryable.
        return


def _approved_fix_answers(record, jobs, rows=None):
    """Read the FAILs an approved claim already pinned, including owner-closed reviews.

    Older claims omitted those reviews because their completion note masked the FAIL.
    Their exact reuse snapshot still binds the historical marker and verdict; it can
    restore an admissible target without editing the claim or adopting any later failed round.
    """
    proof = record.get('proof') or {}
    answers = list(proof.get('answers') or [])
    reuse = record.get('reuse') or {}
    # A reopened answered verdict keeps the exact pin it had as a completion.
    pins = [*(reuse.get('completed') or []),
            *(row for row in reuse.get('invalidated') or []
              if isinstance(row, dict) and row.get('reopened') == ANSWERED_FAIL_REOPEN)]
    if (proof.get('death_kind') != CORRECTED or proof.get('source_result') != 'FAIL'
            or not pins):
        return answers
    try:
        rows = _rows(Path(jobs).read_text().splitlines()) if rows is None else rows
        source = rows[record['original_attempt_id']][1]
        _, route = _route(jobs, record['original_attempt_id'], source)
        eligible, _ = route_authority.fix_answers(route, ['\t'.join(fields) for fields, _ in rows.values() if fields[1] not in ('open', 'running')], jobs)
    except (OSError, ValueError, KeyError, DC.DispatchContractError):
        # Supplemental historical targets cannot break an existing approved claim.
        return answers
    import review_round_cap
    directory = DC._route_module().completion_dir(record['route_id'], jobs=jobs)
    for pin in pins:
        attempt = pin.get('attempt_id')
        if not attempt or attempt in answers or attempt not in eligible:
            continue
        fields, meta = rows[attempt]
        if (meta.get('route_id') != record['route_id']
                or meta.get('route_hash') != record['route_hash']
                or meta.get('route_node') != pin.get('node')
                or meta.get('worker_type') != 'review'
                or not review_round_cap.last_verdict_blocking([(fields[1], meta)], 'review')):
            continue
        for path in directory.glob(f"{pin['node']}*.json"):
            try:
                marker = _read(path)
            except DC.DispatchContractError:
                continue
            if (marker and _digest(marker) == pin.get('marker_digest')
                    and marker.get('route_id') == record['route_id']
                    and marker.get('route_hash') == record['route_hash']
                    and marker.get('node_id') == pin['node']
                    and marker.get('attempt_id') == attempt
                    and DC.owner_closure_shape(marker) == 'registered-review'):
                answers.append(attempt)
                break
    return answers


def answered_fix_revisions(jobs, route_id):
    """The approved fixes that answer a route's failed checks: one revision-like entry per
    claim that continued a FAIL-ended owner of this route with a person's answer, naming the
    FAIL attempts that claim pinned. Round admission reads them with the node's revisions, so
    each pinned FAIL gets its one closure-check round."""
    try:
        paths = sorted((_directory(jobs)/'claims').glob('*.json'))
    except OSError:
        return []
    found = []
    rows = None
    for path in paths:
        try:
            record = _read(path)
            if record:
                _check_record(record, record.get('family_id'))
        except DC.DispatchContractError:
            continue
        proof = (record or {}).get('proof') or {}
        if (record and record.get('route_id') == route_id and proof.get('death_kind') == CORRECTED
                and proof.get('source_result') == 'FAIL'):
            if rows is None:
                try:
                    rows = _rows(Path(jobs).read_text().splitlines())
                except (OSError, DC.DispatchContractError):
                    rows = {}  # Keep the claim's original answers when enrichment is unavailable.
            answers = _approved_fix_answers(record, jobs, rows)
            if not answers:
                continue
            found.append({'basis': 'user-direction', 'answers': answers,
                          'corrections': [item.get('id') for item in proof.get('corrections') or []],
                          'family_id': record.get('family_id')})
    return found


def _bind_source(jobs, lines, aid, record):
    values = {'replacement_family_id': record['family_id'],
              'replacement_attempt_id': record['replacement_attempt_id'], 'replacement_ordinal': '1',
              'replacement_claim_digest': _digest(record)}
    for i,line in enumerate(lines):
        fields=line.split('\t')
        if len(fields)!=6 or not DC.row_has_attempt(fields[5],aid):
            continue
        meta=DC.parse_registry_metadata(fields[5])
        if meta.get('replacement_original_attempt_id'):
            return  # Its own family fields stay; the by-source index and claim record bind it.
        for key,value in values.items():
            if key in meta and meta[key]!=value:
                raise DC.DispatchContractError('replacement-lineage-conflict')
        fields[5]+=''.join(','+key+'='+value for key,value in values.items() if key not in meta)
        lines[i]='\t'.join(fields)
        DC._atomic_registry_replace(Path(jobs),lines)
        return
    raise DC.DispatchContractError('replacement-source-missing')


def _completion_unobservable(node, retry_when):
    """A completion whose records exist but cannot be read right now: the same command retries it."""
    waiting = DC.DispatchContractError('replacement-completion-unobservable', str(node['id']))
    waiting.next_action = 'same-command'
    waiting.retry_when = retry_when
    return waiting


def _review_input_revision_evidence(node, marker, marker_path):
    """(producer, evidence, author) for a review whose input changed, or Nones.

    The revision targets the producer node named by the review marker's
    provenance; its evidence path comes from the producer's sibling marker
    beside `marker_path`, and its author from the producer's recorded
    evidence-change history when that observer was an attempt id.
    """
    producer = DC.review_input_producer_id(node, marker)
    if producer is None or marker_path is None:
        return producer, None, None
    directory = Path(marker_path).parent
    producer_path = directory / f"{producer}.json"
    evidence = None
    try:
        producer_marker = json.loads(producer_path.read_text(encoding='utf-8'))
        record = producer_marker.get('evidence') if isinstance(producer_marker, dict) else None
        if isinstance(record, dict) and isinstance(record.get('path'), str):
            evidence = record['path']
    except (OSError, ValueError):
        pass
    author = None
    for row in reversed(DC.evidence_change_history(producer_path, producer)):
        observed_by = row.get('observed_by')
        if isinstance(observed_by, str) and re.fullmatch(r"att-[A-Za-z0-9._:-]+", observed_by):
            author = observed_by
            break
    return producer, evidence, author


def _completion_unproven(route, node, marker, currency, marker_path=None):
    """A completed node's evidence judgement blocks reuse; retrying cannot change it.

    Carry the judgement and the existing supported action so the caller does
    not have to rediagnose the marker.
    """
    node_id = str(node['id'])
    error = DC.DispatchContractError('replacement-completion-unproven', node_id)
    evidence = str(((marker or {}).get('evidence') or {}).get('path') or '')
    error.completion = {'completion_node': node_id, 'completion_currency': currency.state,
                        'completion_reason': currency.reason,
                        **({'completion_evidence': evidence} if evidence else {})}
    if currency.state == 'resource-stage-not-current':
        # An unsettled stage is continued and an unreadable one retried before this point; the
        # shared step for the rest never offers `revise`, which refuses such a marker.
        error.next_step = (f"Completed node {node_id} reads {currency.state} ({currency.reason}); "
                           f"{DC.resource_stage_next_action(currency, node_id)}, then resume.")
        return error
    if currency.reason == 'review-input-content-changed':
        # The review's input changed after its PASS: name the producer
        # revision that reopens it instead of a same-start retry.
        producer, producer_evidence, author = _review_input_revision_evidence(
            node, marker, marker_path)
        if producer is None:
            # No confirmed producer (e.g. a review of a sealed plan input):
            # revising the review node itself always refuses, so keep the
            # existing inspect guidance instead of naming that dead path.
            action = '-'
        else:
            action = DC.route_state_next_action(
                currency.reason, producer, route.get('route_id'), producer,
                evidence=producer_evidence, producer=producer, author_attempt_id=author)
    else:
        action = DC.route_state_next_action(currency.reason, node_id, route.get('route_id'), node,
                                            evidence=evidence or None)
    judged = (f"Completed node {node_id} reads {currency.state} ({currency.reason}); "
              "running the same start again cannot change that.")
    if action != '-':
        error.next_step = f"{judged} Run: {action}, then resume."
    else:
        error.next_step = f"{judged} Inspect that node's completion marker and evidence, then resume."
    return error


def _answered_fail_basis(jobs, proof, pinned):
    """The corrected-FAIL proof a continuation answers, with the reuse that pins its markers.

    A FAIL-ended owner answered with an approved fix is the basis. So is a replacement
    that never started (``unlaunched``) whose pinned ``carried_continuation`` names such a
    claim by digest: it takes that continuation's place unchanged. Every other proof, an
    unreadable carried claim or no proof at all returns ``(None, None)``: ordinary reuse.
    """
    proof = proof if isinstance(proof, dict) else {}
    if proof.get('death_kind') == CORRECTED:
        return (proof, pinned) if proof.get('source_result') == 'FAIL' else (None, None)
    carried = proof.get('carried_continuation')
    if proof.get('death_kind') != 'unlaunched' or not isinstance(carried, dict):
        return None, None
    try:
        family = str(carried.get('family_id') or '')
        record = _check_record(_read(_record_path(jobs, family)), family)
    except (OSError, ValueError, KeyError, TypeError, DC.DispatchContractError):
        return None, None
    basis = (record or {}).get('proof') or {}
    if (not record or _digest(record) != carried.get('claim_digest')
            or record.get('original_attempt_id') != carried.get('attempt_id')
            or basis.get('death_kind') != CORRECTED or basis.get('source_result') != 'FAIL'):
        return None, None
    return basis, (pinned if pinned is not None else record.get('reuse') or {})


def _real_path(value):
    value = str(value or '')
    return os.path.realpath(value) if value and os.path.isabs(value) else None


def _reruns_on_its_own_authority(node):
    """Resource runs, human gates and runtime terminals are never reopened as a check."""
    return (node.get('kind') in {'resource-runner', 'human-gate', 'runtime-terminal'}
            or (node.get('continuation') or {}).get('kind') == 'supervised')


def _answered_fail_verdicts(route, markers, basis, reference):
    """The nodes whose completed result is the FAIL an approved fix answers.

    The owner's FAIL handoff is the evidence of one completed node; that node and the
    round-capped checks it directly consumed produced the answered result. The fix
    changes their input, so they rerun as fresh work. Earlier preparation, unrelated
    siblings, resource runs and a completion written after the claim keep ordinary reuse.
    An unmatched handoff keeps ordinary reuse too.
    """
    if not basis:
        return set()
    target = _real_path(basis.get('handoff'))
    if not target:
        return set()
    nodes = {str(node.get('id')): node for node in route.get('nodes', []) if isinstance(node, dict)}
    pins = None
    if reference is not None:
        pins = {str(row.get('node')): row for row in
                [*(reference.get('completed') or []), *(reference.get('invalidated') or [])]
                if isinstance(row, dict)}

    def pinned_marker(node_id):
        marker = markers.get(node_id)
        if not isinstance(marker, dict):
            return False
        if pins is None:
            return True
        pin = pins.get(node_id) or {}
        return (pin.get('marker_digest') == _digest(marker)
                and pin.get('attempt_id', '') == marker.get('attempt_id', ''))

    import review_round_cap
    judged = set()
    for node_id, marker in markers.items():
        evidence = (marker or {}).get('evidence') if isinstance(marker, dict) else None
        node = nodes.get(node_id)
        if (not isinstance(evidence, dict) or _real_path(evidence.get('path')) != target
                or node is None or _reruns_on_its_own_authority(node) or not pinned_marker(node_id)):
            continue
        judged.add(node_id)
        for parent in node.get('depends_on') or ():
            parent_node = nodes.get(str(parent))
            if (parent_node is not None and review_round_cap.is_round_capped_node(parent_node)
                    and not _reruns_on_its_own_authority(parent_node) and pinned_marker(str(parent))):
                judged.add(str(parent))
    return judged


ANSWERED_FAIL_REOPEN = 'corrected-fail-verdict'


def _unsettled_resource_row(row):
    """A reuse row whose marker stood beside a resource stage observed unsettled (`DC.resource_stage_unsettled`)."""
    return DC.resource_stage_unsettled(DC.GateCurrency(str(row.get('currency') or ''),
                                                       str(row.get('currency_reason') or '')))


def _reuse_snapshot(jobs, route, lines, *, proof=None, pinned=None):
    """Pin settled current completions and identify only provenance-proved stale results.

    With a corrected-FAIL ``proof`` the answered verdict is reopened, never reused;
    ``pinned`` (an existing claim's reuse) restricts that to the exact markers it pinned.
    """
    module = DC._route_module()
    directory = module.completion_dir(route['route_id'], jobs=Path(jobs))
    completed = []
    invalidated = {}
    observations = {}
    present = []
    unit = route.get('capability') == 'unit'
    root = Path(route['artifact_root'])
    from artifact_producer import route_cycle_for, cycle_route_admission
    cycle = route_cycle_for(root, route)
    # A later turn (a unit's, or a one-shot owner's later request on its closed route) began
    # its own cycle, recorded as a continuation of the last turn's.
    continued = bool(cycle and cycle.get('continuation_attempt_id') and cycle.get('continues_cycle_id'))
    # A unit has one open turn, and so has a later turn. Any marker from an earlier turn is
    # history that stays sealed in its own cycle, outside the current recovery.
    for node in [] if unit or continued else route.get('nodes', []):
        path = directory/(str(node['id'])+'.json')
        if not path.exists():
            continue
        try:
            marker = _read(path)
        except DC.DispatchContractError as exc:
            if exc.reason == 'replacement-record-unreadable' and isinstance(exc.__cause__, OSError):
                # A marker that exists but cannot be read right now is not observed yet; it is not damage.
                raise _completion_unobservable(node, 'The completion marker can be read again.') from exc
            raise  # malformed JSON, symlink or non-object is damage evidence and stays refused
        present.append((node, path, marker))
    basis, reference = _answered_fail_basis(jobs, proof, pinned)
    answered = _answered_fail_verdicts(
        route, {str(node['id']): marker for node, _path, marker in present}, basis, reference)
    for node, path, marker in present:
        currency = DC.gate_currency(route, node, path, marker, observe=True, jobs=jobs)
        merge_unobservable = (currency.state == 'completion-evidence-unreadable'
                              and currency.reason == 'review-source-index-unmerged')
        if merge_unobservable:
            import commit_policy
            merge_unobservable = commit_policy.git_operation(route.get('cwd', '')) == 'merge'
        gates_off_edit = (currency.state == 'revised-unrecorded'
                          and currency.reason == 'completion-evidence-revised-unrecorded')
        # One rule (`completion_superseded`): a result that is no longer current, or a verdict an
        # approved fix answered, is not reused; its node is reopened.
        superseded = DC.completion_superseded(currency)
        reopened = str(node['id']) in answered and DC.completion_superseded(currency, answered=True)
        if DC.resource_stage_unobservable(currency):
            # Its run records exist but cannot be read right now: not observed yet, never unsettled.
            raise _completion_unobservable(node, "The resource stage's run records can be read again.")
        # A resource stage observed not to have settled as succeeded is unfinished, whatever
        # marker a hand `complete` wrote beside it: the launch gate already reads that marker
        # as missing. The replacement continues the same stage; it is neither reused nor refused.
        # A settled stage whose proof does not match, or a missing or malformed record, stays refused.
        unfinished = DC.resource_stage_unsettled(currency)
        if (currency.state != 'current' and not superseded and not merge_unobservable
                and not gates_off_edit and not reopened and not unfinished):
            raise _completion_unproven(route, node, marker, currency, marker_path=path)
        ready = DC.completion_attempt_readiness(route, node, marker, Path(jobs), registry_lines=lines)
        if ready.state != 'ready':
            raise DC.DispatchContractError('replacement-completion-unsettled', str(node['id']))
        restored_from = None
        revision = marker.get('revision') if isinstance(marker.get('revision'), dict) else {}
        if (marker.get('stage_authority') == 'revision'
                and revision.get('basis') == 'upstream-revision-consumed'):
            try:
                restored_from = _digest(_read(directory / f"{node['id']}.{revision['of_sequence']}.json"))
            except (OSError, ValueError, KeyError, TypeError):
                raise DC.DispatchContractError('replacement-restored-predecessor-unreadable', str(node['id']))
        # Keep the predecessor digest with its own observation; the reuse
        # rows below are built in a second pass over every node.
        observations[str(node['id'])] = (node, path, marker, currency, restored_from)
        if superseded or merge_unobservable or reopened or unfinished:
            invalidated[str(node['id'])] = {
                'node': node['id'], 'marker_digest': _digest(marker),
                'attempt_id': marker.get('attempt_id', ''),
                **({'restored_from': restored_from} if restored_from else {}),
                'currency': currency.state, 'currency_reason': currency.reason,
                'depends_on_invalid': [],
                **({'reopened': ANSWERED_FAIL_REOPEN} if reopened else {}),
            }
    # A settled marker downstream of a stale result remains historical too.
    # Compute the dependency closure from the sealed route, preserving unrelated
    # non-prefix siblings and their exact marker bytes.
    changed = True
    while changed:
        changed = False
        for node_id, (node, _path, marker, currency, _restored_from) in observations.items():
            if node_id in invalidated:
                continue
            invalid_parents = sorted(set(str(parent) for parent in node.get('depends_on') or ())
                                     .intersection(invalidated))
            if invalid_parents:
                invalidated[node_id] = {
                    'node': node['id'], 'marker_digest': _digest(marker),
                    'attempt_id': marker.get('attempt_id', ''),
                    'currency': currency.state, 'currency_reason': currency.reason,
                    'depends_on_invalid': invalid_parents,
                }
                changed = True
    for node in route.get('nodes', []):
        node_id = str(node.get('id', ''))
        observation = observations.get(node_id)
        if observation is None or node_id in invalidated:
            continue
        _node, path, marker, _currency, restored_from = observation
        # A gates-off evidence edit is recorded only when this completion is
        # actually part of the successor's reusable evidence.
        DC.note_evidence_change(route, node, path, marker)
        completed.append({'node': node['id'], 'marker_digest': _digest(marker),
                          'attempt_id': marker.get('attempt_id', ''),
                          **({'restored_from': restored_from} if restored_from else {})})
    pending = [str(node.get('id')) for node in route.get('nodes', [])
               if str(node.get('id')) not in {row['node'] for row in completed}]
    if (not cycle or (unit or continued) and (cycle.get('state') != 'open' or cycle.get('deleted_at'))
            or not cycle_route_admission(root, cycle, route).allow):
        raise DC.DispatchContractError('replacement-producer-not-open')
    if (proof or {}).get('death_kind') == UNIT_CORRECTED:
        from unit_continue import request_bound
        if request_bound(route, cycle):
            raise DC.DispatchContractError('unit-continue-request-bound-route')
    # A previous, finished turn left its workflow ledger complete. A new request
    # already opened its own cycle, so recovery addresses that cycle only.
    return {'completed': completed, 'cycle_id': cycle['cycle_id'],
            'producer_id': cycle.get('producer_id', ''), 'gates': _gate_snapshot(jobs, route, continued_turn=continued),
            'invalidated': [invalidated[key] for key in sorted(invalidated)],
            'pending': pending}


def _reopened_outputs_note(route, invalidated, jobs):
    """Name the revision path of each reopened stage whose one sealed output still holds its old result."""
    reopened = {str(row['node']) for row in invalidated}
    from artifact_producer import ProducerError, cycle_dir, route_cycle_for
    try:
        root = Path(route['artifact_root'])
        cycle = route_cycle_for(root, route)
        output = cycle_dir(root, cycle['campaign_id'], cycle['cycle_id']) / 'artifacts'
        rows = [f"{node['id']} -> {path}" for node in route.get('nodes', []) if str(node['id']) in reopened
                for path in [DC.reopened_output_path(route, node, jobs, output)] if path]
    except (OSError, ValueError, KeyError, TypeError, ProducerError, DC.DispatchContractError):
        return ''
    return ('Write a reopened stage\'s new result to its revision path, beside the earlier file and not over it: '
            + '; '.join(rows) + '.\n') if rows else ''


def _gate_snapshot(jobs, route, *, continued_turn=False):
    import workflow_state as WS
    ledger = WS.WorkflowLedger(route['route_id'], route['route_hash'], jobs=jobs)
    try:
        raw = ledger.journal_path.read_text()
    except FileNotFoundError:
        raw = ''
    try:
        entries = [json.loads(line) for line in raw.splitlines() if line.strip()]
    except ValueError as exc:
        raise DC.DispatchContractError('replacement-workflow-journal-unreadable') from exc
    if any(not isinstance(e,dict) or e.get('route_id') != route['route_id']
           or e.get('route_hash') != route['route_hash'] for e in entries):
        raise DC.DispatchContractError('replacement-workflow-journal-mismatch')
    state = ledger._rebuild(entries)['workflow_state']
    if state == 'CANCELLED' or state == 'COMPLETE' and not continued_turn:
        refusal = DC.DispatchContractError('replacement-workflow-not-open')
        # Definitive (`advance` settles it): the same start refuses the same way every time.
        refusal.next_step = (f"This route's workflow already ended ({state}), so no replacement owner can continue "
                             "it, and running the same start again is refused the same way. Read the owner's result; "
                             "to end the route as it is, run close_command; for more work, compose a new route.")
        raise refusal
    names = {str(b['gate']) for b in route.get('human_gate_bindings',[]) if b.get('gate')}
    names.update(str((e.get('evidence') or {})['gate']) for e in entries
                 if e.get('workflow_state') == 'BLOCKED_HUMAN_GATE' and (e.get('evidence') or {}).get('gate'))
    gates = [WS.human_gate_resolution(entries,name) for name in sorted(names)]
    if any(g['status'] in {'revise','stop'} for g in gates):
        raise DC.DispatchContractError('replacement-human-gate-changed-scope')
    return gates


def _reuse_preserved(previous, current):
    if any(previous.get(key) != current.get(key) for key in ('cycle_id','producer_id')):
        return False
    previous_completed = {r['node']: r for r in previous.get('completed', [])}
    now = {r['node']: r for r in current.get('completed', [])}
    previous_invalidated = {row.get('node'): row for row in previous.get('invalidated', [])}
    if len(previous_completed) != len(previous.get('completed', [])):
        return False
    if len(previous_invalidated) != len(previous.get('invalidated', [])):
        return False

    def reobserved_invalidation(row):
        # A resource stage unsettled at claim may record STAGE_SUCCEEDED before launch for the
        # marker its settlement wrote first; that same marker has now passed as current.
        return ((row.get('currency') == 'completion-evidence-unreadable'
                 and row.get('currency_reason') == 'review-source-index-unmerged')
                or _unsettled_resource_row(row)
                or (bool(row.get('depends_on_invalid'))
                    and all(parent in now for parent in row.get('depends_on_invalid') or ())))

    for node, row in now.items():
        if previous_completed.get(node) == row:
            continue
        old_invalid = previous_invalidated.get(node)
        if old_invalid is None:
            # A settled current node can finish after claim while the same
            # successor is preparing to launch. _reuse_snapshot has already
            # revalidated its exact marker, currency, and attempt readiness.
            if node in previous_completed:
                return False
            continue
        if (not old_invalid or old_invalid.get('marker_digest') != row.get('marker_digest')
                or old_invalid.get('attempt_id', '') != row.get('attempt_id', '')):
            restored = (old_invalid and old_invalid.get('currency') == 'superseded'
                        and row.get('restored_from') == old_invalid.get('marker_digest')
                        and not row.get('depends_on_invalid'))
            if not restored and (not old_invalid or not reobserved_invalidation(old_invalid)):
                return False
    invalidated = {row.get('node'): row for row in current.get('invalidated', [])}
    if len(invalidated) != len(current.get('invalidated', [])):
        return False

    def readmitted(row):
        # An answered FAIL verdict is reopened on its exact pinned marker whatever
        # evidence change it shows; _reuse_snapshot already refused integrity breaks.
        return (row.get('reopened') == ANSWERED_FAIL_REOPEN
                or (row.get('currency') in {'current', 'superseded'})
                or _unsettled_resource_row(row)
                or (row.get('currency') == 'completion-evidence-unreadable'
                    and row.get('currency_reason') == 'review-source-index-unmerged'))

    for node, old in previous_completed.items():
        if now.get(node) == old:
            continue
        current_invalid = invalidated.get(node)
        if (not current_invalid
                or current_invalid.get('marker_digest') != old.get('marker_digest')
                or current_invalid.get('attempt_id', '') != old.get('attempt_id', '')
                or not readmitted(current_invalid)):
            return False
    for node, old in previous_invalidated.items():
        new = invalidated.get(node)
        if new:
            # Unchanged since claim: _reuse_snapshot has already re-admitted
            # its currency (including a gates-off descendant of a stale result).
            if new == old:
                continue
            if (new.get('marker_digest') != old.get('marker_digest')
                    or new.get('attempt_id', '') != old.get('attempt_id', '')
                    or not readmitted(new)
                    or not set(old.get('depends_on_invalid') or ()).issubset(
                        set(new.get('depends_on_invalid') or ()))):
                return False
            continue
        now_current = now.get(node)
        if (not now_current
                or now_current.get('attempt_id', '') != old.get('attempt_id', '')):
            return False
        restored = (old.get('currency') == 'superseded'
                    and now_current.get('restored_from') == old.get('marker_digest')
                    and not now_current.get('depends_on_invalid'))
        if not restored and (now_current.get('marker_digest') != old.get('marker_digest')
                             or not reobserved_invalidation(old)):
            return False
    if any(node not in previous_completed and node not in previous_invalidated
           for node in invalidated):
        return False
    gates = {r['gate']:r for r in current.get('gates',[])}
    for old in previous.get('gates',[]):
        new = gates.get(old['gate'])
        if new is None:
            return False
        if old['status'] == 'not-raised':
            continue
        if old['status'] == 'blocked' and new['status'] == 'proceed':
            # The same raise acquired its answer while launch was interrupted.
            if any(old.get(k) != new.get(k) for k in
                   ('epoch','raised_at','artifact','artifact_sha256','interview','questions','release_authority')):
                return False
        elif old != new:
            return False
    return True


def _source_fences(jobs, source, route_id, aid):
    owner = aid if source.get('worker_type') == 'owner' else source.get('parent_attempt_id') or aid
    for rid in {route_id, source.get('owner_route_id'), source.get('route_id')} - {None, ''}:
        DC.ensure_terminal_claim_absent(jobs, rid, owner)


def validate_claim_source(jobs, lines, record, *, owned_launch=None):
    """Current source proof for admission and partial-batch reservation."""
    family = record.get('family_id', '')
    _check_record(record, family)
    canonical = _read(_record_path(jobs, family))
    if canonical != record:
        raise DC.DispatchContractError('replacement-claim-drift')
    rows = _rows(lines); prior = record['original_attempt_id']
    if (recovery_delivery_state(jobs, prior) == 'settled'
            and not (prior in rows and _refusal_reselect(jobs, prior, rows[prior][1]))
            and not _identity_refusal_reentry(jobs, lines, prior, record, allow_registered=True,
                                              allow_launch_claimed=True, owned_launch=owned_launch)):
        raise DC.DispatchContractError('replacement-duty-settled')
    if prior not in rows:
        raise DC.DispatchContractError('replacement-source-missing')
    fields, source = rows[prior]
    if (source_binding(jobs, source) != (family, record['replacement_attempt_id'], _digest(record))
            or (source_reservation(jobs, prior) or {}).get('family_id') != family):
        raise DC.DispatchContractError('replacement-claim-pending')
    _no_competing_successor(rows, prior, record['replacement_attempt_id'])
    route_authority.require_continuation(route_authority.decide_continuation(action='replacement-budget',
        status=fields[1], metadata=source, facts={'death_kind': record['proof']['death_kind'],
            'budget_exhausted': _budget_exhausted(jobs, source, lines=lines, capacity=_is_capacity_record(record))}))
    current_proof = death_proof(fields, source, jobs=jobs, lines=lines)
    if _is_unchanged_failure(record) and _has_registered_children(rows, prior):
        raise DC.DispatchContractError('replacement-observation-changed')
    if record['proof']['death_kind'] == UNIT_CORRECTED and (
            current_proof.get('unit_correction') != record['proof'].get('unit_correction')):
        raise DC.DispatchContractError('replacement-task-mismatch')
    _source_fences(jobs, source, record['route_id'], prior)
    if source.get('worker_type') == 'owner':
        _children_quiescent(rows, prior)
    replay = launch_input(jobs, prior, source)
    if _digest(replay) != record['input_digest']:
        raise DC.DispatchContractError('replacement-input-drift')
    path, route = _route(jobs, prior, source)
    if str(path) != record['route_file'] or route.get('route_hash') != record['route_hash']:
        raise DC.DispatchContractError('replacement-route-drift')
    current_reuse = _reuse_snapshot(jobs, route, lines, proof=record.get('proof'), pinned=record['reuse'])
    if not _reuse_preserved(record['reuse'], current_reuse):
        raise DC.DispatchContractError('replacement-reuse-evidence-drift')
    if source.get('worker_type') == 'owner' and any(g['status'] == 'blocked' for g in current_reuse.get('gates',[])):
        raise DC.DispatchContractError('replacement-human-gate-pending')
    return fields, source, replay


def parent_resume_obligation(jobs, aid, *, route_id=None):
    """Read-only structural proof that an exact replacement edge remains unstarted.

    This keeps a no-progress parent notice alive even when the source cannot
    automatically resume (for example, an unanswered semantic BLOCKED result).
    It grants no launch authority; the stricter eligibility check and ordinary
    start decide whether execution may proceed.
    """
    try:
        jobs = Path(jobs).resolve()
        lines = jobs.read_text().splitlines()
        rows = _rows(lines)
        if aid not in rows:
            return None
        fields, source = rows[aid]
        if fields[1] != 'done' or source.get('worker_type') != 'owner' or source.get('dispatch_depth') != '1':
            return None
        import route_parent_close
        if route_parent_close.row_requested(source, jobs):
            return None
        path, route = _route(jobs, aid, source)
        if (route_id and route.get('route_id') != route_id) or path.with_suffix('.outcome.json').exists():
            return None
        family = (source_reservation(jobs, aid) or {}).get('family_id')
        binding = source_binding(jobs, source)
        if not family or not binding or binding[0] != family:
            return None
        record = _check_record(_read(_record_path(jobs, family)), family)
        digest = _digest(record)
        if (record.get('original_attempt_id') != aid
                or binding != (family, record.get('replacement_attempt_id'), digest)):
            return None
        if _is_unchanged_failure(record) and recovery_delivery_state(jobs, aid) != 'accepted':
            return None
        target = rows.get(record['replacement_attempt_id'])
        if target is not None:
            target_fields, target_meta = target
            if (target_meta.get('attempt_id') != record['replacement_attempt_id']
                    or target_meta.get('automatic_retry_of') != aid
                    or target_meta.get('replacement_original_attempt_id') != aid
                    or target_meta.get('replacement_family_id') != family
                    or target_meta.get('replacement_ordinal') != '1'
                    or target_meta.get('replacement_claim_digest') != digest
                    or not route_authority.replacement_parent_matches(source, target_meta, jobs, lineage=True)
                    or any(target_meta.get(key) != source.get(key) for key in ('worker_type', 'dispatch_depth'))
                    or not never_started(target_fields[1], target_meta)):
                return None
        _no_competing_successor(rows, aid, record['replacement_attempt_id'])
        return {'source_attempt_id': aid, 'route_id': route['route_id'],
                'route_hash': route['route_hash'], 'route_file': str(path),
                'replacement_attempt_id': record['replacement_attempt_id'], 'claim': record,
                'jobs': jobs, 'lines': lines, 'rows': rows, 'fields': fields, 'source': source}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, DC.DispatchContractError):
        return None


def parent_resume_eligibility(jobs, aid, *, route_id=None, environ=None, require_parent=False):
    """Read-only proof that a parent may arm the exact replacement.

    This is scheduling eligibility, not launch authority. The normal start
    repeats admission, access, capacity, and parent checks before execution.
    """
    obligation = parent_resume_obligation(jobs, aid, route_id=route_id)
    if obligation is None:
        return None
    jobs, lines, rows = obligation['jobs'], obligation['lines'], obligation['rows']
    fields, source, record = obligation['fields'], obligation['source'], obligation['claim']
    try:
        if death_kind(fields, source, jobs=jobs, lines=lines) is None:
            return None
        death_proof(fields, source, jobs=jobs, lines=lines)
        validate_claim_source(jobs, lines, record)
        _children_quiescent(rows, aid)
        if require_parent:
            # An unreadable lineage raises the recipient wait, which arms nothing here: unknown
            # is not the parent, and the parent's own `start` raises the same wait itself.
            from session_identity import identity
            caller = identity(environ)
            if not caller.known or not caller.session_id:
                return None
            route_authority.require_replacement_parent(
                jobs, rows, source, current_session=lambda: caller.session_id)
        return {key: obligation[key] for key in
                ('source_attempt_id', 'route_id', 'route_hash', 'route_file',
                 'replacement_attempt_id', 'claim')}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, DC.DispatchContractError):
        return None


def admission(jobs, lines, metadata):
    """New-launch eligibility and current replacement inputs, prepared unlocked."""
    return _validate_launch(jobs, lines, metadata)


def validate_owned_launch(jobs, lines, metadata):
    """Revalidate current inputs of the exact once-only published launch.

    The caller still owns its closed launch fence. Only new-launch eligibility
    for that identity differs; claim, source, reuse, work and permissions remain
    current and use the same validators as initial admission.
    """
    # Like `_rows`, any attempt id two rows hold refuses the launch; only this attempt's row is parsed.
    seen, matches = set(), []
    for line in lines:
        fields = line.split('\t')
        aid = DC.row_attempt_id(fields[5]) if len(fields) == 6 else None
        if not aid:
            continue
        if aid in seen:
            raise DC.DispatchContractError('replacement-attempt-ambiguous', aid)
        seen.add(aid)
        if aid == metadata.get('attempt_id'):
            matches.append((fields, DC.parse_registry_metadata(fields[5])))
    if (len(matches) != 1 or matches[0][1] != metadata
            or matches[0][0][1] not in {'open', 'running'}
            or metadata.get('launch_claimed') != '1' or metadata.get('launch_started') == '1'
            or not metadata.get('pid') or not metadata.get('pid_start')):
        raise DC.DispatchContractError('attempt-launch-claim-invalid')
    return _validate_launch(jobs, lines, metadata, owned_launch=metadata)


def _validate_launch(jobs, lines, metadata, *, owned_launch=None):
    prior = metadata.get('automatic_retry_of') or metadata.get('prior_attempt_id')
    if not prior:
        return None
    rows = _rows(lines)
    if prior not in rows:
        raise DC.DispatchContractError('retry-predecessor-missing', prior)
    source_fields, source = rows[prior]
    reservation = source_reservation(jobs, prior)
    binding = source_binding(jobs, source)
    family = binding[0] if binding else (reservation or {}).get('family_id')
    if reservation and not (binding and binding[2]):
        raise DC.DispatchContractError('replacement-claim-pending', prior)
    if not family:
        # The candidate's own row is not a consumed retry: it is present once spawn admits it.
        own = metadata.get('attempt_id')
        peers = [line for line in lines
                 if not (own and len(line.split('\t')) == 6 and DC.row_has_attempt(line.split('\t')[5], own))]
        # Legacy pre-registered candidates converge at their first launch claim;
        # the shared admission under this same jobs lock rejects a committed
        # sibling without letting unclaimed candidates deadlock one another.
        DC._automatic_retry_admission(peers, metadata, jobs=jobs)
        if source.get('replacement_original_attempt_id'):
            # A completed content result or frame's already-applied profile
            # descent cannot become transport failure merely by retry labeling.
            death_proof(source_fields, source, jobs=jobs, lines=lines)
        route_authority.require_continuation(route_authority.decide_continuation(action='replacement-budget',
            status=source_fields[1], metadata=source, facts={
                'budget_exhausted': _budget_exhausted(jobs, source, lines=peers)}))
        return None
    record = _check_record(_read(_record_path(jobs, family)), family,
                           {'replacement_claim_digest': (binding[2] if binding else '') or None})
    if (not record or record.get('original_attempt_id') != prior
            or record.get('replacement_attempt_id') != metadata.get('attempt_id')):
        raise DC.DispatchContractError('automatic-replacement-exhausted', prior)
    holder = route_authority.require_recovery_binding(record, source, metadata, jobs)
    _, source, replay = validate_claim_source(jobs, lines, record, owned_launch=owned_launch)
    if source.get('capability') == 'unit':
        # The selector and adapter both run on the ordinary launch path. Recheck a calling
        # worker at registration and again at the launch fence, using its original row.
        _authorized(jobs, rows, source)
        if metadata.get('continues_attempt_id') != prior:
            raise DC.DispatchContractError('replacement-launch-binding-mismatch', prior)
    candidate = launch_input(jobs, metadata['attempt_id'], metadata)
    parent_values = {}
    if source.get('dispatch_depth') == '1':
        from dispatch_seat_handover import resolve_recipient, recipient_continuation
        # The holder the binding check observed is judged again, not read again.
        current = holder if holder is not None else resolve_recipient("job-holder", metadata=source, jobs=jobs)
        route_authority.require_continuation(recipient_continuation(current, metadata['parent_sid']))
    if source.get('dispatch_depth') == '1' and metadata.get('parent_sid') != source.get('parent_sid'):
        parent_values = {'parent_session_id': metadata['parent_sid'],
                         'parent_harness': current.harness}
        if 'parent_completion_delivery' in (candidate.get('resolved') or {}):
            from types import SimpleNamespace
            from dispatch_parent_completion import resolve_parent_completion_delivery
            parent_args = SimpleNamespace(**{**candidate['resolved'], **parent_values,
                                            'action': 'start', 'dispatch_depth': 1})
            parent_values['parent_completion_delivery'] = resolve_parent_completion_delivery(parent_args)
    expected_task = route_authority.recovery_task(record, source, replay)
    _, current_route = _route(jobs, prior, source)
    if current_route.get('capability') == 'unit':
        expected = _unit_turn_options(jobs, record, source, replay)
        if any(_argv_value(candidate['argv'], flag) != value for flag, value in expected.items()):
            raise DC.DispatchContractError('replacement-task-mismatch')
    try:
        route_authority.require_recovery_work(
            candidate, replay, route=current_route, worker_type=source.get('worker_type'),
            transition=_transition_of(record), access=record.get('execution_access'),
            parent_values=parent_values)
    except DC.DispatchContractError as exc:
        if source.get('worker_type') != 'owner' or exc.reason != 'replacement-input-tuple-mismatch':
            raise
        raise DC.DispatchContractError(
            exc.reason, f'compared with the original owner {prior}: {exc.detail}') from None
    if candidate.get('task') != expected_task:
        raise DC.DispatchContractError('replacement-task-mismatch')
    if Path(record['route_file']).with_suffix('.outcome.json').exists():
        raise DC.DispatchContractError('replacement-route-closed')
    route = _read(Path(record['route_file']))
    if not route or route.get('route_hash') != record['route_hash']:
        raise DC.DispatchContractError('replacement-route-drift')
    return record


# What the installed runtime derives; a release change may move these, a different task may not.
RUNTIME_DERIVED_KEYS = route_authority.RELEASE_DERIVED_VALUES


def _check_tuple(candidate, replay, transition=None, access=None, parent_values=None):
    """Compatibility entry for stored standalone inputs; policy lives in route authority."""
    return route_authority.require_recovery_work(
        candidate, replay, transition=transition, access=access, parent_values=parent_values)


def replacement_row(jobs, lines, row):
    row = row.rstrip('\n')
    fields = row.split('\t'); metadata = DC.parse_registry_metadata(fields[5])
    record = admission(jobs, lines, metadata)
    if not record:
        return row, False
    values = {'replacement_family_id': record['family_id'],
              'replacement_original_attempt_id': record['original_attempt_id'], 'replacement_ordinal': '1',
              'replacement_claim_digest': _digest(record)}
    for key, value in values.items():
        if key in metadata and metadata[key] != value:
            raise DC.DispatchContractError('replacement-lineage-conflict')
        if key not in metadata:
            fields[5] += ','+key+'='+value
    return '\t'.join(fields), True


def _replace_options(argv, replacements, remove=()):
    """Parse long options without ever passing through a shell."""
    result = []; i = 0
    while i < len(argv):
        arg = argv[i]; key = arg.split('=',1)[0]
        if key in replacements or key in remove:
            if '=' not in arg and i+1 < len(argv) and not argv[i+1].startswith('--'):
                i += 1
        else:
            result.append(arg)
        i += 1
    for key, value in replacements.items():
        result.append(key)
        if value is not None:
            result.append(str(value))
    return result


def _canonical_argv(argv):
    """Order-independent option groups; repeated values retain their own order."""
    groups=[]; i=0
    while i<len(argv):
        arg=argv[i]
        if not arg.startswith('--'):
            raise DC.DispatchContractError('replacement-argv-invalid')
        if '=' in arg:
            key,value=arg.split('=',1)
            group = [arg] if key == '--continuation-text' and value.startswith('--') else [key, value]
        else:
            group=[arg]
            if i+1<len(argv) and not argv[i+1].startswith('--'):
                group.append(argv[i+1]); i+=1
        groups.append(group);i+=1
    return [value for group in sorted(groups,key=lambda g:g[0]) for value in group]


def _authorized(jobs, rows, meta):
    def current_session():
        from work_start import _current_parent_session_id
        return _current_parent_session_id()
    route_authority.require_replacement_parent(jobs, rows, meta, current_session=current_session)


def _replacement_task(record, source, replay):
    return route_authority.recovery_task(record, source, replay)


def _access_in_force(jobs, route):
    """The prepared request the route's parent last handed its owner (`route_authority.access_in_force`),
    with its digest. Compute-stage replacements also prepare the current runtime's
    normal compute defaults instead of replaying an older owner's request."""
    change = route_authority.access_in_force(route)
    import execution_access as EA
    runtime_defaults = ((change is None or change.get('source') == 'derived')
                        and EA.compute_execution_scope(route, owner=True))
    if not runtime_defaults and (change is None or change.get('source') == 'derived'):
        return None
    try:
        path = EA.prepare_task_request(route, jobs, node='owner', environment=False)
        context = EA.AccessContext.build(
            worktree=str(route.get('cwd') or ''), artifact_root=str(route.get('artifact_root') or ''),
            dispatch_state_root=Path(jobs).resolve().parent, agent_home=ROOT)
        request = EA.load_request(path, context=context) if path is not None else None
    except (EA.ExecutionAccessError, OSError, ValueError):
        return None
    if request is None:
        return None
    return {'request_path': str(path), 'request_sha256': request.request_sha256,
            'source': 'compute-runtime-defaults' if runtime_defaults else change['source'],
            'at': change['at'] if change else None}


def _replacement_argv(record, source, replay, parent_values=None):
    options = {}
    for key in ('parent_session_id', 'parent_harness'):
        if key in (parent_values or {}):
            options['--'+key.replace('_','-')] = parent_values[key]
    access = record.get('execution_access')
    if access:
        options['--execution-access-file'] = access['request_path']
    transition = _transition_of(record)
    if transition:
        options['--model-profile'] = transition['to']
    if source.get('worker_type') != 'owner' or source.get('route_file'):
        options.update({'--route-file': record['route_file'], '--route-id': record['route_id'],
                        '--route-hash': record['route_hash']})
    return _canonical_argv(_replace_options(replay['argv'], options, remove=INPUT_OPTIONS))


def _command(jobs, record, source, replay):
    root = ROOT.resolve()
    if replay['harness'] not in {'codex','claude','opencode'}:
        raise DC.DispatchContractError('replacement-runtime-mismatch')
    task = _replacement_task(record, source, replay)
    prompt = _directory(jobs)/'tasks'/(record['replacement_attempt_id']+'.txt')
    prompt.parent.mkdir(parents=True, exist_ok=True)
    raw = task.encode()
    if prompt.is_symlink() or (not _write_once(prompt.parent,prompt,raw) and prompt.read_bytes()!=raw):
        raise DC.DispatchContractError('replacement-task-conflict')
    unit = source.get('capability') == 'unit'
    kind = (record.get('proof') or {}).get('death_kind')
    if (source.get('worker_type') == 'frame' and kind == 'capacity'
            or unit and kind in {'capacity', 'runtime', UNIT_CORRECTED}):
        # Use the route's ordinary selector and the node's sealed profile, scope and role.
        # A unit also uses the normal continuation session decision and the unfinished cycle;
        # After a provider refusal the selector leaves the refused pair out.
        command = [sys.executable, str(root/'utilities/dispatch-owner.py'), '--start',
                   '--route-evidence', record['route_file'], '--route-node', source['route_node'],
                   '--jobs', str(Path(jobs).resolve()), '--worktree', replay['worktree'],
                   '--slug', _argv_value(replay.get('argv', []), '--slug')
                       or record['replacement_attempt_id'],
                   '--attempt-id', record['replacement_attempt_id'],
                   '--automatic-retry-of', record['original_attempt_id'], '--prompt-file', str(prompt)]
        access = (record.get('execution_access') or {}).get('request_path')
        if unit:
            access = access or _argv_value(replay['argv'], '--execution-access-file')
        if access:
            command += ['--execution-access-file', access]
        if not unit:
            for flag in ('--parent-session-id', '--parent-harness'):
                value = _argv_value(replay['argv'], flag)
                if value:
                    command += [flag, value]
        if unit:
            for flag, value in _unit_turn_options(jobs, record, source, replay).items():
                command += [f'{flag}={value}'] if value.startswith('-') else [flag, value]
        return command
    options = {'--start': None, '--attempt-id': record['replacement_attempt_id'],
               '--automatic-retry-of': record['original_attempt_id'], '--prompt-file': prompt,
               '--jobs': Path(jobs).resolve(), '--worktree': replay['worktree']}
    argv = _replace_options(_replacement_argv(record, source, replay), options)
    return [sys.executable,str(root/f'adapters/{replay["harness"]}/bin/dispatch-headless.py'),*argv]


def _argv_value(argv, flag):
    for index, arg in enumerate(argv):
        if arg == flag and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith(flag + '='):
            return arg.split('=', 1)[1]
    return None


def _owner_command(jobs, record, source, replay):
    """Resolve a replacement through the ordinary owner launch, including an old claim.

    The source command may belong to another harness, so it is not replayed: the same work (task,
    route, worktree, access request, parent session) takes the ordinary owner launch path, which
    builds the new harness's own command from the route in force."""
    task = _replacement_task(record, source, replay)
    prompt = _directory(jobs)/'tasks'/(record['replacement_attempt_id']+'.txt')
    prompt.parent.mkdir(parents=True, exist_ok=True)
    raw = task.encode()
    if prompt.is_symlink() or (not _write_once(prompt.parent,prompt,raw) and prompt.read_bytes()!=raw):
        raise DC.DispatchContractError('replacement-task-conflict')
    command = [sys.executable, str(ROOT.resolve()/'utilities/dispatch-owner.py'), '--start',
               '--route-evidence', record['route_file'],
               '--jobs', str(Path(jobs).resolve()), '--worktree', replay['worktree'],
               '--slug', _argv_value(replay['argv'], '--slug') or record['replacement_attempt_id'],
               '--attempt-id', record['replacement_attempt_id'],
               '--automatic-retry-of', record['original_attempt_id'], '--prompt-file', str(prompt)]
    for flag in ('--execution-access-file', '--parent-session-id'):
        value = ((record.get('execution_access') or {}).get('request_path') if flag == '--execution-access-file'
                 else None) or _argv_value(replay['argv'], flag)
        if value:
            command += [flag, value]
    return command


# The detached launcher returns once the owner is claimed; slow shared storage needs room.
LAUNCHER_TIMEOUT_SECONDS = 600


def _network_down(source, moved=None):
    """The source died without reaching its API server, and the next launch's host does not answer yet."""
    from dispatch_supervisor_terminal import api_unreachable
    if not api_unreachable(source):
        return False
    from execution_access_diagnose import api_reachable
    return not api_reachable(moved or source.get('harness'), '' if moved else source.get('model'))


# The looks a hold repeats, besides a read that failed: the parent's proof could not be taken at that
# moment (its arm, process or gateway did not answer), or its seat lineage could not be read. Every
# other refusal is an answer, whatever its name, and goes to the parent at once.
_PASSING_REFUSALS = frozenset({'replacement-parent-identity-unproven', 'handover-unreadable'})


def read_failed(exc):
    """Whether this error is a failed read, itself or as the cause of a typed one."""
    return isinstance(exc, OSError) or isinstance(exc.__cause__, OSError)


def network_held(attention, held=()):
    """The attempts whose replacement this checkpoint leaves waiting for the network.

    One already `held` stays so through a look known to be passing: the carrier looks again on
    its next interval, inside the same window. A launch that was tried carries `record`."""
    return {item['source_attempt_id'] for item in attention or () if item.get('source_attempt_id')
            and (item.get('reason') == NETWORK_WAIT or item['source_attempt_id'] in held and 'record' not in item
                 and (item.get('read_failed') or item.get('reason') in _PASSING_REFUSALS))}


def network_wait_recorded(jobs, aid):
    """Whether a carrier seen alive from here records that it holds this attempt's replacement for the network."""
    try:
        from dispatch_batch_obligations import _proc_lifetime, waiting_for
        arm = _read(Path(jobs).resolve().parent/'rewake-arms'/(_id(aid)+'.json')) or {}
        if arm.get('state') == 'waiting' and arm.get('wait') == NETWORK_WAIT:
            pid, start, namespace = arm['holder']
            return namespace == DC.process_namespace_identity() and _proc_lifetime(pid) == ('live', start)
        return waiting_for(jobs, aid, NETWORK_WAIT)
    except (DC.DispatchContractError, OSError, ValueError, KeyError, TypeError):
        return False


def _capacity_wait(jobs, aid, source, hold=None):
    """Nothing is written: a usage limit is a pause the person resumes with `start`."""
    result = {'state': 'needs-attention', 'reason': 'replacement-capacity-wait',
              'source_attempt_id': aid, 'node': source.get('route_node') or '__owner__',
              'harness': source.get('harness') or source.get('owner_harness') or ''}
    if hold is None:
        hold = _capacity_hold(jobs, source)
        if hold is None and source.get('worker_type') == 'owner':
            # Preserve reset evidence for a capacity-dead owner before an explicit resume.
            from dispatch_capacity_evidence import harness_hold
            hold = harness_hold(jobs, result['harness'], model=source.get('model'), recheck=True)
    if hold:
        result['usage_state'] = hold['label']
        for key in ('headroom', 'usage_gate_used_percent', 'capacity_source'):
            if key in hold:
                result[key] = hold[key]
        if hold.get('until_epoch'):
            result['retry_at'] = datetime.fromtimestamp(hold['until_epoch'], timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return result


def unit_capacity_pause(jobs, aid, *, read_reset=False):
    """A session's exact, still-unstarted unit replacement, for the existing notice and timer."""
    try:
        rows = registry_rows(jobs)
        fields, source = rows[aid]
        if (source.get('capability') != 'unit' or source.get('caller_attempt_id')
                or death_kind(fields, source, jobs=jobs) != 'capacity'):
            return None
        binding = source_binding(jobs, source)
        successor = rows.get(binding[1]) if binding else None
        if successor and (successor[1].get('launch_started') == '1'
                          or _replacement_in_flight(jobs, rows, source)):
            return None
        path, route = _route(jobs, aid, source)
        if route.get('capability') != 'unit' or not source.get('parent_sid'):
            return None
        route_authority.require_continuation(route_authority.decide_continuation(
            action='replacement-budget', facts={'budget_exhausted': _budget_exhausted(jobs, source, capacity=True)}))
        death_proof(fields, source, jobs=jobs)
        pin = route_authority.sealed_pin_harness(route, worker_type=source['worker_type'])
        # A movable unit can try the ordinary selector now. A pinned one can report its known reset.
        result = _capacity_wait(jobs, aid, {**source, 'harness': pin}) if pin and read_reset else {}
        return {**result, 'source_attempt_id': aid, 'route_id': route['route_id'],
                'route_hash': route['route_hash'], 'route_file': str(path), 'source': source}
    except (OSError, ValueError, KeyError, DC.DispatchContractError):
        return None


def _capacity_reader():
    spec = importlib.util.spec_from_file_location('replacement_harness_capacity', ROOT/'utilities/harness-capacity.py')
    capacity = importlib.util.module_from_spec(spec); spec.loader.exec_module(capacity)
    return capacity


def _current_launch_harnesses():
    defaults = DC._route_module().DEFAULTS
    try:
        return defaults.current_enabled_harnesses()
    except defaults.DefaultsConfigError as exc:
        raise DC.DispatchContractError('defaults-invalid', str(exc)) from exc


def _capacity_hold(jobs, source, model=None, *, allow_frame_peer=False):
    from dispatch_allocation import allocation_for_profile, attempt_counts, effective_harness_weights
    from dispatch_capacity_evidence import harness_hold, usage_states
    _, route = _route(jobs, source.get('attempt_id'), source)
    pinned = route_authority.selection_pin(route, worker_type=source.get('worker_type')) or {}
    pin = pinned.get('harness') or None
    harness = source.get('harness') or source.get('owner_harness')
    profile = source.get('model_profile')
    allocation = allocation_for_profile(route.get('dispatch_allocation') or {}, profile)
    enabled = _current_launch_harnesses()
    node = next((row for row in route.get('nodes', [])
                 if row.get('id') == source.get('route_node')), None)
    if (pin and pin not in enabled
            and not route_authority.harness_admitted(route, pin, node=node)
            and pin != launch_input(jobs, source.get('attempt_id'), source).get('harness')):
        raise DC.DispatchContractError('explicit-adapter-disabled-by-user-policy', pin)
    if source.get('worker_type') == 'owner' or source.get('capability') == 'unit':
        # The ordinary selector judges the movable candidates. A pinned unit or owner
        # waits at a real limit. Include the unit's model so model-scoped holds are visible:
        # a model pinned on that harness is the one the launch runs (route_selection_pin).
        if source.get('capability') == 'unit' and pin:
            model = pinned.get('model') or model or _candidate_unit_model(source, pin)
        return harness_hold(jobs, pin, model=model, recheck=True) if pin else None
    if not harness:
        return None
    if harness not in enabled:
        if allow_frame_peer and source.get('worker_type') == 'frame' and not pin:
            return None  # the ordinary frame selector chooses an enabled checked target
        # This is the exact source's replay, already admitted on this route.
        # Its real usage hold still applies below.
    # Ask for the model the replay runs: a model pinned on this harness comes first (route_selection_pin).
    run_model = (pinned.get('model') if pin == harness else None) or model or source.get('model')
    hold = harness_hold(jobs, harness, model=run_model, recheck=True)
    if hold:
        if allow_frame_peer and source.get('worker_type') == 'frame':
            peer_harness = _same_role_successful_frame_peer_harness(jobs, source)
            node = next((row for row in route.get('nodes', [])
                         if isinstance(row, dict) and row.get('id') == source.get('route_node')), None)
            policy = node.get('harness_policy') if isinstance(node, dict) else None
            if isinstance(policy, dict):
                policy = DC._route_module().DEFAULTS.restrict_harness_policy(policy, enabled)
            if isinstance(policy, dict):
                # Rank the same candidates the ordinary frame selector (dispatch-owner) ranks:
                # the route's sealed evidence, and for `top` the harnesses that declare it.
                from model_profile import declares_runtime_profile
                supported = route_authority.depth1_supported_harnesses(route, worker_type='frame')
                policy = {**policy, **{band: [h for h in policy.get(band) or [] if h in supported
                                              and (profile != 'top' or declares_runtime_profile(h, 'top'))]
                                       for band in ('primary', 'relief', 'last_resort')}}
            if (peer_harness and isinstance(policy, dict) and profile
                    and allocation.get('strategy') in {'balanced', 'capacity-aware'}):
                try:
                    from model_config import resolve_config
                    from model_profile import resolve_profile_values
                    models = {}
                    for candidate in {h for band in ('primary', 'relief', 'last_resort')
                                      for h in (policy.get(band) or [])}:
                        config, _ = resolve_config(candidate, source_root=ROOT)
                        models[candidate] = resolve_profile_values(candidate, config, profile)['model']
                    states = usage_states(jobs, models=models, recheck=True)
                    states[harness] = f"limited({hold.get('label') or 'native-capacity'})"
                    capacity = _capacity_reader()
                    report = capacity.capacity_report()
                    scores = report['scores']
                    counts = attempt_counts(jobs, window=allocation.get('window', 30),
                                            allocation=allocation, profile=profile)
                    selected, _, _, _ = capacity.select(
                        policy, states, counts, allocation.get('harness_order', []), scores,
                        strategy=allocation['strategy'],
                        usage_gate_used_percent=allocation.get('usage_gate_used_percent', 90),
                        preferred=capacity.preferred_for_depth(allocation, int(source.get('dispatch_depth', '1'))),
                        affinity_weight=allocation.get('depth_affinity_weight', .5),
                        headroom_exponent=allocation.get('usage_headroom_exponent', 1),
                        harness_weights=effective_harness_weights(allocation),
                        preference_order=allocation.get('owner_order'),
                    )
                    if selected == peer_harness:
                        # The following normal dispatch-owner start consumes the
                        # same selector and rechecks admission before row/spawn.
                        return None
                except (DC.DispatchContractError, OSError, ValueError, KeyError, TypeError, RuntimeError):
                    pass
        return hold
    if pin == harness:
        # A sealed pin moves only for a real usage limit (harness_hold above), as at its
        # first launch and on the stage path; the soft allocation gate does not move it.
        return None
    if allocation.get('strategy') not in {'balanced', 'capacity-aware'}:
        return None  # legacy routes keep their existing hard-quota contract
    policy = next(
        (node.get('harness_policy') for node in route.get('nodes', [])
         if node.get('id') == source.get('route_node')), None)
    if not isinstance(policy, dict):
        return None
    policy = DC._route_module().DEFAULTS.restrict_harness_policy(policy, enabled)
    capacity = _capacity_reader()
    report = capacity.capacity_report()
    scores = report['scores']
    score = capacity.raw_headroom(scores, harness)
    gate = allocation.get('usage_gate_used_percent', 90)
    if (allocation['strategy'] == 'balanced' and not capacity.is_gated(
            scores, harness, usage_gate_used_percent=gate)):
        return None  # balanced unknown remains optimistic, as in the normal selector
    if allocation['strategy'] == 'capacity-aware' and score is not None and score > 0 and not capacity.is_gated(
            scores, harness, usage_gate_used_percent=gate):
        return None
    states = usage_states(jobs, models={harness: model or source.get('model')}, recheck=True)
    counts = attempt_counts(jobs, window=allocation.get('window', 30),
                            allocation=allocation, profile=profile)
    selected, _, _, _ = capacity.select(
        policy, states, counts, allocation.get('harness_order', []), scores,
        strategy=allocation['strategy'], usage_gate_used_percent=gate,
        preferred=capacity.preferred_for_depth(allocation, int(source.get('dispatch_depth', '1'))),
        affinity_weight=allocation.get('depth_affinity_weight', .5),
        headroom_exponent=allocation.get('usage_headroom_exponent', 1),
        harness_weights=effective_harness_weights(allocation),
    )
    if selected == harness:
        return None  # original all-gated recovery, quality bands and relief remain intact
    source_of_score = report['sources'].get(harness)
    return {'label': 'allocation-usage-gate',
            'until_epoch': capacity.gate_release_epoch(
                harness, source_of_score, usage_gate_used_percent=gate),
            'headroom': score, 'usage_gate_used_percent': gate,
            'capacity_source': source_of_score}


def _launcher_budget(command, source):
    from dispatch_lifecycle import (FOREGROUND_SCOPED, FOREGROUND_TIMEOUT_DEFAULT,
                                    FORWARDED_TERMINATION_GRACE, bounded_foreground_timeout,
                                    reconcile_launch_lifecycle)
    def option(name, default):
        value = default
        for index, token in enumerate(command):
            if token.startswith(name+'='):
                value = token.split('=', 1)[1]
            elif token == name and index+1 < len(command):
                value = command[index+1]
        return value
    requested = option('--launch-lifecycle', source.get('launch_lifecycle', 'detached'))
    foreground = reconcile_launch_lifecycle(requested).effective == FOREGROUND_SCOPED
    if not foreground:
        return False, LAUNCHER_TIMEOUT_SECONDS
    timeout = bounded_foreground_timeout(float(option('--foreground-timeout', FOREGROUND_TIMEOUT_DEFAULT)))
    return True, LAUNCHER_TIMEOUT_SECONDS + timeout + FORWARDED_TERMINATION_GRACE


def _candidate_unit_model(source, harness):
    if harness == source.get('harness'):
        return source.get('model')
    from model_profile import resolve_runtime_profile
    return resolve_runtime_profile(harness, source['model_profile'])[0]['model']


def _retry_model(source, kind):
    """The model the replacement will run: the source's own, except a frame-rule transition's lower one."""
    if kind != FRAME_CAPACITY:
        return None
    from model_profile import resolve_runtime_profile
    return resolve_runtime_profile(source.get('harness'), FRAME_TRANSITION['to'])[0]['model']


def _advance(jobs, aid, *, run=subprocess.run, authority_check=None, resume_capacity=False):
    """A bound runtime checkpoint, never a read-only observer, calls this.

    `resume_capacity` is set only by an explicit `start`: a usage-limit stop is replaced
    when the person resumes, never by a supervisor tick, so no loop of automatic launches exists.
    """
    rows = registry_rows(jobs)  # shared: read only; `claim` judges its own rows under the lock
    if aid not in rows:
        return {'state':'unavailable','reason':'replacement-source-missing'}
    fields, source = rows[aid]
    if recovery_delivery_state(jobs, aid) == "settled":
        if not resume_capacity:
            return {"state": "not-applicable"}
        if not _refusal_reselect(jobs, aid, source) and not _identity_refusal_reentry(
                jobs, Path(jobs).read_text().splitlines(), aid, allow_registered=True):
            return {"state": "not-applicable"}
    unit = source.get('capability') == 'unit'
    if unit and not resume_capacity:
        # Unit carriers deliver the pause. Only the route's normal start can advance it.
        return {'state': 'not-applicable'}
    kind = death_kind(fields, source, jobs=jobs)
    progress = route_authority.decide_continuation(action='replacement-progress', jobs=jobs,
        status=fields[1], metadata=source, facts={'kind': kind, 'resume_capacity': resume_capacity,
        'bound_carrier': authority_check is not None, 'registry_rows': rows,
        'completed_since': bool(kind) and stage_completed_since(jobs, fields, source)})
    if progress.state == 'advance':
        return advance(jobs, source['replacement_original_attempt_id'], run=run,
                       authority_check=authority_check, resume_capacity=resume_capacity)
    if progress.state == 'exhausted':
        return exhausted_attention(jobs, aid, source)
    if progress.state == 'not-applicable':
        parked = owner_parked_gate(jobs, aid) if source.get('note') == 'dead-worker-blocked' else None
        return {'state': 'not-applicable', 'parked_gate': parked} if parked else {'state': 'not-applicable'}
    if progress.state == 'capacity':
        return _capacity_wait(jobs, aid, source)
    try:
        if authority_check is None:
            _authorized(jobs, rows, source)
        elif authority_check(jobs, aid, source) is not True:
            raise DC.DispatchContractError('replacement-parent-identity-unproven')
        binding = source_binding(jobs, source)
        if not (binding and binding[1] in rows and (rows[binding[1]][0][1] not in {'open','running'}
                or rows[binding[1]][1].get('launch_claimed') == '1')):
            # Nothing is launched yet: limit, drift and cleanup are judged before anything durable is written.
            _, current_route = _route(jobs, aid, source)
            refused = refused_candidate(source) if kind in {"silent", "runtime"} else None
            if not resume_capacity and _fixed_provider_refusal(kind, source):
                # A direct replay has fixed launch inputs. Let the
                # caller see the failed pair before it chooses a new placement.
                return _provider_refusal_attention(source)
            try:
                restore = DC._route_module().restore_consumed_tombstones(current_route, jobs=Path(jobs))
                if restore.get("errors"):
                    print("capability-route: restore-consumed-tombstones error=" + ";".join(restore["errors"]),
                          file=sys.stderr)
            except Exception as exc:
                print(f"capability-route: restore-consumed-tombstones error={type(exc).__name__}:{exc}",
                      file=sys.stderr)
            moved = (route_authority.moved_owner_harness(current_route, launch_input(jobs, aid, source).get('harness'))
                     if source.get('worker_type') == 'owner' else None)
            if authority_check is not None and not resume_capacity and _network_down(source, moved):
                return {'state': 'needs-attention', 'reason': NETWORK_WAIT, 'source_attempt_id': aid,
                        'node': source.get('route_node') or '__owner__'}
            hold_source = {**source, 'harness': moved, 'model': None} if moved else source
            hold = None if refused and (unit or source.get("worker_type") == "owner") else _capacity_hold(
                jobs, hold_source, None if moved else _retry_model(source, kind),
                allow_frame_peer=(kind == "capacity" and source.get("worker_type") == "frame"))
            if unit:
                _settle_terminal_cleanup(jobs, rows, aid, source)
                fields, source = registry_rows(jobs)[aid]
                death_proof(fields, source, jobs=jobs)
            if hold:
                if unit and (pin := route_authority.sealed_pin_harness(current_route, worker_type=source['worker_type'])):
                    hold_source = {**source, 'harness': pin}
                return _capacity_wait(jobs, aid, hold_source, hold)
            if not unit:
                _settle_terminal_cleanup(jobs, rows, aid, source)
        record = claim(Path(jobs), aid, resume_capacity=resume_capacity)
        rows = _rows(Path(jobs).read_text().splitlines())
        source = rows[aid][1]
        replacement = record['replacement_attempt_id']
        if replacement in rows:
            replacement_fields, replacement_meta = rows[replacement]
            pinned = None
            if source.get('worker_type') == 'owner' and replacement_fields[1] in {'open', 'running'} and replacement_meta.get('launch_claimed') == '1':
                _, route = _route(jobs, aid, source)
                pinned = route_authority.sealed_pin_harness(route_authority.route_in_force(route), worker_type='owner')
            progress = route_authority.decide_continuation(action='replacement-progress', jobs=jobs,
                status=replacement_fields[1], metadata=replacement_meta, facts={'record': record, 'pin': pinned})
            if progress.state == 'advance':
                return advance(jobs, replacement, run=run, authority_check=authority_check,
                               resume_capacity=resume_capacity)
            if progress.state == 'exhausted':
                return exhausted_attention(jobs, replacement, replacement_meta)
            if progress.state in {'reused', 'running'}:
                return {'state': progress.state, 'attempt_id': replacement, 'record': record}
            if progress.state == 'not-applicable':
                return {'state': 'not-applicable', 'attempt_id': replacement, 'record': record}
            if not progress.allowed:
                return {'state': 'needs-attention', 'reason': progress.reason, 'attempt_id': replacement,
                        'harness': replacement_meta.get('harness'), 'requested_harness': pinned, 'detail': progress.detail,
                        'source_attempt_id': aid, 'node': source.get('route_node') or '__owner__'}
        replay = launch_input(jobs,aid,source)
        command = (_owner_command(jobs, record, source, replay) if source.get('worker_type') == 'owner'
                   else _command(jobs,record,source,replay))
        env = dict(os.environ)
        # The old launcher reservation/owner tuple is not a grant for its successor.
        for key in list(env):
            if key.startswith('AGENT_OWNER_ROUTE_') or key in {
                    DC.GOVERNOR_RESERVATION_ENV}:
                env.pop(key,None)
        if source.get('worker_type') == 'owner' and not source.get('route_file'):
            env.update(AGENT_OWNER_ROUTE_FILE=record['route_file'],
                       AGENT_OWNER_ROUTE_ID=record['route_id'],AGENT_OWNER_ROUTE_HASH=record['route_hash'])
        if source.get('worker_type') == 'owner':
            # The launch seam publishes the owner's producer binding only from the
            # route's own open cycle; the caller's environment is not that cycle.
            try:
                from artifact_producer import ProducerError, prepare_route_artifact_env
                env.pop('AGENT_ARTIFACT_PARENT_OUTPUT_DIR', None)  # SD-163: no stale source
                env.update(prepare_route_artifact_env(Path(record['route_file']), start=False,
                                                      jobs=Path(jobs)))
            except (ProducerError, OSError, ValueError):
                pass
        try:
            foreground, timeout = _launcher_budget(command, source)
            if (len(command) > 1 and Path(command[1]).name == 'dispatch-headless.py'
                    and replay['harness'] not in _current_launch_harnesses()):
                # launch_input/claim already bind this exact historical harness.
                print('policy_note=disabled-since-admission', file=sys.stderr)
            if foreground and run is subprocess.run:
                from dispatch_lifecycle import run_forwarding_termination
                completed = run_forwarding_termination(command, env=env, capture=True,
                                                      timeout=timeout, terminate_on_timeout=True)
            else:
                completed = run(command,env=env,text=True,capture_output=True,check=False,timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            # A slow disk after a usage-limit reset can hold the launcher past its budget.
            # The unclaimed successor row stays; the next `start` relaunches that same attempt.
            output = ''.join(part.decode(errors='replace') if isinstance(part, bytes) else str(part or '')
                             for part in (exc.stdout, exc.stderr))
            return {'state':'needs-attention','reason':'replacement-launch-timeout',
                    'attempt_id':replacement,'record':record,
                    'launcher_diagnostic':'\n'.join(output.splitlines()[-20:]),
                    'source_attempt_id':aid,'node':source.get('route_node') or '__owner__'}
        current = _rows(Path(jobs).read_text().splitlines()).get(replacement)
        if getattr(completed, 'received_signal', None) or getattr(completed, 'cleanup_incomplete', False):
            reason = ('replacement-launch-timeout' if getattr(completed, 'timed_out', False)
                      else 'replacement-launch-interrupted' if getattr(completed, 'received_signal', None)
                      else 'replacement-launch-output-incomplete')
            return {'state':'needs-attention','reason':reason,
                    'attempt_id':replacement,'record':record,
                    'cleanup_incomplete':bool(getattr(completed, 'cleanup_incomplete', False)),
                    'launcher_returncode':getattr(completed, 'returncode', None),
                    'launcher_stdout':getattr(completed, 'stdout', None),
                    'launcher_stderr':getattr(completed, 'stderr', None),
                    'source_attempt_id':aid,'node':source.get('route_node') or '__owner__'}
        if current and current[1].get('launch_claimed') == '1':
            return {'state':'running','attempt_id':replacement,'record':record}
        output = '\n'.join(str(getattr(completed, name, '') or '') for name in ('stdout', 'stderr'))
        diagnostic = dict(line.split('=', 1) for line in output.splitlines() if '=' in line)
        if diagnostic.get("reason") == PROVIDER_REFUSAL_NO_ALTERNATIVE and refused_candidate(source):
            return _provider_refusal_attention(source)
        if (source.get('worker_type') == 'owner' or unit) and diagnostic.get('reason') in {
                'no-eligible-candidate', 'no-eligible-route-evidence-candidate'}:
            # Use the ordinary selector's candidates. Only real limits on all of
            # them mean a pause; auth/unknown/policy failures keep their diagnostic.
            from dispatch_capacity_evidence import harness_hold
            candidates = [h for h in diagnostic.get('configured_candidates', '').split(',') if h]
            holds = [(h, harness_hold(jobs, h, model=(
                _candidate_unit_model(source, h) if unit else None), recheck=True)) for h in candidates]
            if holds and all(hold for _, hold in holds):
                harness, hold = min(holds, key=lambda item: item[1].get('until_epoch') or float('inf'))
                return _capacity_wait(jobs, aid, {**source, 'harness': harness}, hold)
        reason = ('pin-ignored-for-replacement' if diagnostic.get('reason') == 'pin-ignored-for-replacement'
                  else 'replacement-launch-pending')
        result = {'state':'needs-attention','reason':reason,
                'attempt_id':replacement,'record':record,'launcher_exit':completed.returncode,
                'launcher_diagnostic':'\n'.join(output.splitlines()[-20:]),
                'source_attempt_id':aid,'node':source.get('route_node') or '__owner__'}
        if completed.returncode in {64, 73} and reason == 'replacement-launch-pending':
            # Only the final structured check can establish this returned refusal;
            # selection traces and an earlier failed check are not its result.
            final_check = {}
            for line in output.splitlines():
                key, separator, value = line.partition('=')
                if separator and key == 'check':
                    final_check = {'check': value}
                elif separator and final_check and key in {'reason', 'detail', 'attempt_id'}:
                    final_check[key] = value
            # A refusal before this exact attempt started (its own row closed never-launched,
            # the same parent) keeps the existing wait its reason names; anything else stays pending.
            proven = (completed.returncode == 73 and final_check.get('check') == 'failed'
                      and final_check.get('reason') in {'admission-busy', 'handover-unreadable'}
                      and final_check.get('attempt_id', replacement) == replacement
                      and current and never_started(current[0][1], current[1]))
            try:
                proven = proven and route_authority.replacement_parent_matches(source, current[1], jobs, lineage=True)
            except DC.DispatchContractError:
                proven = False  # the parent cannot be read now: the current judgment (launch pending) waits
            refusal = final_check.get('reason') if proven else None
            if (completed.returncode == 64 and final_check.get('check') == 'failed'
                    and final_check.get('reason') == 'headless-main-session-only-model'):
                result.update(
                    reason=final_check['reason'],
                    next_step='The launcher returned headless-main-session-only-model. '
                        'The existing parent/controller retains recovery responsibility: '
                        'address this model-eligibility restriction through the ordinary launch path '
                        'before resuming the same replacement claim.')
                if 'detail' in final_check:
                    result['detail'] = final_check['detail'][:240]
            elif refusal == 'handover-unreadable':
                wait = route_authority.lineage_unreadable_wait(current[1], jobs)
                result.update(reason=wait.reason, next_action=wait.next_action,
                              retry_when=wait.retry_when, detail=wait.detail[:240])
            elif refusal == 'admission-busy' and source.get('worker_type') == 'owner':
                result.update(reason='owner-launch-not-started', required_action='resume-later',
                              launch_reason=refusal, next_step='The owner did not start (admission-busy); '
                              'nothing ran and nothing failed. Run resume_command again later (after about '
                              'a minute); it starts the owner again.')
            elif refusal == 'admission-busy' and (source.get('worker_type') == 'frame' or unit):
                # The wake rechecks this route, but a never-started frame/unit
                # replacement is not itself relaunched by the current start path.
                result.update(reason='replacement-launch-not-started', required_action='resume-later',
                              launch_reason=refusal, next_step='The replacement did not start (admission-busy); '
                              'nothing ran. The route can be checked again later; the refused replacement '
                              'will not automatically restart, and a new compose may be needed.')
        return result
    except (DC.DispatchContractError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        reason = getattr(exc,'reason','replacement-observation-unavailable')
        if reason == 'automatic-replacement-exhausted':
            family_record = None
            binding = source_binding(jobs, source)
            family = binding[0] if binding else source.get('replacement_family_id')
            if family:
                # The exact existing claim owns the allowance. A corrected FAIL
                # may belong to an ordinary family, so do not reconstruct it as a pause.
                digest = binding[2] if binding else source.get('replacement_claim_digest')
                family_record = _check_record(_read(_record_path(jobs, family)), family,
                                             {'replacement_claim_digest': digest or None})
            elif not _budget_exhausted(jobs, source, capacity=kind in PAUSE_KINDS):
                _, route = _route(jobs, aid, source)
                logical = _logical_key(route, source)
                if kind in PAUSE_KINDS:
                    logical = {**logical, 'after_capacity': aid}
                family_record = _check_record(_read(_record_path(jobs,_digest(logical))),_digest(logical))
            return exhausted_attention(jobs, aid, source, family_record=family_record)
        result = {'state':'needs-attention','reason':reason,'source_attempt_id':aid,
                  'node': source.get('route_node') or '__owner__'}
        if ((reason.startswith('replacement-') or reason == 'pin-ignored-for-replacement'
                or getattr(exc, 'retry_when', '')) and getattr(exc,'detail',reason) != reason):
            result['detail'] = str(exc.detail)[:240]  # a typed wait names its record and cause
        elif not isinstance(exc, DC.DispatchContractError):
            result['detail'] = f'{type(exc).__name__}: {exc}'[:240]
        if read_failed(exc):
            result['read_failed'] = True
        result.update(getattr(exc,'live',None) or {})
        result.update(getattr(exc,'completion',None) or {})
        if getattr(exc, 'retry_when', ''):
            result.update(next_action=exc.next_action, retry_when=exc.retry_when)
        elif getattr(exc, 'next_step', ''):
            result['next_step'] = exc.next_step
        return result


def _retire_source_notice(jobs, aid):
    """The launched successor owes the parent the result, so its source's failure notice ends here."""
    import dispatch_pending_delivery as PD
    try:
        meta = _rows(registry_text(jobs))[aid][1]
        if meta.get('parent_sid') and meta.get('delivery_id'):
            PD.retire_replaced(Path(jobs).resolve(strict=True).parent, meta['parent_sid'],
                               meta['delivery_id'], jobs=jobs)
    except (KeyError, OSError, ValueError, PD.PendingDeliveryError, DC.DispatchContractError):
        pass  # The next carrier's claim makes the same judgment.


def advance(jobs, aid, *, run=subprocess.run, authority_check=None, resume_capacity=False):
    """Run the existing controller and settle only conclusive duty refusals."""
    result = _advance(jobs, aid, run=run, authority_check=authority_check,
                      resume_capacity=resume_capacity)
    if result.get('state') in {'running', 'reused'}:
        _retire_source_notice(jobs, aid)
    if result.get('state') == 'needs-attention':
        reason = result.get('reason', '')
        diagnostic = dict(
            line.split('=', 1) for line in result.get('launcher_diagnostic', '').splitlines()
            if '=' in line
        )
        definitive = (
            reason in {
                'replacement-human-gate-pending',
                'replacement-workflow-not-open',
                'replacement-observation-changed',
                'pin-ignored-for-replacement',
                PROVIDER_REFUSAL_NO_ALTERNATIVE,
            }
            or diagnostic.get('reason') in {
                'replacement-registration-refused',
                'replacement-launch-refused',
                'replacement-spawn-refused',
            }
        )
        if definitive:
            for source in {aid, result.get('source_attempt_id') or aid}:
                _settle_recovery_attention(jobs, source, result)
    return result


def _claim_for_binding(jobs, source, binding):
    family, replacement, digest = binding
    record = _check_record(_read(_record_path(jobs, family)), family,
                           {'replacement_claim_digest': digest or None})
    if (record['original_attempt_id'] != source['attempt_id']
            or record['replacement_attempt_id'] != replacement):
        raise DC.DispatchContractError('replacement-lineage-unproven', source['attempt_id'])
    return record


def _require_replacement_target(jobs, source, target, record):
    prior = source['attempt_id']
    if (target.get('replacement_claim_digest') != _digest(record)
            or target.get('replacement_family_id') != record['family_id']
            or target.get('automatic_retry_of') != prior
            or target.get('replacement_original_attempt_id') != prior
            or not route_authority.replacement_parent_matches(source, target, jobs, lineage=True)
            or any(target.get(key) != source.get(key) for key in ('worker_type', 'dispatch_depth'))):
        raise DC.DispatchContractError('replacement-lineage-unproven', target['attempt_id'])


def _replacement_projection(jobs, attempts):
    """One checked walk supplies both current projection and launched history."""
    rows = registry_rows(jobs)
    effective = set(attempts)
    projected = []
    history = {}
    for aid in sorted(attempts):
        if aid not in rows:
            continue
        history[aid] = {aid}
        current = aid
        last_launched = aid
        seen = {aid}
        chain = [aid]
        first = None
        root_edge = None
        while current in rows:
            _, source = rows[current]
            binding = source_binding(jobs, source)
            if not binding or not binding[0] or not binding[1]:
                break
            family, replacement, claim_digest = binding
            record = _claim_for_binding(jobs, source, binding)
            _no_competing_successor(rows, current, replacement)
            if replacement not in rows:
                break  # A durable claim alone is not a launch receipt.
            _, target = rows[replacement]
            _require_replacement_target(jobs, source, target, record)
            if replacement in seen:
                raise DC.DispatchContractError('replacement-lineage-cycle', replacement)
            if root_edge is None:
                root_edge = {'original_attempt_id': aid, 'replacement_attempt_id': replacement,
                             'family_id': family, 'claim_digest': _digest(record)}
            seen.add(replacement)
            chain.append(replacement)
            current = replacement
            if target.get('launch_started') == '1':
                last_launched = replacement
                history[aid].add(replacement)
                if first is None:
                    first = dict(root_edge)
            elif not never_started(rows[replacement][0][1], target):
                # Open, legacy, and unobservable reservations remain the current
                # owner. Only an exact terminal never-launched row can be skipped.
                break
        if first is not None:
            effective.discard(aid)
            effective.add(last_launched)
            projected.append((chain, {**first, 'replacement_attempt_id': last_launched}))
    covered = {attempt for chain, _edge in projected for attempt in chain[1:]}
    mapping = [edge for chain, edge in projected if chain[0] not in covered]
    return effective, mapping, history


def effective_attempts(jobs, attempts):
    """Project each input slot to its final launched successor, if any.

    Every hop is checked against its immutable claim and registry row. The
    receipt stays bounded to one original-to-final projection per slot; the
    first edge's family and digest retain the historical receipt contract.
    A claim, registration, or launch reservation without ``launch_started``
    is not execution and cannot take delivery of the source failure.
    """
    effective, mapping, _history = _replacement_projection(jobs, attempts)
    return effective, mapping


def verified_replacement_history(jobs, source_attempt_id):
    """Origin and proven-launched replacements, not current effect authority.

    The entire available chain uses the same claim/row checks as the current
    projection. An unlaunched reservation is not historical execution; the
    origin retains the caller's separate recorded-owner identity checks.
    """
    _effective, _mapping, history = _replacement_projection(jobs, {source_attempt_id})
    return frozenset(history.get(source_attempt_id, ()))


def verified_unit_turn_claims(jobs, attempt_id):
    """The unit turn's original row and launched claims up to this attempt, oldest first."""
    from unit_continue import turn_of
    rows = registry_rows(jobs)
    target = rows[attempt_id][1]
    claims, seen = [], {attempt_id}
    while (prior := target.get('replacement_original_attempt_id')):
        aid = target['attempt_id']
        if prior in seen:
            raise DC.DispatchContractError('replacement-lineage-cycle', aid)
        source = rows[prior][1]
        scope = ('capability', 'route_id', 'route_hash', 'route_node')
        binding = source_binding(jobs, source)
        if (not binding or binding[1] != aid or target.get('continues_attempt_id') != prior
                or any(source.get(key) != target.get(key) for key in scope)
                or turn_of(source) != turn_of(target) or target.get('launch_started') != '1'):
            raise DC.DispatchContractError('replacement-lineage-unproven', aid)
        record = _claim_for_binding(jobs, source, binding)
        _require_replacement_target(jobs, source, target, record)
        if (any(record[key] != target.get(key) for key in ('route_id', 'route_hash'))
                or record['logical_node'].get('node') != target.get('route_node')):
            raise DC.DispatchContractError('replacement-lineage-unproven', aid)
        claims.append(record)
        seen.add(prior)
        target = source
    return target, list(reversed(claims))


def advance_batch(jobs, attempts, *, authority_check=None, run=subprocess.run, resume_capacity=False):
    """Runtime-only checkpoint; no model turn or new polling service."""
    jobs_path = Path(jobs)
    if not attempts:
        return set(), [], []
    try:
        view = registry_view(jobs_path)
    except OSError:
        view = None
    attention = []
    needs_projection = False
    for aid in sorted(attempts):
        if view is not None:
            records = view.completion_attempt_records(aid)
            if len(records) == 1:
                record = records[0]
                metadata = record.completion_metadata()
                if _failed_owner_with_baseline(record.status, metadata) and metadata.get('delivery_intent') == '1':
                    from dispatch_completion_join import ensure_completion_record
                    ensure_completion_record(jobs_path, aid, {})
                has_lineage = bool(source_binding(jobs_path, metadata) or any(
                    metadata.get(key) for key in (
                        "replacement_original_attempt_id", "replacement_family_id",
                        "replacement_attempt_id", "replacement_claim_digest")))
                if (record.status in {"open", "running"} and not has_lineage
                        and death_kind(list(record.fields), metadata, jobs=jobs_path) is None):
                    # A live exact attempt with no replacement evidence has no
                    # replacement work. The completion join already performed
                    # its fresh process/recipient checks for this checkpoint.
                    continue
                needs_projection = True
        step=advance(jobs,aid,authority_check=authority_check,run=run,resume_capacity=resume_capacity)
        if step.get('state')=='needs-attention':
            attention.append(step)
        else:
            needs_projection = True
    if not needs_projection:
        return set(attempts), [], attention
    effective,mapping=effective_attempts(jobs,attempts)
    return effective,mapping,attention


def adopt_receipt(jobs, original_attempts, receipt):
    """A supervisor accepts only the registry-bound mapping, never a free ID."""
    mapping=receipt.get('replacement_lineage') or []
    if not mapping:
        return set(original_attempts),set()
    effective,expected=effective_attempts(jobs,set(original_attempts))
    if mapping!=expected:
        raise DC.DispatchContractError('replacement-receipt-lineage-mismatch')
    children={child.get('attempt_id') for child in receipt.get('children',[])}
    if children!=effective and not (receipt.get('state') == 'watch-expired' and not children):
        raise DC.DispatchContractError('replacement-receipt-attempt-mismatch')
    return effective,{row['original_attempt_id'] for row in mapping}


def exhausted_attention(jobs, aid, meta, *, family_record=None):
    result={'source_attempt_id':aid,'state':'needs-attention',
            'reason':'automatic-replacement-exhausted',
            'node':meta.get('route_node') or '__owner__',
            'failure':meta.get('note') or meta.get('failure_class') or 'terminal-failure'}
    family=meta.get('replacement_family_id') or (family_record or {}).get('family_id')
    if family:
        record=_check_record(_read(_record_path(jobs,family)),family)
        if (record['logical_node']['node'] != (meta.get('route_node') or '__owner__')
                and meta.get('worker_type') != 'owner'):
            raise DC.DispatchContractError('replacement-lineage-unproven')
        if record['replacement_attempt_id']==aid:
            _once(_directory(jobs)/'attention'/(family+'.json'), result)
        proof={'family_id':family,'claim_digest':_digest(record)}
    elif _budget_exhausted(jobs,meta):
        proof={'legacy_budget_exhausted':True}
    else:
        raise DC.DispatchContractError('replacement-exhaustion-unproven')
    _once(_directory(jobs)/'attention/by-source'/(_id(aid)+'.json'),
          {'attention':result,'proof':proof})
    return result


def validate_attention(jobs, attention, *, allowed_attempts=None):
    """Validate diagnostic association; this never grants execution authority."""
    if not isinstance(attention, list):
        raise DC.DispatchContractError('replacement-attention-invalid')
    rows = _rows(Path(jobs).read_text().splitlines())
    for item in attention:
        if not isinstance(item, dict):
            raise DC.DispatchContractError('replacement-attention-invalid')
        aid = item.get('source_attempt_id')
        if aid not in rows:
            raise DC.DispatchContractError('replacement-attention-source-missing')
        if allowed_attempts is not None and aid not in allowed_attempts:
            raise DC.DispatchContractError('replacement-attention-scope-mismatch')
        fields, meta = rows[aid]
        reason = item.get('reason')
        if (fields[1] not in {'done','cancelled','killed'} or DC.verdict_pass(meta)
                or item.get('state') != 'needs-attention'
                or item.get('node') != (meta.get('route_node') or '__owner__')
                or not isinstance(reason, str) or not re.fullmatch(r'[a-z0-9][a-z0-9:-]{0,159}', reason)):
            raise DC.DispatchContractError('replacement-attention-invalid')
        if reason == 'automatic-replacement-exhausted':
            saved = _read(_directory(jobs)/'attention/by-source'/(_id(aid)+'.json'))
            if not saved or saved.get('attention') != item:
                raise DC.DispatchContractError('replacement-attention-drift')
            proof = saved.get('proof') or {}
            family = proof.get('family_id')
            if family:
                record = _check_record(_read(_record_path(jobs,family)),family)
                if proof.get('claim_digest') != _digest(record):
                    raise DC.DispatchContractError('replacement-attention-lineage-invalid')
            elif not proof.get('legacy_budget_exhausted') or not _budget_exhausted(jobs,meta):
                raise DC.DispatchContractError('replacement-attention-lineage-invalid')
    return [{key: (str(item[key])[:240] if key == 'failure' else item[key])
             for key in ('source_attempt_id','state','reason','node','failure') if key in item}
            for item in attention]


def recovery_instructions(args):
    """Fresh rendering adds resume context without modifying the sealed raw task."""
    brief = os.environ.pop('AGENT_DISPATCH_RETRY_BRIEF', '')
    prior = getattr(args, 'automatic_retry_of', None)
    record = None
    if prior:
        jobs = Path(args.jobs_path)
        index = source_reservation(jobs, prior)
        if index:
            record = _check_record(_read(_record_path(jobs, index['family_id'])),index['family_id'])
            if record['replacement_attempt_id'] != args.attempt_id:
                raise DC.DispatchContractError('replacement-instructions-binding-mismatch')
            # The caller's environment is transient; replay guidance from the
            # original digest-checked input, just like its raw task.
            source = _rows(jobs.read_text().splitlines())[prior][1]
            brief = launch_input(jobs, prior, source).get('retry_brief', brief)
    args.replacement_retry_brief = brief
    retry_context = ('\n\n## Batch leg / retry brief\n' + brief + '\n') if brief else ''
    stage_progress = ''
    if prior and getattr(args, 'worker_type', '') == 'stage':
        try:
            progress_lines = Path(args.jobs_path).read_text(encoding='utf-8', errors='replace').splitlines()
            progress_rows = _rows(progress_lines)
            if prior in progress_rows:
                source_fields, source_meta = progress_rows[prior]
                stage_progress = _stage_progress_block(
                    Path(args.jobs_path), prior, source_fields, source_meta, progress_lines)
        except (OSError, ValueError, DC.DispatchContractError):
            stage_progress = ('\n\n## Observed prior-attempt progress\n'
                              f'- predecessor {prior} could not be read; no progress was inferred.\n')
    if not record or getattr(args, 'worker_type', '') != 'owner':
        return retry_context + stage_progress
    lines = jobs.read_text(encoding='utf-8', errors='replace').splitlines()
    source = _rows(lines)[prior][1]
    _route_path, route = _route(jobs, prior, source)
    current_reuse = _reuse_snapshot(jobs, route, lines, proof=record.get('proof'), pinned=record['reuse'])
    if not _reuse_preserved(record['reuse'], current_reuse):
        raise DC.DispatchContractError('replacement-reuse-evidence-drift')
    completed = ', '.join(str(row['node']) for row in current_reuse['completed']) or '(none)'
    invalidated = ', '.join(str(row['node']) for row in current_reuse.get('invalidated', [])
                            if not _unsettled_resource_row(row))
    unfinished = ', '.join(str(row['node']) for row in current_reuse.get('invalidated', [])
                           if _unsettled_resource_row(row))
    pending = ', '.join(str(node) for node in current_reuse.get('pending', [])) or '(none)'
    source_fields, source = _rows(lines)[prior]
    kind = death_kind(source_fields, source, jobs=jobs, lines=lines)
    # A reply can arrive after an observed claim was saved and before this prompt is rendered.
    observed_claim = (record.get('proof') or {}).get('death_kind') == OBSERVED
    late_correction = observed_claim and kind == CORRECTED
    if observed_claim and not late_correction:
        kind = OBSERVED
    proof = record['proof']
    unchanged = _is_unchanged_failure(record)
    fix = kind == CORRECTED and not observed_claim and proof.get('source_result') == 'FAIL'
    if fix:
        opening = (f'The previous owner {prior} ended FAIL and a person approved a fix for it; this continues '
                   f'the same work on the existing route {record["route_id"]}.\n')
    elif unchanged:
        opening = (f'The previous owner {prior} ended FAIL without changing source. Report: {proof["handoff"]}\n'
                   'If something outside your scope must be resolved, return BLOCKED and name it. '
                   'Otherwise continue the approved work to completion.\n')
    elif kind == CORRECTED:
        ended = ('exited before settlement and received a correction'
                 if record['proof'].get('source_result') == 'EXITED' else
                 'ended with a handoff-format error and received an answer'
                 if record['proof'].get('source_result') == 'CONTRACT' else
                 'ended BLOCKED and a person has answered it')
        opening = (f'The previous owner {prior} {ended}; this continues '
                   f'the same work on the existing route {record["route_id"]}.\n')
    elif kind == OBSERVED:
        ended = ('ended with a handoff-format error' if proof.get('source_result') == 'CONTRACT'
                 else 'ended PASS with declared stages undone' if proof.get('source_result') == 'INCOMPLETE'
                 else 'ended BLOCKED')
        where = (f'its report {proof["handoff"]}' if proof.get('handoff')
                 else f'its log {proof.get("log_file", "")}')
        if proof.get('source_result') == 'INCOMPLETE':
            undone = route_authority.unfinished_pass_owner(source_fields[1], source, jobs)
            opening = (f'The previous owner {prior} {ended} and no person has answered. What follows is what the '
                       f'runtime observed, not an answer or an approval: its original PASS result stays as it is, '
                       f'{where}, completed stages {completed}, stages still pending {pending}'
                       + (f', missing completion evidence {json.dumps(undone, sort_keys=True)}' if undone else '')
                       + f'. Finish the pending stages on the existing route {record["route_id"]}; completed '
                       'stages are not rerun and this runtime does not turn the PASS into a completion. '
                       'Runtime fact: this is the one continuation made without a person; a stage that '
                       'cannot proceed and ends BLOCKED with its actual blocker named is handed to a person.\n')
        else:
            opening = (f'The previous owner {prior} {ended} and no person has answered. What follows is what the '
                       f'runtime observed, not an answer or an approval: the original result and {where}. '
                       f'Read it, then decide the next step within the approved scope; this continues the same '
                       f'work on the existing route {record["route_id"]}. If it stopped on a Hearting refusal '
                       '(for example target-identity-unverified, resource-route-body-conflict or '
                       'reviewed-evidence-revision-not-admitted), observe again whether that refusal still '
                       'holds before acting. Runtime fact: this is the one continuation made without a '
                       'person; a BLOCKED end from it is handed to a person with the question it names.\n')
    elif kind == 'capacity':
        opening = f'The previous attempt {prior} stopped at a usage limit; this resumes it on the existing route {record["route_id"]}.\n'
    elif kind == 'unlaunched':
        opening = f'The previous attempt {prior} never started (its launcher stopped before spawning); this starts the same work on the existing route {record["route_id"]}.\n'
    else:
        opening = f'You replace exact-dead attempt {prior} once, on the existing route {record["route_id"]}.\n'
    answers = _approved_fix_answers(record, jobs) if fix else []
    check_fix = fix and bool(answers)
    rerun = ('Rerun the stage that makes the approved fix and every check after it; reuse everything '
             'else. ' if check_fix else
             'Continue only unfinished work. Do not rerun completed nodes, successful siblings, or completed prefixes. ')
    fresh = [str(row['node']) for row in current_reuse.get('invalidated', [])
             if row.get('reopened') == ANSWERED_FAIL_REOPEN and row.get('attempt_id') not in answers]
    if fresh:
        rerun += ('The approved fix answers the FAIL result of ' + ', '.join(fresh) + ': run '
                  + ('it' if len(fresh) == 1 else 'each of them') + ' again from the start on the '
                  'corrected input as a fresh check, not a closure-check of that result; its earlier '
                  'FAIL stays as history. ')
    text = '\n\n## Verified recovery context\n' + opening
    if not unchanged or completed != '(none)' or invalidated or unfinished:
        text += (f'Reuse the existing cycle {record["reuse"]["cycle_id"]} and completion evidence for: {completed}.\n'
                 + (f'Reopen these stages because their former result is historical: {invalidated}.\n'
                    if invalidated else '')
                 + (f'Continue these resource stages from their existing run records; their runs have not '
                    f'settled as succeeded, so the marker beside each is not their result: {unfinished}.\n'
                    if unfinished else '')
                 + _reopened_outputs_note(route, current_reuse.get('invalidated', []), jobs)
                 + f'Unfinished route stages: {pending}.\n'
                 + rerun +
                 'Keep existing human answers and gate releases; do not ask the same scope again. '
                 'Preserve the original failure and report any second failure as needs-attention.\n')
    git_dir = ''
    if route.get('cwd'):
        try:
            probe = subprocess.run(['git', '-C', str(route['cwd']), 'rev-parse', '--git-dir'],
                                   text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   check=False, timeout=5)
            if probe.returncode == 0:
                git_dir = probe.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            git_dir = ''
    if git_dir:
        git_path = Path(git_dir)
        if not git_path.is_absolute():
            git_path = Path(route['cwd']) / git_path
        if (git_path / 'MERGE_HEAD').is_file():
            text += ('A merge is in progress in the bound worktree. Observe it and retain responsibility '
                     'for the existing route. Leave the merge, source files, and index untouched; do not '
                     'start stages, commit, or publish until the merge is settled.\n')
    preserved = (record.get('proof') or {}).get('preserved_resources', [])
    if preserved:
        text += ('Registered payloads from the previous owner are preserved under their existing '
                 'run records. Continue supervising those runs; do not relaunch a resource node '
                 'because its owner changed. Inspect these records for their current identities '
                 'and state; this list is not completion or launch authority.\n')
        for resource in preserved:
            text += ('- ' + resource['kind'] + ' ' + resource['run_id'] + ': '
                     + (resource.get('registry') or resource.get('record') or '') + '\n')
    if check_fix:
        text += ('The failed checks this fix answers ('
                 + ', '.join(answers) +
                 ') each get one more verdict round (closure-check) once the fix is in; there is no '
                 'further round after it.\n')
    # A replacement that never started showed its answers and gate to no model,
    # so the attempt that takes its place carries them as they were.
    carried = _unstarted_replacement_claim(jobs, prior) if kind == 'unlaunched' else None
    carried_proof = (carried or {}).get('proof') or {}
    if not (carried_proof.get('parked_gate') or carried_proof.get('death_kind') == CORRECTED):
        carried = None
    pinned_continuation = (record.get('proof') or {}).get('carried_continuation')
    if pinned_continuation:
        if (carried is None
                or pinned_continuation.get('attempt_id') != carried.get('original_attempt_id')
                or pinned_continuation.get('family_id') != carried.get('family_id')
                or pinned_continuation.get('claim_digest') != _digest(carried)
                or carried_proof.get('death_kind') != CORRECTED):
            raise DC.DispatchContractError('replacement-lineage-unproven', prior)
        _correction_context(jobs, carried['original_attempt_id'], carried_proof)
        carried_proof = {**carried_proof, 'corrections': pinned_continuation.get('corrections') or []}
    if carried is not None:
        text += (f'{prior} was itself the continuation of {carried["original_attempt_id"]}; '
                 'what that continuation was given follows.\n')
    # Every answer an earlier owner of this lineage was given stays binding for the work:
    # the replacement seals the whole list once and renders it so the owner and its
    # children read the same list from the same launch input.
    lineage = _correction_lineage_refs(jobs, prior, lines,
                                       skip_launch=prior if carried is not None else None)
    if lineage:
        if not hasattr(args, 'child_correction_refs'):
            args.child_correction_refs = []
        args.child_correction_refs[:0] = lineage
        from dispatch_owner_input import child_correction_text
        text += child_correction_text(jobs, prior, source, lineage)
    for claim, answered in ((record, prior), (carried, carried and carried['original_attempt_id'])):
        proof = carried_proof if claim is carried and pinned_continuation else (claim or {}).get('proof') or {}
        if proof.get('parked_gate'):
            text += _gate_context(jobs, claim)
        if proof.get('death_kind') == CORRECTED or (claim is record and late_correction):
            if claim is carried:
                ended = ('ended with a handoff-format error and received an answer'
                         if proof.get('source_result') == 'CONTRACT' else
                         'ended BLOCKED and a person has answered it')
                text += (f'The owner {answered} {ended}; '
                         'that answer is for this work.\n')
            if not hasattr(args, 'child_correction_refs'):
                args.child_correction_refs = []
            text += _correction_context(jobs, answered, proof, args.child_correction_refs)
    return text + ('' if unchanged else CONTINUATION_WAIT_NOTE) + retry_context


def _gate_context(jobs, record):
    gate = record['proof']['parked_gate']
    from parent_next_directive import entrypoint
    read = shlex.join([sys.executable, entrypoint(ROOT, 'utilities/workflow-supervisor.py'), 'await-release',
                       '--route', record['route_file'], '--gate', gate, '--jobs', str(jobs),
                       '--max', '0', '--answers-out']) + ' <file>'
    return (f'The original owner stopped at human gate {gate} (raise epoch {record["proof"].get("gate_epoch")}); '
            'a person released it with proceed. '
            f'Read the recorded answers with: {read} '
            f'Do not raise {gate} again. Continue from the node it gated through the remaining declared stages.\n')


def _unstarted_replacement_claim(jobs, aid):
    """The claim that created replacement ``aid``, when ``aid`` closed before it spawned;
    through a run of such replacements, the first source row that actually ran."""
    try:
        rows = _rows(Path(jobs).read_text().splitlines())
    except (OSError, DC.DispatchContractError):
        return None
    seen = set()
    while aid not in seen:
        seen.add(aid)
        row = rows.get(aid)
        if row is None:
            return None
        fields, meta = row
        family = meta.get('replacement_family_id', '')
        if (not meta.get('replacement_original_attempt_id')
                or not never_started(fields[1], meta)
                or not re.fullmatch(r'[0-9a-f]{64}', family)):
            return None
        claim = _check_record(_read(_record_path(jobs, family)), family)
        original = rows.get(claim.get('original_attempt_id'))
        if (claim['replacement_attempt_id'] != aid
                or meta.get('automatic_retry_of') != claim.get('original_attempt_id')
                or meta.get('replacement_claim_digest') != _digest(claim)
                or original is None
                or not route_authority.replacement_parent_matches(original[1], meta, jobs, lineage=True)
                or any(meta.get(key) != original[1].get(key) for key in ('worker_type', 'dispatch_depth'))):
            return None
        original_id = claim['original_attempt_id']
        original_fields, original_meta = original
        if not never_started(original_fields[1], original_meta):
            return claim
        # The launch fence on the source row owns execution truth. Legacy
        # claims may have recorded `silent` before the successor's
        # never-launched disposition was settled.
        aid = original_id
    return None


def _correction_lineage_refs(jobs, prior, lines, skip_launch=None):
    """Correction refs every earlier owner of the replacement lineage holds, oldest first.

    Walks the lineage `taken_over_turn` follows (`automatic_retry_of` /
    `replacement_original_attempt_id`, at most 16 links) and collects, per earlier
    owner, its sealed launch `correction_refs` and the route-parent corrections its
    receipt recorded as delivered, so the replacement seals the whole list once and
    its children keep what every generation was given. `skip_launch` drops one
    owner's launch refs: a carried never-started predecessor's are exactly the
    carried answers the framed correction section renders and seals itself."""
    from dispatch_owner_input import _path, correction_receipt, correction_refs
    rows = _rows(lines)
    chain, seen, attempt = [], set(), prior
    while attempt and attempt not in seen and len(seen) < 16:
        seen.add(attempt)
        row = rows.get(attempt)
        if row is None:
            break
        chain.append((attempt, row[1]))
        attempt = row[1].get('automatic_retry_of') or row[1].get('replacement_original_attempt_id')
    refs, known = [], set()

    def add(items):
        for ref in items:
            if tuple(ref) not in known:
                known.add(tuple(ref))
                refs.append(ref)

    for attempt, meta in reversed(chain):   # oldest first
        path = _path(jobs, attempt)
        if meta.get('replacement_input_digest') and attempt != skip_launch:
            try:
                add(launch_input(jobs, attempt, meta).get('correction_refs') or [])
            except (OSError, ValueError):
                add([[str(_directory(jobs) / 'inputs' / (attempt + '.json')), "", ""]])
        value = correction_receipt(path)
        if value.get('schema_version') == 1 and value.get('attempt_id') == attempt:
            add(correction_refs(path, [item for item in value.get('requests', [])
                                       if item.get('from_route_parent') is True
                                       and item.get('state') in ('accepted', 'turn-completed')]))
    return refs


def _correction_context(jobs, prior, proof, refs=None):
    """All currently unconsumed answers, after verifying the claim's pinned floor."""
    from dispatch_owner_input import OwnerInput, _path, correction_refs, retained, unreadable_corrections
    path, unreadable = _path(jobs, prior), set()
    receipt = retained(jobs, prior, full=True, unreadable=unreadable)
    # A claim that pinned answers must still be checked against them: an unreadable
    # record cannot prove its digests, so it drifts exactly like a changed one.
    if unreadable and not (proof.get('corrections') or []):
        if refs is not None:
            refs.append([str(path), "", ""])
        return unreadable_corrections(unreadable)
    kept = {item['id']: item for item in receipt}
    seen = {}
    for pinned in proof.get('corrections') or []:
        item = kept.get(pinned.get('id'))
        if item is None or item['digest'] != pinned.get('digest'):
            raise DC.DispatchContractError('replacement-correction-drift', str(pinned.get('id')))
    items = []
    for item in receipt:
        old = seen.get(item['id'])
        if old is not None:
            if old != item['digest']:
                raise DC.DispatchContractError('replacement-correction-drift', str(item['id']))
            continue
        seen[item['id']] = item['digest']
        items.append(item)
    if refs is not None:
        refs.extend(correction_refs(path, [item for item in items if item.get("from_route_parent") is True]))
    handoff = proof.get('handoff')
    if proof.get('source_result') == 'EXITED':
        return ('The previous owner exited before settlement. The correction below names the remaining work; '
                'preserve completed checks and continue the existing route.' + OwnerInput.text(items) + '\n')
    if proof.get('source_result') == 'CONTRACT':
        return ('The previous owner\'s final result had a handoff-format error. The answer below gives the '
                'direction for continuing the existing route; preserve completed work and checks.'
                + OwnerInput.text(items) + '\n')
    answer = ('The answer below is the fix a person approved for the failure it reported. Treat it as '
              'given: do not ask for it again; apply it, then continue through the remaining declared stages.'
              if proof.get('source_result') == 'FAIL' else
              'The answer below is the reply to what it was waiting for (for example an approval it asked '
              'for). Treat it as given: do not ask for it again, and continue from where the previous '
              'owner stopped through the remaining declared stages.')
    if proof.get('fallback_nodes'):
        answer += (' The following checks have no registered rounds left: '
                   + ', '.join(proof['fallback_nodes'])
                   + '. Use their existing owner-inline/native fallback and finish disposition and reporting; '
                     'preserve earlier FAILs and do not register another check round.')
    return ((f'The previous owner reported why it stopped in {handoff}. ' if handoff else '')
            + answer + OwnerInput.text(items) + '\n')
