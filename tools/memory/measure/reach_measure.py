#!/usr/bin/env python3
"""Does memory reach the session that needs it? (read-only measurement)

  count   candidates, session-start summaries and first worker prompts
  sample  draw the relevance sample (seed 1223) into a private file to be judged
  score   counts from a judged file, plus the word-overlap simulation on its lines

Stdout carries counts only. The sample file holds prompt and record text.
"""
import argparse
import collections
import datetime
import functools
import glob
import json
import math
import random
import re
import shlex
import sys
from pathlib import Path

import measure_common as common

sys.path.insert(0, str(common.REPO_ROOT / "utilities"))
from claude_project_dir import encode_project_dir  # noqa: E402
import prompt_recall_query as recall  # noqa: E402

RECORD_ID = r"([a-z][a-z0-9-]*_[^\s\"'`;|&)<>]+_[0-9a-f]{6})"
ID_RE = re.compile(RECORD_ID)
CANDIDATE_LINE = re.compile(r"^- \[([^/\]]+)/([^\]]+)\] ([^\s:]+): (.*)$")
# A personal example's line carries its id only as the argument of the command that opens it.
EXAMPLE_LINE = re.compile(r"^- \[([^/\]]+)/(personal-example)\] (`+)mem show (.+?)\3: (.*)$")
DONE_HEADLINE = re.compile(r"\W*\[?(이행|해결|완료)")
SUMMARY_TITLE = "Unified memory (session-start summary)"
CANDIDATE_TITLE = "# Memory candidates"
SIGNAL_LINE = re.compile(r"^- durable \d+ >|working record\(s\) near expiry")
CEILING_LINE = re.compile(r"^- durable \d+ >")
PREFERENCE_START = "# Saved preferences (bodies"
PREFERENCE_END = "# End of saved preferences"
RULE_TYPES = ("preference", "user-correction")
THRESHOLDS = (0.10, 0.15, 0.20)
# Who an input is from: what the person typed, the person's answer on the question board (the runtime
# carries it), another session, the runtime itself.
SENDERS = ("person", "person-answer", "session", "runtime")
SAMPLE_PROMPT_CHARS = 1500
WORKER_HARNESSES = ("claude", "codex", "opencode")


# ---------- transcripts ----------
def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") if isinstance(part, dict) else str(part)
                         for part in content)
    return ""


@functools.lru_cache(maxsize=None)
def _readers():
    """``(peer-message, session_tidy, the openings of a delivered answer)``."""
    import session_tidy
    line = json.loads((common.REPO_ROOT / "tools/i18n/messages.json").read_text(encoding="utf-8"))
    openings = tuple(text.partition("{answer}")[0] for text in line["messages"]["delivery_line.answered"].values())
    return recall._peer(), session_tidy, openings


def sender_of(prompt):
    """One of ``SENDERS``, by the framing of the text alone: a seal may be gone when a sample is drawn,
    so this tells what an input looks like and proves nothing (the prompt hook asks the seal)."""
    peer, tidy, answered = _readers()
    text = tidy.runtime_prompt_text(prompt).lstrip()
    blocks = tidy.runtime_turn_source(text)
    if blocks:
        return "session" if blocks == "peer" else "runtime"
    if text.startswith(answered):
        return "person-answer"
    if text.startswith("<local-command-") or recall.NOTICE_LINE.match(text) or recall.NOTICE_MARK in text:
        return "runtime"
    if text.startswith("<cross-session-message") or re.match(r"Another Claude session sent\b[^:\n]*:", text):
        return "session"
    return "session" if peer.looks_like_peer_text(text) else "person"


def old_sample_sender(prompt):
    """The same for a file drawn before 2026-12-25, which names no sender. Its prompt may be cut, and a
    runtime block that lost its end is still the runtime's."""
    cut = len(prompt) == SAMPLE_PROMPT_CHARS
    return "runtime" if cut and recall.NOTICE_BLOCK.match(prompt.lstrip()) else sender_of(prompt)


