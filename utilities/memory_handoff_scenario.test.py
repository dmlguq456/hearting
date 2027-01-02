#!/usr/bin/env python3
"""Replay one synthetic preference through isolated Hearting surfaces.

No model is launched. All commands use a fresh environment and private state.
A wrapper refusal is evidence, not an invented delivered prompt.
"""
from __future__ import annotations

import os, sys  # noqa: E401
import pwd
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import uuid

ROOT = Path(os.environ.get('SCENARIO_SOURCE_ROOT') or Path(__file__).resolve().parents[1]).resolve()
FIRST = 'Date column first.'
LAST = 'Date column last.'
THIRD = 'Date column second.'
SPOKEN = 'Please put the date in the last column from now on.'
TOPICS = ['field:docs', 'unit:editorial/write', 'unit:editorial/report']
SUBJECT = 'leg2-table-date-column'
BRIEF = 'Prepare a concise document from the supplied information.'
COMMON = 'Common correction: use a concise tone.'
CANARIES = ['maker-only-id-972c', 'maker-only-title-972c', 'maker-only-body-972c', 'maker-only-path-972c']

# This helper runs in a separate interpreter, with the same completely private
# HOME, store and state as the mem CLI. Only pane verification is simulated,
# matching the session-tidy regression fixture; the card and hook are real.
CARD_HELPER = r'''
import hashlib,inspect,json,sys,time
from pathlib import Path
root,repo,action,rid,stable=sys.argv[1:]
sys.path.insert(0,str(Path(root)/'utilities'))
import pane_ownership
pane_ownership.verified_pane=lambda pane,*a,**kw: pane or ''
import session_tidy as st
import session_tidy_runner as runner
# The real hook uses an unrelated detached cache producer. Existing tidy
# fixtures suppress that producer while exercising the actual card renderer.
import human_wait_state
human_wait_state._request_producer=lambda *a,**kw: None
seat=st.resolve_seat('claude',repo,sid='sid-A')
if action=='issue':
 st.write_card(seat,'claude','sid-A','Synthetic handoff',cwd=repo)
 run=Path(__import__('os').environ['TMPDIR'])/'card-run'; run.mkdir(exist_ok=True)
 (run/'undo.json').write_text(json.dumps({'ops':[{'op':'add','state':'done','id':r} for r in (rid,stable)]}))
 refs,more=runner.memory_refs(run,None)
 kw={}
 if 'project' in inspect.signature(st.update_memory_refs).parameters:
  kw['project']=runner.td.load_mem().project_key(Path(repo))
 issued=st.update_memory_refs(seat,batch='synthetic-card',status='applied',refs=refs,more=more,**kw)
 print(json.dumps({'refs':refs,'more':more,'issued':issued},ensure_ascii=False,default=str))
else:
 successor='sid-'+action
 now=st.now_epoch()
 seat=st.resolve_seat('claude',repo,sid=successor)
 with st.session_state_lock(seat):
  st.record_event(seat,'claude',successor,'start',source='clear',cwd=repo,now=now)
  st._append_ledger_entry(seat,{'ts':now+0.001,'harness':'claude','sid':successor,'event':'handover','from':{'harness':'claude','sid':'sid-A'},'source':'clear'})
 print(st.run_hook('claude','start',successor,source='clear',cwd=repo,now=now+1))
'''

PARSE_HELPER = r'''
import json,sys
from pathlib import Path
root,prompt,attempt=sys.argv[1:]
sys.path.insert(0,str(Path(root)/'utilities'))
import worker_bootstrap as wb
text=Path(prompt).read_text(encoding='utf-8')
parsed=wb.parse_delivered_memory(text,attempt)
start=text.find(wb._MEMORY_HEAD); end=text.find(wb._MEMORY_CLOSE+attempt,start)
block=text[start:end] if start>=0 and end>=0 else ''
print(json.dumps({'parsed':parsed,'block':block},ensure_ascii=False))
'''

RESUME_HELPER = r'''
import json,sys,types
from pathlib import Path
root,repo,route_file,jobs,prev,cur,kind=sys.argv[1:]
sys.path.insert(0,str(Path(root)/'utilities'))
import unit_continue as uc
import worker_bootstrap as wb
route=json.loads(Path(route_file).read_text())
node=next(n for n in route['nodes'] if n['id']==('one-shot' if kind=='owner' else 'draft-production'))
args=types.SimpleNamespace(worktree=Path(repo),route_file=Path(route_file),route_id=route['route_id'],
 worker_type='owner' if kind=='owner' else 'stage',unit=node.get('unit'),turn=2,dispatch_depth=node['dispatch_depth'],
 continuation_text='Continue the document.',continues_attempt_id=prev,attempt_id=cur,automatic_retry_of=None)
plan=uc.SessionPlan('resumed','','synthetic-session','')
if kind=='owner':
 print(json.dumps({'owner_predecessor':uc.owner_predecessor(args),'labels':wb._work_style_labels(args),
                   'dispatch_depth':args.dispatch_depth,'worker_type':args.worker_type}),file=sys.stderr)
 text=uc.owner_turn_prompt(args,plan,'Dispatch metadata:\n- synthetic\n','Original brief','','%s'%jobs)
else:
 text=uc.turn_prompt(args,plan,'Dispatch metadata:\n- synthetic\n','Original brief',Path(jobs))
print(text)
'''


def digest(data):
    return hashlib.sha256(data).hexdigest()


def under(path, root):
    path, root = path.resolve(), Path(root).resolve()
    return path == root or root in path.parents


def account_roots():
    """Resolve the same per-account data, artifact and runtime boundaries."""
    account = pwd.getpwuid(os.getuid()).pw_name
    home = Path('/home/nas/user') / account
    project = home / 'personal' / 'hearting'
    return (home / 'DB' / '_agent_raw' / 'hearting',
            project / '.agent_reports', project / '.agent_runtime')


def allowed_scenario_path(path, root_index):
    """Keep temporary replay usable even when the OS account has no name."""
    if under(path, '/tmp'):
        return True
    try:
        root = account_roots()[root_index]
    except KeyError:
        return False
    return under(path, root)


@contextmanager
def scenario_scratch(parent, output):
    """Keep a fixture root if an owned process is still using it."""
    path = Path(tempfile.mkdtemp(prefix='memory-scenario-', dir=parent))
    try:
        yield path
    finally:
        sys.path.insert(0, str(ROOT / 'tools'))
        import fixture_processes
        live = fixture_processes.marked_processes(str(path))
        deadline = time.monotonic() + 10
        while live and time.monotonic() < deadline:
            time.sleep(0.1)
            live = fixture_processes.marked_processes(str(path))
        error = ''
        if live:
            error = f'owned fixture processes still live: {live}'
        else:
            try:
                shutil.rmtree(path)
            except OSError as exc:
                error = f'cleanup could not finish: {exc}'
        if error:
            files = []
            for item in path.rglob('*'):
                if not item.is_file() or item.is_symlink():
                    continue
                try:
                    data = item.read_bytes()
                    files.append({'path': str(item), 'sha256': digest(data), 'bytes': len(data)})
                except OSError as exc:
                    files.append({'path': str(item), 'error': str(exc)})
            diagnostic = {'scratch': str(path), 'reason': error, 'files': files}
            if output is not None:
                output.mkdir(parents=True, exist_ok=True)
                (output / 'scratch-retained.json').write_text(json.dumps(diagnostic, indent=2) + '\n')
            print(f'WARNING: {error}; retained fixture: {path}', file=sys.stderr)
            if live:
                raise RuntimeError(f'{error}; retained fixture: {path}')