def _rows(path, markers):
    try:
        handle = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with handle:
        for line in handle:
            if not any(marker in line for marker in markers):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def candidate_of(line):
    """``(tier, type, id, headline)`` of one candidate line, else None. A command is read, never run."""
    match = CANDIDATE_LINE.match(line)
    if match:
        return match.groups()
    match = EXAMPLE_LINE.match(line)
    if not match:
        return None
    tier, rtype, _fence, argument, headline = match.groups()
    try:
        rid = shlex.split(argument)[-1]
    except (ValueError, IndexError):
        return None
    # Only the exact argument the renderer writes: one quoted id, after ``--`` when it starts with a dash.
    if argument != ("-- " if rid.startswith("-") else "") + shlex.quote(rid):
        return None
    return tier, rtype, rid, headline


def scan_session(path):
    """``(turns, starts, injections, compactions)`` of one main-session transcript.

    An injection's ``asked`` is the input it was shown for: the turn's own prompt, or one that arrived
    while the turn was running, which Claude keeps as a ``queued_command`` row and not as a turn.
    A prompt the harness laid down itself (``isMeta``: another session's native message, a synthetic
    continuation) also submits and shows a candidate block, but it is no turn of the person's, so it
    becomes ``asked`` the same way, and the block after it is not the previous turn's."""
    turns, starts, injections, compactions = [], [], [], []
    current, asked, last_text = None, None, ""
    markers = ('"type":"user"', '"type":"assistant"', "hook_additional_context",
               '"tool_use"', '"compact_boundary"', '"queued_command"')
    for row in _rows(path, markers):
        if row.get("subtype") == "compact_boundary":
            compactions.append(row.get("timestamp", ""))
            continue
        if row.get("isSidechain"):
            continue
        kind, stamp = row.get("type"), row.get("timestamp", "")
        if kind == "user":
            content = (row.get("message") or {}).get("content")
            if isinstance(content, list) and any(
                    isinstance(x, dict) and x.get("type") == "tool_result" for x in content):
                continue
            if row.get("isCompactSummary"):
                continue
            prompt = _text(content)
            if not prompt.strip():
                continue
            if row.get("isMeta"):
                asked = {"prompt": prompt, "resp": [], "prev": last_text[-300:]}
                continue
            current = {"ts": stamp, "prompt": prompt, "cands": [], "shows": set(),
                       "resp": [], "prev": last_text[-300:]}
            turns.append(current)
            asked = current
        elif kind == "attachment":
            attachment = row.get("attachment") or {}
            if attachment.get("type") == "queued_command" and _text(attachment.get("prompt")).strip():
                asked = {"prompt": _text(attachment.get("prompt")), "resp": [], "prev": last_text[-300:]}
            if attachment.get("type") != "hook_additional_context":
                continue
            body = _text(attachment.get("content"))
            event = attachment.get("hookEvent") or attachment.get("hookName") or ""
            if CANDIDATE_TITLE in body and event.startswith("UserPromptSubmit") and current:
                found = []
                for line in body[body.index(CANDIDATE_TITLE):].split("\n")[1:]:
                    candidate = candidate_of(line)
                    if candidate:
                        found.append(candidate)
                if found:
                    current["cands"] += found
                    injections.append({"ts": stamp, "cands": found, "turn": len(turns) - 1, "asked": asked})
            if SUMMARY_TITLE in body and event.startswith("SessionStart"):
                starts.append({"ts": stamp, "block": body[body.index(SUMMARY_TITLE):],
                               "hook": attachment.get("hookName")})
        elif kind == "assistant" and current:
            for part in (row.get("message") or {}).get("content") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use":
                    command = (part.get("input") or {}).get("command") or ""
                    # "Opened": the id appears in a show command or a direct store read.
                    if "memory.db" in command or (
                            re.search(r"\bshow\b", command)
                            and re.search(r"mem(\.py)?\b|\$\{?M", command)):
                        current["shows"].update(ID_RE.findall(command))
                elif part.get("type") == "text":
                    last_text = part.get("text", "")
                    for heard in (current, asked) if asked is not current else (current,):
                        if len(heard["resp"]) < 3:
                            heard["resp"].append(last_text[:200])
    return turns, starts, injections, compactions