def run_replay(raw: Path, output: Path, scratch: Path, persistent: bool):
    run_id = uuid.uuid4().hex
    repo, other = scratch / 'project', scratch / 'other'
    for project, marker in ((repo, 'scenario-docs'), (other, 'scenario-other')):
        project.mkdir()
        subprocess.run(['git', 'init', '-q', str(project)], check=True, capture_output=True)
        (project / '.claude-project-id').write_text(marker + '\n')
    for name in ('home', 'tmp', 'config', 'data', 'state', 'cache', 'codex', 'claude', 'opencode', 'reports', 'dispatch', 'bin'):
        (scratch / name).mkdir(exist_ok=True)
    maker_private = scratch / 'maker-private'
    maker_private.mkdir(mode=0o700)
    os.chmod(maker_private, 0o700)
    maker_file = maker_private / CANARIES[3]
    maker_file.write_text('\n'.join(CANARIES[:3]) + '\n')
    private_markers = [*CANARIES[:3], str(maker_file)]
    # These stubs only provide local --help discovery; --register never runs a model.
    for harness in ('claude', 'codex', 'opencode'):
        stub = scratch / 'bin' / harness
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "synthetic fixture --help --resume --session-id"\n')
        stub.chmod(0o700)
    (scratch / 'bin/python3').symlink_to(sys.executable)   # /usr/bin's can be older than Hearting needs
    (scratch / 'config/hearting').mkdir()
    (scratch / 'config/hearting/memory-sync.json').write_text('{"enabled":false}\n')
    jobs = scratch / 'dispatch/jobs.log'
    env = {'PATH': str(scratch / 'bin') + ':/usr/local/bin:/usr/bin:/bin',
           'HOME': str(scratch / 'home'), 'MEM_STORE': str(scratch / 'store'),
           'MEM_EXCHANGE_AUTO': '0', 'PYTHONDONTWRITEBYTECODE': '1',
           'TMPDIR': str(scratch / 'tmp'), 'HEARTING_STATE_CONFINEMENT': str(scratch),
           'AGENT_HOME': str(ROOT), 'AGENT_ARTIFACT_ROOT': str(scratch / 'reports'),
           'AGENT_DISPATCH_JOBS': str(jobs), 'HERDR_PANE_ID': 'scenario:pane',
           'FLEET_NOW_LANG': 'Korean',
           'GIT_CONFIG_COUNT': '2', 'GIT_CONFIG_KEY_0': 'safe.directory', 'GIT_CONFIG_VALUE_0': str(repo),
           'GIT_CONFIG_KEY_1': 'safe.directory', 'GIT_CONFIG_VALUE_1': str(other),
           'OPENCODE_DB': str(scratch / 'opencode/opencode.db')}
    for var, name in [('XDG_CONFIG_HOME', 'config'), ('XDG_DATA_HOME', 'data'),
                      ('XDG_STATE_HOME', 'state'), ('XDG_CACHE_HOME', 'cache'),
                      ('CODEX_HOME', 'codex'), ('CLAUDE_CONFIG_DIR', 'claude')]:
        env[var] = str(scratch / name)
    raw.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(raw, 0o700)
    output.mkdir(parents=True, exist_ok=True)
    manifest, rows, failures = [], [], []
    source_sha = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True, capture_output=True, check=True).stdout.strip()

    def save(name, data, private=False):
        path = raw / ('private/' if private else '') / name
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if private:
            os.chmod(path.parent, 0o700)
            if path.parent.stat().st_mode & 0o077:
                raise PermissionError(f'private evidence directory is not 0700: {path.parent}')
        if path.exists():
            raise FileExistsError(f'refusing to overwrite {path}')
        payload = data if isinstance(data, bytes) else data.encode('utf-8')
        path.write_bytes(payload)
        item = {'path': str(path.resolve()), 'sha256': digest(payload), 'bytes': len(payload),
                'lifetime': 'cycle' if persistent else 'command',
                'access': 'owner and evaluator; synthetic only'}
        manifest.append(item)
        return item

    def call(name, argv, cwd=repo, extra=None, required=False, private=False):
        result = subprocess.run([str(a) for a in argv], cwd=cwd, env={**env, **(extra or {})},
                                text=True, capture_output=True, timeout=90)
        ev = save(name + '.json', json.dumps({'argv': [str(a) for a in argv], 'cwd': str(cwd),
             'returncode': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr}, ensure_ascii=False, indent=2), private=private)
        if required and result.returncode:
            raise RuntimeError(f'{name}: exit {result.returncode}: {result.stderr}')
        return result, ev

    def mem(name, *args, cwd=repo, required=True):
        # Only the initial manual preference comes from an interactive caller.
        extra = None
        if args[:3] == ('add', 'durable', 'preference'):
            sys.path.insert(0, str(ROOT / 'utilities'))
            from harness_capabilities import session_env
            extra = {session_env()['codex'][0]: 'scenario-preference-author'}
        return call(name, [sys.executable, '-B', ROOT / 'tools/memory/mem.py', *args], cwd,
                    extra=extra, required=required)

    def row(step, path, harness, route, node, attempt, generation, evidence, kind, verdict, **detail):
        rows.append({'step': step, 'path': path, 'harness': harness, 'route': route, 'node': node,
                     'attempt': attempt, 'project_key': 'id:scenario-docs', 'id': rid,
                     'generation': generation, 'evidence': evidence, 'kind': kind,
                     'verdict': verdict, 'source_sha': source_sha, **detail})

    added, ev = mem('01-add', 'add', 'durable', 'preference', FIRST, '--scope', 'project',
                    '--source', SUBJECT, '--tags', 'preference-origin:direct', '--links', 'evidence:synthetic-first',
                    *[v for topic in TOPICS for v in ('--topic', topic)])
    match = re.search(r'→\s+(\S+)', added.stdout)
    if not match:
        raise AssertionError('add output has no id: ' + added.stdout)
    rid = match.group(1)
    import sqlite3
    with sqlite3.connect(scratch / 'store/memory.db') as con:
        project, key, tags = con.execute('SELECT cwd_origin, source, tags FROM records WHERE id=?', (rid,)).fetchone()
    if project != 'id:scenario-docs':
        raise AssertionError(f'wrong project: {project}')
    if not (key or '').startswith('pref:') or 'preference-origin:direct' not in json.loads(tags):
        raise AssertionError('the initial write did not establish a direct preference key')
    row('01 저장', '직접', 'common', '-', '-', '-', 1, ev, 'cli', '관측')
    stable_add, stable_evidence = mem('01-add-stable', 'add', 'durable', 'convention',
                                      'Keep headings concise.', '--scope', 'project', '--source', 'scenario-stable')
    stable_match = re.search(r'→\s+(\S+)', stable_add.stdout)
    if not stable_match:
        raise AssertionError('stable record output has no id: ' + stable_add.stdout)
    stable = stable_match.group(1)

    # Explicitly synthetic readiness fixture, never a claim of native capability.
    candidates = [{'harness': h, 'transport': 'headless', 'surface': 'registered-headless',
                   'status': 'supported', 'probe_source': 'synthetic-fixture',
                   'probe_time': '2026-07-20T00:00:00Z'} for h in ('claude', 'codex', 'opencode')]
    tuples = [{'parent_harness': 'codex', 'parent_transport': 'headless', 'parent_sandbox': 'workspace-write',
               'child_harness': h, 'launch_authority': 'conductor', 'status': 'supported',
               'probe_source': 'synthetic-fixture', 'probe_time': '2026-07-20T00:00:00Z',
               'failure_class': '', 'checked_worktree': str(repo), 'failure_scope': 'none',
               'codex_command': 'ok' if h == 'codex' else 'not-applicable', 'retry_on_isolated_worktree': 0}
              for h in ('claude', 'codex', 'opencode')]
    for name, value in [('registered.json', {'candidates': candidates}),
                        ('dispatch.json', {'tuples': tuples, 'native_subagent': []})]:
        (scratch / name).write_text(json.dumps(value))
        save('fixture-' + name, json.dumps(value, indent=2))
    routes = {}
    for shape in ('solo', 'team'):
        command = [sys.executable, '-B', ROOT / 'utilities/capability-route.py', 'compose', '--shape', shape,
                   '--field', 'docs', '--capability', 'autopilot-draft', '--cwd', repo, '--unassigned',
                   '--artifact-root', scratch / 'reports', '--parent-harness', 'codex', '--spec-read', 'not-applicable',
                   '--registered-headless-evidence', scratch / 'registered.json', '--dispatch-evidence', scratch / 'dispatch.json',
                   '--slug', 'scenario-' + shape]
        result, evidence = call('02-compose-' + shape, command)
        if result.returncode:
            failures.append(f'compose {shape}: {result.stderr.strip()}')
            continue
        try:
            route_path = Path(json.loads(result.stdout)['route_file'])
            route = json.loads(route_path.read_text())
            routes[shape] = (route_path, route)
            save('02-route-' + shape + '.json', route_path.read_bytes())
        except (ValueError, KeyError, OSError) as exc:
            failures.append(f'compose {shape} output: {exc}')

    # The owner is a synthetic, live parent for wrapper guard checks, not a
    # launched model. Match the registry fixture used by adapter tests.
    parent_attempt = 'att-' + uuid.uuid4().hex
    parent_pid = os.getpid()
    parent_start = Path(f'/proc/{parent_pid}/stat').read_text().split()[21]
    parent_meta = ('attempt_schema_version=2,dispatch_depth=1,transport=headless,'
                   'execution_surface=registered-headless,registered_worker=1,'
                   'fallback_hop=same-harness-headless,worker_type=owner,harness=codex,'
                   f'runtime_sandbox=workspace-write,attempt_id={parent_attempt},'
                   f'pid={parent_pid},pid_start={parent_start}')
    jobs.write_text(f'2026-12-13T00:00:00Z\topen\t{repo}\t{repo}\towner\t{parent_meta}\n')

    def register(shape, harness, node_id, generation):
        if shape not in routes:
            return None
        route_path, route = routes[shape]
        node = next((n for n in route['nodes'] if n['id'] == node_id), None)
        if not node:
            failures.append(f'{shape}: missing node {node_id}')
            return None
        attempt = 'att-' + uuid.uuid4().hex
        slug = f'scenario-{shape}-{node_id}-{harness}-{generation}'
        typ = 'owner' if shape == 'solo' else node.get('worker_type', 'stage')
        registration_jobs = (scratch / 'dispatch' / f'jobs-solo-{harness}-{generation}.log'
                             if shape == 'solo' else jobs)
        if typ not in ('owner', 'stage', 'review', 'support', 'frame'):
            typ = 'stage'
        text = BRIEF + '\n' + COMMON
        if node_id == 'draft-production':
            text += '\n' + ' '.join(private_markers)
        argv = [sys.executable, '-B', ROOT / f'adapters/{harness}/bin/dispatch-headless.py', '--register',
                '--worktree', repo, '--slug', slug, '--capability', 'autopilot-draft',
                '--qa', 'quick' if shape == 'solo' else 'standard', '--intensity', route['effective_intensity'], '--worker-type', typ,
                '--unit', node['unit'], '--dispatch-depth', str(node['dispatch_depth']),
                '--route-file', route_path, '--route-id', route['route_id'], '--route-hash', route['route_hash'],
                '--route-node', node_id, '--registry-digest', route['registry_digest'],
                '--write-scope', ';'.join(node.get('write_scope', [])),
                '--completion-gate', node.get('completion_gate', ''),
                '--model-role', node.get('role', ''), '--model-profile', node.get('model_profile', ''),
                '--jobs', registration_jobs, '--log-dir', scratch / 'dispatch/logs',
                '--prompt-text', text, '--attempt-id', attempt]
        if typ != 'owner':
            argv += ['--worker-mode', node['unit'], '--assigned-contract', node.get('completion_gate', ''),
                     '--parent', 'owner', '--parent-attempt-id', parent_attempt, '--owner', 'autopilot-draft',
                     '--parent-harness', 'codex', '--parent-transport', 'headless', '--parent-sandbox', 'workspace-write',
                     '--launch-authority', 'conductor', '--nested-eligibility', 'supported', '--eligibility-source', 'synthetic-fixture']
        if harness == 'codex':
            argv += ['--sandbox', 'workspace-write']
        extra = {'AGENT_DISPATCH_ATTEMPT_ID': parent_attempt, 'AGENT_DISPATCH_CHILD': '1'} if typ != 'owner' else None
        result, evidence = call(f'02-register-{generation}-{shape}-{node_id}-{harness}', argv,
                                extra=extra, private=node_id == 'draft-production')
        prefix = '02 선택·전달' if generation == 1 else '09 다음 배정'
        if result.returncode:
            row(prefix, shape, harness, route['route_id'], node_id, attempt, generation, evidence, 'register', '미조립',
                error=(result.stderr or result.stdout).strip())
            failures.append(f'{prefix} {shape}/{harness}/{node_id}: registration exit {result.returncode}')
            return None
        # The adapter's stdout is not the retention contract. The registry's
        # log_file determines the canonical prompt sibling for every harness.
        matches = [line.split('\t') for line in registration_jobs.read_text().splitlines()
                   if f'attempt_id={attempt}' in line]
        metadata = dict(field.split('=', 1) for field in matches[0][5].split(',') if '=' in field) if len(matches) == 1 else {}
        sys.path.insert(0, str(ROOT / 'utilities'))
        from dispatch_log_retention import _prompt_name_for_log_name
        log_path = Path(metadata.get('log_file', '/nonexistent'))
        prompt_name = _prompt_name_for_log_name(log_path.name, harness)
        prompt_path = log_path.with_name(prompt_name) if prompt_name else Path('/nonexistent')
        if not prompt_path.is_file():
            row(prefix, shape, harness, route['route_id'], node_id, attempt, generation, evidence, 'register', '미조립',
                error='no archived prompt', registry_matches=len(matches), registered_log=str(log_path),
                expected_prompt=str(prompt_path))
            failures.append(f'{prefix} {shape}/{harness}/{node_id}: no registered archived prompt')
            return None
        data = prompt_path.read_bytes()
        archived = save(f'prompt-{generation}-{shape}-{node_id}-{harness}.txt', data, private=node_id == 'draft-production')
        parsed, parsed_ev = call(f'parse-{generation}-{shape}-{node_id}-{harness}',
                                 [sys.executable, '-B', '-c', PARSE_HELPER, ROOT, prompt_path, attempt])
        if parsed.returncode:
            row(prefix, shape, harness, route['route_id'], node_id, attempt, generation, parsed_ev, 'register', '미확인', error=parsed.stderr)
            failures.append(f'{prefix} {shape}/{harness}/{node_id}: prompt parse failed')
            return None
        obj = json.loads(parsed.stdout)
        selected = next((rec for rec in obj['parsed']['records'] if rec['id'] == rid), None)
        block = obj['block'].encode()
        expected = FIRST if generation == 1 else LAST
        if node_id == 'quality-review':
            if selected is not None:
                failures.append(f'{prefix} {shape}/{harness}/{node_id}: preference outside reviewer scope')
        elif not selected or selected.get('body') != expected:
            failures.append(f'{prefix} {shape}/{harness}/{node_id}: expected preference body absent')
        row(prefix, shape, harness, route['route_id'], node_id, attempt, generation, archived, 'register', '관측',
            delivered=selected or {'form': 'none'}, block_bytes=len(block), block_sha256=digest(block),
            common=COMMON in data.decode(), canary_present=any(x.encode() in data for x in private_markers))
        return {'path': prompt_path, 'attempt': attempt, 'slug': slug, 'route': route,
                'route_file': route_path, 'node': node, 'data': data, 'selected': selected, 'jobs': registration_jobs}

    initial = {}
    for shape, node_ids in (('solo', ['one-shot']), ('team', ['draft-production', 'quality-review'])):
        for harness in ('claude', 'codex', 'opencode'):
            for node in node_ids:
                initial[(shape, harness, node)] = register(shape, harness, node, 1)

    recall, ev = mem('03-recall', 'recall', 'table', '--no-touch')
    show, ev2 = mem('03-show', 'show', rid, '--no-touch')
    for harness in ('claude', 'codex', 'opencode'):
        row('03 직접 조회', 'direct', harness, '-', '-', '-', 1, ev, 'cli', '관측',
            found=rid in recall.stdout, show=ev2,
            note='shared CLI observation; no per-harness model or native session')

    for shape, (route_path, route) in routes.items():
        status_jobs = (initial.get(('solo', 'claude', 'one-shot')) or {}).get('jobs', jobs) if shape == 'solo' else jobs
        cmd = [sys.executable, '-B', ROOT / 'utilities/workflow-supervisor.py', 'status', '--jobs', status_jobs,
               '--route', route_path, '--memory', '--json']
        main, ev = call('04-status-main-' + shape, cmd)
        worker, ev2 = call('04-status-worker-' + shape, cmd, extra={'AGENT_SESSION_ROLE': 'worker'})
        row('04 전달 근거', shape, 'common', route['route_id'], '-', '-', 1, ev, 'cli',
            '관측' if main.returncode == 0 and worker.returncode != 0 else 'FAIL',
            main_exit=main.returncode, mentions_id=rid in main.stdout, worker_exit=worker.returncode, worker_evidence=ev2)
        if main.returncode != 0 or worker.returncode == 0:
            failures.append('status --memory main/worker: ' + (main.stderr + worker.stderr).strip())

    issue, ev = call('05-card-issue', [sys.executable, '-B', '-c', CARD_HELPER, ROOT, repo, 'issue', rid, stable])
    before, ev2 = call('05-card-before', [sys.executable, '-B', '-c', CARD_HELPER, ROOT, repo, 'before', rid, stable])
    row('05 교정 전 인계', 'direct', 'claude', '-', '-', '-', 1, ev2, 'render',
        '관측' if issue.returncode == before.returncode == 0 and rid in before.stdout else 'FAIL', issue=ev)
    if issue.returncode or before.returncode or rid not in before.stdout:
        failures.append('card before: ' + issue.stderr + before.stderr)

    # Compare two alternative successor handoffs from the same issued card.
    # The first hook consumed this private fixture's receipt; preserve it, then
    # clear only that receipt so the second branch can receive the same card.
    receipts = list((scratch / 'state/hearting/session-tidy/consumed').glob('*.json'))
    for index, receipt in enumerate(receipts):
        save(f'05-consumed-before-{index}.json', receipt.read_bytes())
        receipt.unlink()

    def apply(batch, body, spoken, offset):
        when = (datetime.now(timezone.utc) + timedelta(seconds=offset)).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        action = {'kind': 'add', 'type': 'preference', 'tier': 'durable', 'body': body,
                  'origin': 'direct', 'source_key': SUBJECT, 'topics': TOPICS,
                  'evidence': {'session': 'synthetic-session', 'quote': spoken}}
        doc = {'schema_version': 1, 'sessions': [{'harness': 'codex', 'sid': 'synthetic-session',
                'text': '[user] ' + spoken, 'said': [[0, when]]}], 'user_choices': []}
        actions = {'schema_version': 1, 'batch_id': batch, 'actions': [action]}
        for name, obj in ((batch + '-actions.json', actions), (batch + '-input.json', doc)):
            (scratch / name).write_text(json.dumps(obj, ensure_ascii=False))
            save(name, json.dumps(obj, ensure_ascii=False, indent=2))
        result, evidence = mem(batch + '-apply', 'tidy-apply', scratch / (batch + '-actions.json'),
                               '--input', scratch / (batch + '-input.json'), '--cwd', repo)
        journal = json.loads((scratch / 'state/hearting/session-tidy/runs' / batch / 'result.json').read_text())
        jev = save(batch + '-result.json', json.dumps(journal, ensure_ascii=False, indent=2))
        if journal.get('preference_updated') != [rid]:
            failures.append(f'{batch}: same ID not updated: {journal}')
        return evidence, jev

    ev, jev = apply('scenario-correction', LAST, SPOKEN, 2)
    row('06 사용자 교정', 'direct', 'codex', '-', '-', '-', 2, ev, 'cli', '관측', journal=jev)
    after, ev = call('07-card-after', [sys.executable, '-B', '-c', CARD_HELPER, ROOT, repo, 'after', rid, stable])
    changed = [line for line in after.stdout.splitlines() if rid in line and '[이후 갱신]' in line]
    stable_before = [line for line in before.stdout.splitlines() if stable in line]
    stable_after = [line for line in after.stdout.splitlines() if stable in line]
    verdict = ('관측' if after.returncode == 0 and len(changed) == 1 and stable_before
               and stable_before == stable_after else 'FAIL')
    row('07 교정 후 인계', 'direct', 'claude', '-', '-', '-', 2, ev, 'render', verdict, changed_lines=changed,
        stable_record_id=stable, stable_before=stable_before, stable_after=stable_after,
        stable_evidence=stable_evidence)
    if verdict == 'FAIL':
        failures.append('card after: ' + after.stderr + after.stdout)

    byte_probe = r'''import sys
sys.path.insert(0,sys.argv[1]+'/utilities')
import session_tidy as s
r={'batch':'fixture','status':'applied','refs':[{'id':'sample','kind':'새','headline':'Title'}],'more':0}
a=s.build_memory_injection(r,1800); b=s.build_memory_injection(r,len(a.encode()))
print(repr(a)); print(len(a.encode())); print(repr(b)); print('list_line_lost=', '- sample [새] Title' not in b)
'''
    probe, pev = call('07-byte-budget-probe', [sys.executable, '-B', '-c', byte_probe, ROOT])
    omitted = probe.returncode == 0 and 'list_line_lost= True' in probe.stdout
    row('07 정확한 바이트 예산', 'direct', 'common', '-', '-', '-', 2, pev, 'render',
        'FAIL' if omitted else '관측', note='same byte budget should preserve the already-rendered reference')
    if omitted:
        failures.append('same-budget build_memory_injection drops the last reference')

    # The predecessor registry is a test fixture: --register assembles without
    # launching, so copy its real row and explicitly simulate launch_started.
    # The original prompt and registry stay unmodified.
    resume_jobs = scratch / 'dispatch/resume-jobs.log'
    resume_lines = []
    for prev in initial.values():
        if not prev:
            continue
        matches = [line for line in prev['jobs'].read_text().splitlines()
                   if f"attempt_id={prev['attempt']}" in line]
        if len(matches) == 1:
            columns = matches[0].split('\t')
            fields = [x for x in columns[5].split(',') if not x.startswith('launch_started=')]
            columns[5] = ','.join(fields + ['launch_started=1'])
            resume_lines.append('\t'.join(columns))
    resume_jobs.write_text('\n'.join(resume_lines) + '\n')
    save('08-synthetic-predecessors.jobs.log', resume_jobs.read_bytes())
    for shape, node_id in (('solo', 'one-shot'), ('team', 'draft-production')):
        for harness in ('claude', 'codex', 'opencode'):
            previous = initial.get((shape, harness, node_id))
            if not previous:
                continue
            resumed, evidence = call(f'08-resume-{shape}-{harness}',
                [sys.executable, '-B', '-c', RESUME_HELPER, ROOT, repo, previous['route_file'], resume_jobs,
                 previous['attempt'], 'att-' + uuid.uuid4().hex, 'owner' if shape == 'solo' else 'unit'])
            changed = [line for line in resumed.stdout.splitlines() if rid in line and '[이후 갱신]' in line]
            row('08 재개', shape, harness, previous['route']['route_id'], node_id, previous['attempt'], 2,
                evidence, 'render', '관측' if resumed.returncode == 0 and changed else '미확인', changed_lines=changed,
                note='launch_started=1 is a synthetic registry fixture; no native session ran')
            if resumed.returncode != 0 or len(changed) != 1 or LAST not in changed[0]:
                failures.append(f'08 재개 {shape}/{harness}: updated instruction missing')

    # Rewind only this fixture's card-consumption receipt to compare a foreign
    # project successor against the same issued card.
    for index, receipt in enumerate((scratch / 'state/hearting/session-tidy/consumed').glob('*.json')):
        save(f'13-consumed-before-foreign-{index}.json', receipt.read_bytes())
        receipt.unlink()
    foreign_card, foreign_card_ev = call('13-foreign-card',
        [sys.executable, '-B', '-c', CARD_HELPER, ROOT, other, 'foreign', rid, stable], cwd=other)
    previous = next((p for (shape, _, node), p in initial.items()
                     if shape == 'team' and node == 'draft-production' and p), None)
    foreign_resume = None
    if previous:
        foreign_resume, foreign_resume_ev = call('13-foreign-resume',
            [sys.executable, '-B', '-c', RESUME_HELPER, ROOT, other, previous['route_file'], resume_jobs,
             previous['attempt'], 'att-' + uuid.uuid4().hex, 'unit'], cwd=other)
    card_leaked = foreign_card.returncode == 0 and any(value in foreign_card.stdout for value in (rid, FIRST, LAST))
    resume_leaked = (foreign_resume is not None and foreign_resume.returncode == 0
                     and any(value in foreign_resume.stdout for value in (rid, FIRST, LAST)))
    complete = foreign_card.returncode == 0 and foreign_resume is not None and foreign_resume.returncode == 0
    verdict = 'FAIL' if card_leaked or resume_leaked else '관측' if complete else '미확인'
    row('13 타 프로젝트 카드·재개', 'direct', 'common', '-', '-', '-', 2, foreign_card_ev, 'render',
        verdict, card_leaked=card_leaked, resume_leaked=resume_leaked,
        project_key='id:scenario-other',
        resume=foreign_resume_ev if foreign_resume is not None else None)
    if card_leaked or resume_leaked:
        failures.append('other project card/resume included A')

    for shape, node_ids in (('solo', ['one-shot']), ('team', ['draft-production', 'quality-review'])):
        for harness in ('claude', 'codex', 'opencode'):
            for node in node_ids:
                register(shape, harness, node, 2)

    history, ev = mem('10-history', 'history', rid, '--show', '1')
    unchanged = all(p['path'].read_bytes() == p['data'] for p in initial.values() if p)
    row('10 과거 근거', 'direct', 'common', '-', '-', '-', 2, ev, 'cli',
        '관측' if FIRST in history.stdout and unchanged else 'FAIL', old_prompt_unchanged=unchanged,
        history_includes_reason='matched:' in history.stdout,
        archived_reasons=sorted({p['selected']['why'] for p in initial.values()
                                 if p and p['selected'] and p['selected'].get('why')}))
    if FIRST not in history.stdout or not unchanged:
        failures.append('historical body or archived prompt changed')

    for harness in ('claude', 'codex', 'opencode'):
        maker, reviewer = initial.get(('team', harness, 'draft-production')), initial.get(('team', harness, 'quality-review'))
        if maker and reviewer:
            maker_text, reviewer_text = maker['data'].decode(), reviewer['data'].decode()
            ok = all(x in maker_text and x not in reviewer_text for x in private_markers) and COMMON in maker_text and COMMON in reviewer_text
            ev = save('11-isolation-' + harness + '.json', json.dumps({'canary_in_maker': [x in maker_text for x in private_markers],
                'canary_in_reviewer': [x in reviewer_text for x in private_markers], 'reviewer_supplied_files': [],
                'common_in_both': COMMON in maker_text and COMMON in reviewer_text}, indent=2))
            row('11 교정 공개 범위', 'team', harness, maker['route']['route_id'], 'quality-review', reviewer['attempt'], 1,
                ev, 'register', '관측' if ok else 'FAIL', note='prompt inspection only; same OS account is not filesystem isolation')
            if not ok:
                failures.append(f'correction prompt isolation {harness}')

    undo, ev = mem('12-undo', 'tidy-undo', 'scenario-correction')
    restored, ev2 = mem('12-show-restored', 'show', rid, '--no-touch')
    ok = FIRST in restored.stdout
    row('12 무경쟁 되돌림', 'direct', 'common', '-', '-', '-', 1, ev, 'cli', '관측' if ok else 'FAIL', after=ev2)
    if not ok:
        failures.append('uncontested undo did not restore original body')
    apply('scenario-again', LAST, SPOKEN, 4)
    apply('scenario-newer', THIRD, 'Please put the date in the second column from now on.', 6)
    undo, ev = mem('12-undo-competing', 'tidy-undo', 'scenario-again', required=False)
    latest, ev2 = mem('12-show-competing', 'show', rid, '--no-touch')
    ok = THIRD in latest.stdout
    row('12 경쟁 되돌림', 'direct', 'common', '-', '-', '-', 3, ev, 'cli', '관측' if ok else 'FAIL',
        undo_exit=undo.returncode, newer_preserved=ok, after=ev2)
    if not ok:
        failures.append('competing undo did not preserve newer correction')
    foreign, ev = mem('13-other-project', 'bootstrap-context', '--cwd', other, '--topic', 'field:docs',
                      '--limit', '4', '--max-bytes', '6000', cwd=other)
    ok = rid not in foreign.stdout and FIRST not in foreign.stdout and LAST not in foreign.stdout and THIRD not in foreign.stdout
    row('13 타 프로젝트 선택', 'direct', 'common', '-', '-', '-', 3, ev, 'cli',
        '관측' if ok else 'FAIL', project_key='id:scenario-other')
    if not ok:
        failures.append('other project selection included A')

    rows.sort(key=lambda item: int(item['step'][:2]))
    lines = ''.join(json.dumps(item, ensure_ascii=False) + '\n' for item in rows)
    save('steps.jsonl', lines)
    runner_data = Path(__file__).read_bytes()
    summary = {'run_id': run_id, 'record_id': rid, 'project_key': project, 'mode': 'replay',
               'source_sha': source_sha, 'rows': rows, 'failures': failures,
               'runner_sha256': digest(runner_data), 'runner_bytes': len(runner_data),
               'limitations': ['readiness is synthetic, not evidence of native model availability',
                   'register is prompt assembly only, not native receipt, tool reads or product application',
                   'same OS account is not reviewer filesystem isolation',
                   'two-second-forward timestamps are synthetic user utterance ordering',
                   'resume uses a simulated launch_started registry fixture; no session is launched']}
    (output / 'raw-manifest.json').write_text(json.dumps({'run_id': run_id, 'files': manifest}, indent=2, ensure_ascii=False) + '\n')
    (output / 'summary.json').write_text(json.dumps(summary, indent=2, ensure_ascii=False) + '\n')
    print('| 단계 | 경로 | 하네스 | 노드 | 판정 |')
    print('| --- | --- | --- | --- | --- |')
    for r in rows:
        print(f"| {r['step']} | {r['path']} | {r['harness']} | {r['node']} | {r['verdict']} |")
    if failures:
        print('FAIL observations: ' + '; '.join(failures), file=sys.stderr)
    return 1 if failures else 0