def project_sessions(transcripts, folder, cut, until):
    """Sessions of one project folder with anything inside the window."""
    # Claude may name the directory after the path as typed or after its physical path.
    names = {encode_project_dir(folder), encode_project_dir(Path(folder).resolve())}
    floor = datetime.datetime.fromisoformat(cut + "+00:00").timestamp()
    sessions = {}
    for path in sorted(p for name in names for p in glob.glob(str(Path(transcripts) / name / "*.jsonl"))):
        try:
            if Path(path).stat().st_mtime < floor:
                continue
        except OSError:
            continue
        turns, starts, injections, compactions = scan_session(path)
        turns = [t for t in turns if t["ts"][:19] <= until]
        injections = [j for j in injections if cut <= j["ts"][:19] <= until]
        starts = [s for s in starts if cut <= s["ts"][:19] <= until]
        sessions[Path(path).stem] = (turns, starts, injections, compactions)
    return sessions


def load_projects(args):
    until = common.utc_stamp(args.until)
    cut = (datetime.datetime.fromisoformat(until)
           - datetime.timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%S")
    projects = collections.OrderedDict()
    for folder in args.project or []:
        absolute = Path(folder).expanduser().absolute()
        if absolute.name in projects:
            raise SystemExit("reach: two --project folders share a name")
        projects[absolute.name] = project_sessions(args.transcripts, absolute, cut, until)
    return projects, cut, until


# ---------- count ----------
def count_candidates(projects):
    total = collections.Counter()
    distinct, per_session_max = set(), 0
    for sessions in projects.values():
        for turns, _starts, injections, compactions in sessions.values():
            if not injections:
                continue
            total["sessions"] += 1
            seen, segments = collections.Counter(), collections.Counter()
            for injection in injections:
                turn = turns[injection["turn"]] if injection["turn"] < len(turns) else None
                ids = [c[2] for c in injection["cands"]]
                total["injections"] += 1
                total["lines"] += len(ids)
                opened = set(ids) & turn["shows"] if turn else set()
                total["injections_opened_same_turn"] += bool(opened)
                total["lines_opened_same_turn"] += len(opened)
                segment = sum(x <= injection["ts"] for x in compactions)
                for candidate in injection["cands"]:
                    seen[candidate[2]] += 1
                    segments[(segment, candidate[2])] += 1
                    total["done_headline_lines"] += bool(DONE_HEADLINE.match(candidate[3]))
            total["repeated_lines"] += sum(v - 1 for v in seen.values())
            total["repeated_within_compaction_segment"] += sum(v - 1 for v in segments.values())
            distinct.update(seen)
            per_session_max = max(per_session_max, max(seen.values(), default=0))
    keys = ("sessions", "injections", "lines", "repeated_lines", "repeated_within_compaction_segment",
            "injections_opened_same_turn", "lines_opened_same_turn", "done_headline_lines")
    out = {key: total[key] for key in keys}
    out["repeated_percent"] = common.share(total["repeated_lines"], total["lines"])[2]
    out["opened_same_turn_percent"] = common.share(
        total["injections_opened_same_turn"], total["injections"])[2]
    out["distinct_records"] = len(distinct)
    out["max_repeats_of_one_record_in_a_session"] = per_session_max
    return out


def first_line(body):
    """The line a summary shows for a body (``mem``'s own rule)."""
    for line in body.splitlines():
        line = line.strip()
        if line and not line.startswith(("---", "#")):
            return line
    return body.strip()


def record_index(con):
    """Lookups that map a printed summary line back to its record."""
    by_id, by_suffix, by_text = {}, collections.defaultdict(list), []
    for rid, rtype, scope, body, topics in con.execute(
            "SELECT id,type,scope,body,topics FROM records"):
        item = (rid, rtype, scope, "audience:" in (topics or ""))
        by_id[rid] = item
        by_suffix[rid[-6:]].append(item)
        by_text.append((first_line(body or ""), item))
    return by_id, by_suffix, by_text


def resolve_line(section, line, index, cache):
    """The record a summary line shows: by the id or id handle it prints, else by its text."""
    if (section, line) in cache:
        return cache[(section, line)]
    by_id, by_suffix, by_text = index
    found = None
    pending = re.match(r"- \[pending:([^\]]+)\] ", line)
    text = line[pending.end():] if pending else line[2:]
    handle = re.search(r"[\s_\[(·#]([0-9a-f]{6})[\])]?\s*$", line)
    if pending:
        found = by_id.get(pending.group(1))
    if found is None and handle and len(by_suffix.get(handle.group(1), ())) == 1:
        found = by_suffix[handle.group(1)][0]
    if found is None:
        if not section.startswith("Working"):  # other sections print "[type] text"
            text = re.sub(r"^\[[^\]]+\] ", "", text)
        key = text[:40].strip()
        if len(key) >= 12:
            found = next((item for body, item in by_text if body.startswith(key)), None)
    cache[(section, line)] = found
    return found


def summary_lines(block):
    """``[(section, line)]`` of the memory lines of one summary (signal lines left out)."""
    section, out = "", []
    for line in block.split("\n"):
        if line.startswith("## "):
            section = line[3:].strip()
        elif line.startswith("- ") and not SIGNAL_LINE.search(line):
            out.append((section, line))
    return out


def count_session_starts(projects, index):
    cache, out = {}, {"summaries": 0, "memory_lines": 0, "by_project": {}}
    rules, common_rules = set(), set()
    totals = collections.Counter()
    for label, sessions in projects.items():
        durable_sets, distinct_durable, summaries = collections.Counter(), set(), 0
        for _turns, starts, _injections, _compactions in sessions.values():
            for start in starts:
                summaries += 1
                lines = summary_lines(start["block"])
                totals["memory_lines"] += len(lines)
                totals["ceiling_signal_lines"] += sum(
                    bool(CEILING_LINE.match(x)) for x in start["block"].split("\n"))
                durable = frozenset(line for section, line in lines if section.startswith("Durable"))
                durable_sets[durable] += 1
                distinct_durable |= durable
                has_common_rule = False
                for section, line in lines:
                    record = resolve_line(section, line, index, cache) if index else None
                    if record is None:
                        totals["unmatched_lines"] += 1
                        continue
                    rid, rtype, scope, audience = record
                    totals["common_record_lines"] += scope == "global"
                    if rtype in RULE_TYPES or audience:
                        totals["rule_lines"] += 1
                        rules.add(rid)
                        if scope == "global":
                            common_rules.add(rid)
                            has_common_rule = True
                totals["summaries_with_common_rule"] += has_common_rule
        out["summaries"] += summaries
        out["by_project"][label] = {
            "summaries": summaries, "distinct_durable_lines": len(distinct_durable),
            "summaries_with_the_most_common_durable_set": max(durable_sets.values(), default=0)}
    for key in ("memory_lines", "unmatched_lines", "common_record_lines", "rule_lines",
                "summaries_with_common_rule", "ceiling_signal_lines"):
        out[key] = totals[key]
    out["distinct_rule_records"] = len(rules)
    out["distinct_common_rule_records"] = len(common_rules)
    return out


def preference_block(prompt):
    start = prompt.find(PREFERENCE_START)
    if start < 0:
        return ""
    end = prompt.find(PREFERENCE_END, start)
    if end < 0:
        end = prompt.find("\nAssignment:", start)
    return prompt[start:end] if end > 0 else prompt[start:start + 7000]


def _registered_worker_prompts(jobs, since, until, unreadable):
    from dispatch_contract import parse_registry_metadata
    from dispatch_registry_archive import archived_rows
    from worker_bootstrap import attempt_launch_evidence, kept_input_evidence, read_kept_input

    failed = []
    lines = archived_rows(jobs, needles=("harness=codex", "harness=opencode"), unreadable=failed)
    try:
        with jobs.open(encoding="utf-8", errors="replace") as live:
            lines.extend(line for line in live if since <= line[:19] <= until)
    except FileNotFoundError:
        pass
    except OSError:
        failed.append(jobs)
    unreadable["registry"] += len(failed)
    attempts = {}
    for line in lines:
        fields = line.rstrip("\n").split("\t")
        if len(fields) != 6 or not since <= fields[0][:19] <= until:
            continue
        meta = parse_registry_metadata(fields[5])
        if meta.get("harness") in ("codex", "opencode") and meta.get("attempt_id"):
            attempts[meta["attempt_id"]] = fields[0], fields[4], meta
    for attempt, (stamp, slug, meta) in attempts.items():
        if not attempt_launch_evidence(meta) or meta.get("session") == "resumed":
            continue
        harness = meta["harness"]
        data, state, _ = read_kept_input(jobs, meta, slug=slug)
        kept = kept_input_evidence(data, state, meta, attempt)
        if kept["state"] != "confirmed" or not kept["head"].strip():
            unreadable[harness] += 1
            continue
        head, form = kept["head"], kept["delivered_evidence"]
        if form == "current":
            # Find the launcher's block even if the work request quotes another header.
            end = (head + "\n").rindex(f"\n{PREFERENCE_END} for attempt {attempt}\n")
            head = head[head.rfind("\n" + PREFERENCE_START, 0, end) + 1:]
        yield stamp, preference_block(head) if form != "none" else "", harness


def worker_prompts(workers, since, until):
    """Read the first input per Claude transcript or fresh registered Codex/OpenCode session."""
    workers = Path(workers)
    out = []
    unreadable = collections.Counter()
    for path in glob.glob(str(workers / "*" / "projects" / "*" / "*.jsonl")):
        try:
            row = next(row for row in _rows(path, ('"type":"user"',))
                       if row.get("type") == "user" and not row.get("isMeta"))
            stamp = row["timestamp"]
            if not isinstance(stamp, str) or stamp[10:11] != "T":
                raise ValueError
            if since <= stamp[:19] <= until:
                block = preference_block(_text(row["message"]["content"]))
                block.encode("utf-8")
                out.append((stamp, block, "claude"))
        except (OSError, StopIteration, KeyError, TypeError, ValueError):
            unreadable["claude"] += 1
    if workers.parts[-2:] == ("homes", "workers"):
        out.extend(_registered_worker_prompts(workers.parent.parent / "jobs.log", since, until, unreadable))
    return sorted(out, reverse=True), unreadable


def count_workers(rows):
    ids, totals, sizes = collections.Counter(), collections.Counter(), []
    for _stamp, block in rows:
        bodies = len(re.findall(r"(?m)^\s*## \[[^\]]+\] \S+ \(", block))
        titles = len(re.findall(r"(?m)^\s*- \[[^\]]+\] \S+_[0-9a-f]{6}", block))
        totals["bodies"] += bodies
        totals["titles"] += titles
        if bodies + titles:
            totals["with_memory"] += 1
            sizes.append(len(block.encode("utf-8")))
        ids.update(re.findall(r"(?m)^(?:## \[[^\]]+\]|- \[[^\]]+\]) (\S+_[0-9a-f]{6})", block))
    deliveries = sum(ids.values())
    top = sum(v for _, v in ids.most_common(10))
    return {
        "workers": len(rows),
        "with_memory": totals["with_memory"],
        "without_memory": common.share(len(rows) - totals["with_memory"], len(rows)),
        "bodies": totals["bodies"], "titles": totals["titles"],
        "average_block_bytes": sum(sizes) // len(sizes) if sizes else 0,
        "deliveries": deliveries, "distinct_records": len(ids),
        "top10_share": common.share(top, deliveries),
    }


def command_count(args):
    projects, cut, until = load_projects(args)
    con = None if args.no_db else common.open_readonly(args.db)
    report = {"window": {"from": cut, "until": until}}
    if projects:
        report["candidates"] = count_candidates(projects)
        report["session_start"] = count_session_starts(
            projects, record_index(con) if con else None)
    rows, unreadable = worker_prompts(args.workers, common.utc_stamp(args.worker_since) if args.worker_since
                                      else "", until)
    selected = rows[:args.last] if args.last else rows
    report["workers"] = count_workers([(stamp, block) for stamp, block, _ in selected])
    report["workers"]["by_harness"] = {
        name: {**count_workers([(stamp, block) for stamp, block, harness in selected if harness == name]),
               "unreadable": unreadable[name]}
        for name in WORKER_HARNESSES
    }
    report["workers"]["unreadable_registry"] = unreadable["registry"]
    common.emit(report)
    return 0


# ---------- sample ----------
def draw_sample(projects, size=100, sessions_per_project=5, starts_per_project=10, sender=None):
    """``sender`` draws only inputs from that one of ``SENDERS``, over every session that has them (some
    are rare), and no session starts."""
    rng = random.Random(common.SEED)
    items, start_items = [], []
    base, extra = divmod(size, len(projects))
    for order, (label, sessions) in enumerate(projects.items()):
        want = base + (order < extra)
        keys = sorted(k for k, v in sessions.items() if v[2])
        picked = keys if sender else sorted(rng.sample(keys, min(sessions_per_project, len(keys))))
        population = [(k, i) for k in picked for i in range(len(sessions[k][2]))
                      if not sender or sender_of(sessions[k][2][i]["asked"]["prompt"]) == sender]
        for key, i in rng.sample(population, min(want, len(population))):
            turns, _starts, injections, _compactions = sessions[key]
            turn, asked = turns[injections[i]["turn"]], injections[i]["asked"]
            items.append({
                "project": label, "session": key, "ts": injections[i]["ts"], "sender": sender_of(asked["prompt"]),
                "prompt": asked["prompt"][:SAMPLE_PROMPT_CHARS], "prev": asked["prev"], "resp": asked["resp"],
                "cands": injections[i]["cands"],
                "read": bool({c[2] for c in injections[i]["cands"]} & turn["shows"]),
                "judgment_per_line": []})
        every_start = [(k, i) for k in keys for i in range(len(sessions[k][1]))]
        for key, i in [] if sender else rng.sample(every_start, min(starts_per_project, len(every_start))):
            turns, starts, _injections, _compactions = sessions[key]
            start = starts[i]
            before = [t for t in turns if t["ts"] <= start["ts"]]
            work = next((t for t in turns if t["ts"] > start["ts"] and t["resp"]
                         and not t["prompt"].lstrip().startswith(("<local-command", "<command-"))),
                        None)
            start_items.append({
                "project": label, "session": key, "ts": start["ts"], "hook": start["hook"],
                "before": before[-1]["prompt"][:800] if before else "",
                "work": work["prompt"][:1200] if work else "",
                "workresp": work["resp"] if work else [], "block": start["block"],
                "lines": [line for _section, line in summary_lines(start["block"])],
                "line_judgments": []})
    return items, start_items


def command_sample(args):
    projects, cut, until = load_projects(args)
    if not projects:
        raise SystemExit("reach: sample needs at least one --project folder")
    items, starts = draw_sample(projects, size=args.size, sender=args.sender)
    common.write_private(args.out, {
        "seed": common.SEED, "rubric": common.rubric("reach"),
        "window": {"from": cut, "until": until}, "inputs": items, "session_starts": starts})
    common.emit({"inputs": len(items), "lines": sum(len(i["cands"]) for i in items),
                 "inputs_by_sender": dict(collections.Counter(i["sender"] for i in items)),
                 "session_starts": len(starts)})
    return 0


# ---------- score ----------
def bootstrap_interval(items, pick, rounds=4000):
    """95% interval of a line share, resampling whole sessions."""
    clusters = collections.defaultdict(lambda: [0, 0])
    for item in items:
        cluster = clusters[item["session"]]
        cluster[0] += pick(item)
        cluster[1] += len(item["judgment_per_line"])
    rng = random.Random(common.SEED)
    values, groups = [], list(clusters.values())
    for _ in range(rounds):
        drawn = rng.choices(groups, k=len(groups))
        whole = sum(g[1] for g in drawn)
        values.append(sum(g[0] for g in drawn) / whole if whole else 0)
    values.sort()
    return [round(100 * values[int(rounds * 0.025)], 1), round(100 * values[int(rounds * 0.975) - 1], 1)]


def score_inputs(items):
    judged = [i for i in items
              if i.get("judgment_per_line") and len(i["judgment_per_line"]) == len(i["cands"])]
    direct = lambda i: sum(x == 2 for x in i["judgment_per_line"])
    near = lambda i: sum(x > 0 for x in i["judgment_per_line"])

    def block(rows):
        lines = sum(len(i["judgment_per_line"]) for i in rows)
        return {"inputs": len(rows),
                "lines_direct": common.share(sum(map(direct, rows)), lines),
                "lines_direct_or_nearby": common.share(sum(map(near, rows)), lines),
                "inputs_with_a_direct_line": common.share(sum(direct(i) > 0 for i in rows), len(rows)),
                "inputs_with_any_line": common.share(sum(near(i) > 0 for i in rows), len(rows))}

    out = {"unjudged_inputs": len(items) - len(judged), **block(judged)}
    if judged:
        out["lines_direct_ci95"] = bootstrap_interval(judged, direct)
        out["lines_direct_or_nearby_ci95"] = bootstrap_interval(judged, near)
    out["by_project"] = {label: block([i for i in judged if i["project"] == label])
                         for label in sorted({i["project"] for i in judged})}
    senders = [(i.get("sender") or old_sample_sender(i["prompt"]), i) for i in judged]
    out["by_sender"] = {name: block([i for sender, i in senders if sender == name])
                        for name in SENDERS if any(sender == name for sender, _ in senders)}
    return out


def score_starts(starts):
    """Open-work lines judged directly related to the first work after the summary.

    A new sample marks each line (``line_judgments``); the 2026-12-23 file holds a
    count per summary (``relevant_lines``), all of it on open-work lines.
    """
    totals = collections.Counter()
    for start in starts:
        lines = summary_lines(start["block"])
        marks = start.get("line_judgments")
        if marks and len(marks) == len(lines):
            relevant = sum(bool(x) for x in marks)
            open_relevant = sum(bool(x) for x, (section, _) in zip(marks, lines)
                                if section.startswith("Working"))
        elif start.get("relevant_lines") is not None:
            relevant = open_relevant = start["relevant_lines"]
        else:
            totals["unjudged"] += 1
            continue
        totals["judged"] += 1
        totals["with_relevant"] += relevant > 0
        totals["lines"] += len(lines)
        totals["open_lines"] += sum(section.startswith("Working") for section, _ in lines)
        totals["relevant"] += relevant
        totals["open_relevant"] += open_relevant
    return {"summaries_judged": totals["judged"], "summaries_unjudged": totals["unjudged"],
            "summaries_with_a_relevant_line": common.share(totals["with_relevant"], totals["judged"]),
            "relevant_lines": common.share(totals["relevant"], totals["lines"]),
            "relevant_open_work_lines": common.share(totals["open_relevant"], totals["open_lines"])}


# The overlap simulation is the 2026-12-23 design's calculation, kept as a fixed
# ruler: it does not follow later changes to the production tokenizer.
PARTICLES = ("에서", "으로", "한테", "부터", "까지", "은", "는", "이", "가", "을", "를", "에",
             "와", "과", "도", "만", "의", "로", "께")
SUBTOKEN = re.compile(r"[0-9A-Za-z　-鿿가-힯]+")


def query_terms(text):
    out, seen = [], set()

    def add(term):
        term = '"' + term.replace('"', '""') + '"'
        if term not in seen:
            seen.add(term)
            out.append(term)

    for token in text.split():
        for particle in PARTICLES:
            if token.endswith(particle) and len(token) - len(particle) >= 2:
                token = token[:-len(particle)]
                break
        parts = SUBTOKEN.findall(token)
        if not parts:
            continue
        if len(parts) > 1:
            add(token)
        for part in parts:
            add(part)
    return out


def strip_wrappers(prompt):
    """Drop paste/window wrappers, paths, addresses, identifiers and bare numbers."""
    for pattern in (r"<[^>]{0,200}>", r"\(runtime-from:[^)]*\)", r"(?:/[\w.@~-]+){2,}/?",
                    r"https?://\S+", r"\b[0-9a-f]{8,}\b|\b(?:rt|rq|att|cyc|s)-[0-9a-zA-Z-]+\b",
                    r"\[[^\]]{0,24}\]", r"\b\d[\d:.,-]*\b"):
        prompt = re.sub(pattern, " ", prompt)
    return prompt


def visible_ids(con, label):
    """Active common records plus those of the git project whose name is ``label``."""
    keys = collections.Counter()
    for key, count in con.execute("SELECT cwd_origin,COUNT(*) FROM records "
                                  "WHERE cwd_origin LIKE 'git:%' GROUP BY 1"):
        if key.lower().rstrip("/").endswith("/" + label.lower()):
            keys[key] = count
    project = keys.most_common(1)[0][0] if keys else ""
    return {r[0] for r in con.execute(
        "SELECT id FROM records WHERE status='active' AND (scope='global' OR cwd_origin=?)",
        (project,))}


def overlap_simulation(con, items):
    cache, visible = {}, {}

    def matching(term):
        if term not in cache:
            try:
                cache[term] = {r[0] for r in con.execute(
                    "SELECT id FROM records_capsule_fts WHERE records_capsule_fts MATCH ?", (term,))}
            except Exception:  # a term FTS cannot parse matches nothing
                cache[term] = set()
        return cache[term]

    rows = []
    window = collections.Counter()
    for item in items:
        if len(item.get("judgment_per_line") or []) != len(item["cands"]):
            continue
        label = item["project"]
        if label not in visible:
            visible[label] = visible_ids(con, label)
        seen = visible[label]
        for mode, text in (("raw", item["prompt"]), ("wrappers_removed", strip_wrappers(item["prompt"]))):
            terms = query_terms(text)[:32]
            hits = {t: len(matching(t) & seen) for t in terms}
            weight = {t: math.log(1 + (len(seen) - n + .5) / (n + .5)) for t, n in hits.items()}
            total = sum(weight[t] for t in terms if hits[t]) or 1
            for candidate, judgment in zip(item["cands"], item["judgment_per_line"]):
                covered = sum(weight[t] for t in terms if candidate[2] in matching(t)) / total
                rows.append((mode, covered, judgment))
            if mode == "raw":
                kept = set(query_terms(strip_wrappers(text)))
                window["terms"] += len(terms)
                window["wrapper"] += sum(t not in kept for t in terms)

    def line(subset):
        return {"kept": len(subset),
                "direct": common.share(sum(j == 2 for _, _, j in subset), len(subset)),
                "direct_or_nearby": common.share(sum(j > 0 for _, _, j in subset), len(subset))}

    out = {"wrapper_share_of_32_term_window": common.share(window["wrapper"], window["terms"]),
           "as_shown": line([r for r in rows if r[0] == "raw"])}
    for mode in ("raw", "wrappers_removed"):
        for threshold in THRESHOLDS:
            out[f"{mode}_overlap_at_least_{int(threshold * 100)}"] = line(
                [r for r in rows if r[0] == mode and r[1] >= threshold])
    return out


def command_score(args):
    data = common.read_json(args.file)
    report = {"candidates": score_inputs(data["inputs"]),
              "session_start": score_starts(data.get("session_starts", []))}
    if not args.no_db:
        report["overlap_simulation"] = overlap_simulation(
            common.open_readonly(args.db), data["inputs"])
    common.emit(report)
    return 0


def parser():
    top = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], allow_abbrev=False)
    sub = top.add_subparsers(dest="command", required=True)
    for name, handler in (("count", command_count), ("sample", command_sample),
                          ("score", command_score)):
        one = sub.add_parser(name, allow_abbrev=False)
        one.set_defaults(handler=handler)
        if name != "sample":
            one.add_argument("--db", default=common.default_db())
            one.add_argument("--no-db", action="store_true", help="skip what needs the store")
        if name == "score":
            one.add_argument("file", help="judged sample file")
            continue
        one.add_argument("--project", action="append",
                         help="project folder whose sessions are measured; repeatable, order "
                              "matters for the sample")
        one.add_argument("--transcripts", default=str(Path.home() / ".claude" / "projects"))
        one.add_argument("--days", type=float, default=3.0, help="window length (default 3)")
        one.add_argument("--until", help="window end, ISO time (UTC when no offset); default now")
        if name == "sample":
            one.add_argument("--out", required=True, help="new private file, outside the repository")
            one.add_argument("--size", type=int, default=100)
            one.add_argument("--sender", choices=SENDERS,
                             help="only inputs from this sender: person (typed), person-answer (question "
                                  "board), session, runtime")
        else:
            one.add_argument("--workers", default=str(
                Path.home() / ".local/state/hearting/dispatch/homes/workers"))
            one.add_argument("--worker-since", help="only workers started at or after this time")
            one.add_argument("--last", type=int, help="only the latest N workers")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