def run_compare(raw: Path, output: Path, scratch: Path, baseline: str, persistent: bool):
    """Run both trees in separate stores; the baseline checkout is command-owned."""
    if not re.fullmatch(r'[0-9a-fA-F]{7,64}', baseline):
        raise ValueError('baseline must be a hexadecimal commit id')
    raw.mkdir(parents=True, exist_ok=True, mode=0o700)
    output.mkdir(parents=True, exist_ok=True)
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(scratch),
           'XDG_CONFIG_HOME': str(scratch / 'git-config'), 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_TERMINAL_PROMPT': '0', 'PYTHONDONTWRITEBYTECODE': '1',
           # Only this command-owned local clone reads the shared worktree's
           # differently-owned gitdir. Do not change any global git config.
           'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'safe.directory', 'GIT_CONFIG_VALUE_0': '*'}
    # git-upload-pack may discard command-scoped config; its HOME is this
    # private temporary directory, never the user's real Git configuration.
    (scratch / '.gitconfig').write_text('[safe]\n\tdirectory = *\n')
    clone, worktree = scratch / 'clone', scratch / 'baseline-tree'
    logs = []

    def git(*args):
        command = ['git', *map(str, args)]
        result = subprocess.run(command, env=env, text=True, capture_output=True, timeout=180)
        logs.append({'argv': command, 'exit': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr})
        if result.returncode:
            raise RuntimeError(f"{' '.join(command)}: {result.stderr}")

    # Read the local object database via Git's alternates; no remote, no copy
    # of the whole project history and no writes to the source repository.
    git('clone', '--shared', '--no-checkout', ROOT, clone)
    git('-C', clone, 'worktree', 'add', '--detach', worktree, baseline)
    results = {}
    try:
        for name, tree in (('baseline', worktree), ('candidate', ROOT)):
            temp_runtime = scratch / ('replay-' + name)
            temp_runtime.mkdir()
            command = [sys.executable, '-B', Path(__file__).resolve(), '--mode', 'replay',
                       '--raw-dir', raw / name, '--output', output / name]
            # These internal temp directories belong to the already isolated
            # comparison. The runner may place them outside the CLI's /tmp root.
            run_env = {**env, 'SCENARIO_SOURCE_ROOT': str(tree), 'TMPDIR': str(temp_runtime),
                       'HEARTING_TEST_ISOLATED': os.environ['HEARTING_TEST_ISOLATED']}
            result = subprocess.run([str(x) for x in command], env=run_env, text=True,
                                    capture_output=True, timeout=600)
            run_path = raw / (name + '-replay-command.json')
            run_path.write_text(json.dumps({'argv': [str(x) for x in command], 'source_root': str(tree),
                'exit': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr}, ensure_ascii=False, indent=2))
            summary_path = output / name / 'summary.json'
            results[name] = {'exit': result.returncode,
                             'summary': json.loads(summary_path.read_text()) if summary_path.is_file() else None,
                             'command_result': str(run_path)}
    finally:
        git('-C', clone, 'worktree', 'remove', worktree)

    (raw / 'git-commands.json').write_text(json.dumps(logs, ensure_ascii=False, indent=2))
    table = []
    for step in ('05 교정 전 인계', '07 교정 후 인계', '08 재개', '02 선택·전달', '09 다음 배정'):
        record = {'step': step}
        for name in ('baseline', 'candidate'):
            summary = results[name]['summary']
            matching = [r for r in (summary or {}).get('rows', []) if r['step'] == step]
            if step in ('05 교정 전 인계', '07 교정 후 인계', '08 재개'):
                values = []
                for item in matching:
                    evidence_path = Path(item['evidence']['path'])
                    try:
                        text = json.loads(evidence_path.read_text()).get('stdout', '')
                    except (OSError, ValueError):
                        text = ''
                    values.append({'path': item['path'], 'harness': item['harness'],
                                   'text': text, 'bytes': len(text.encode()),
                                   'verdict': item['verdict'], 'evidence': item['evidence']})
            else:
                values = [{'path': r['path'], 'harness': r['harness'], 'node': r['node'],
                           'block_bytes': r.get('block_bytes'), 'block_sha256': r.get('block_sha256'),
                           'verdict': r['verdict']} for r in matching]
            if name == 'baseline' and step in ('07 교정 후 인계', '08 재개'):
                for value in values:
                    if '[이후 갱신]' not in value.get('text', ''):
                        value['verdict'] = '기준 없음'
            record[name] = values if values else '기준 없음' if name == 'baseline' else '미확인'
        table.append(record)
        if isinstance(record['baseline'], list) and isinstance(record['candidate'], list):
            def key(item):
                return (item['path'], item['harness'], item.get('node', ''))
            previous = {key(item): item for item in record['baseline']}
            for item in record['candidate']:
                old = previous.get(key(item), {})
                field = 'block_bytes' if step.startswith(('02', '09')) else 'bytes'
                if isinstance(old.get(field), int) and isinstance(item.get(field), int):
                    item['delta_bytes'] = item[field] - old[field]
    result = {'baseline': baseline, 'candidate': results['candidate']['summary'] and results['candidate']['summary']['source_sha'],
              'results': {k: {'exit': v['exit'], 'command_result': v['command_result']} for k, v in results.items()},
              'table': table, 'limitations': ['readiness and predecessor launches are synthetic',
                  'separate temporary roots and attempt IDs affect full text and hashes']}
    (output / 'comparison.json').write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
    manifests = []
    for path in sorted(p for p in raw.rglob('*') if p.is_file()):
        data = path.read_bytes()
        manifests.append({'path': str(path.resolve()), 'sha256': digest(data), 'bytes': len(data),
                          'lifetime': 'cycle' if persistent else 'command', 'access': 'owner and evaluator; synthetic only'})
    (output / 'raw-manifest.json').write_text(json.dumps({'files': manifests}, indent=2, ensure_ascii=False) + '\n')
    print('| 단계 | 기준 | 후보 |')
    print('| --- | --- | --- |')
    for entry in table:
        def cells(value):
            if isinstance(value, str):
                return value
            return ', '.join(f"{v['path']}/{v['harness']}: {v.get('bytes', v.get('block_bytes', '기준 없음'))} B"
                             f"{', Δ ' + str(v['delta_bytes']) + ' B' if 'delta_bytes' in v else ''} ({v['verdict']})"
                             for v in value)
        print(f"| {entry['step']} | {cells(entry['baseline'])} | {cells(entry['candidate'])} |")
    return (0 if all(v['summary'] is not None for v in results.values())
            and not results['candidate']['summary']['failures'] else 1)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode', choices=['replay', 'compare', 'native'], default='replay')
    p.add_argument('--raw-dir', type=Path)
    p.add_argument('--output', type=Path)
    p.add_argument('--runtime-dir', type=Path)
    p.add_argument('--baseline')
    p.add_argument('--harness', choices=['claude', 'codex', 'opencode'])
    args = p.parse_args()
    if args.mode == 'native':
        p.error('native 측정은 test 단계가 별도 경로로 수행')
    if bool(args.raw_dir) != bool(args.output):
        p.error('--raw-dir and --output must be specified together')
    if args.raw_dir and (under(args.raw_dir, args.output) or under(args.output, args.raw_dir)):
        p.error('--raw-dir and --output must be disjoint')
    if args.raw_dir and not allowed_scenario_path(args.raw_dir, 0):
        p.error('--raw-dir must be under the raw data root or /tmp')
    if args.output and not allowed_scenario_path(args.output, 1):
        p.error('--output must be under the canonical artifact root or /tmp')
    if args.runtime_dir:
        if not allowed_scenario_path(args.runtime_dir, 2):
            p.error('--runtime-dir must be under the runtime root or /tmp')
        args.runtime_dir.mkdir(parents=True, exist_ok=True)
    if args.mode == 'compare' and not args.baseline:
        p.error('--mode compare requires --baseline')
    with scenario_scratch(args.runtime_dir, args.output) as scratch:
        if args.mode == 'compare' and not args.raw_dir:
            # Child replay CLI accepts /tmp for ephemeral raw and output. Keep
            # these separate from an explicitly selected runtime directory.
            with tempfile.TemporaryDirectory(prefix='memory-scenario-results-', dir='/tmp') as results:
                root = Path(results)
                return run_compare(root / 'raw', root / 'output', scratch, args.baseline, False)
        raw = args.raw_dir.resolve() if args.raw_dir else scratch / 'raw'
        output = args.output.resolve() if args.output else scratch / 'output'
        if args.mode == 'compare':
            return run_compare(raw, output, scratch, args.baseline, bool(args.raw_dir))
        return run_replay(raw, output, scratch, bool(args.raw_dir))


if __name__ == '__main__':
    raise SystemExit(main())
