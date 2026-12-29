#!/usr/bin/env python3
"""``hearting run session_tidy structure``: classify older unclassified memory records (memory-system D-91).

An explicit foreground command.  Each batch selects this project's oldest unclassified records (the
current-read fence, preferences and profiles excluded, records already reviewed left out), gives their
cards to the same memory worker the conversation tidy uses, and applies its answer with
``mem tidy-apply``: classification only, kept in local tables, reversible with ``mem tidy-undo <batch>``.
Records, sync and delivery do not change.  A worker session is refused.  A failed batch marks its
records ``failed`` so the next run moves on to later records.

Where the user set a list of the project's parts, a record without a topic gets its topic and its part in
one batch; when none is left, the batches give the other records their part alone (``"fill": "parts"``),
so undoing one of those takes back parts and nothing else.  Without a list no part is asked for.

When neither is left, the batches give the records that have none a short title alone (``"fill": "titles"``,
memory-system D-99): every visible record of the project but the types tidy never touches, a preference
included.  A record that has a valid one is passed over; undoing such a batch takes back its short titles alone.

``--global`` does the last two for the records of every project (D-101, D-103), each batch one of them: a part
alone once the user listed parts for them, then a short title alone.  They get no topic.  It runs from any
project's folder, which only seats the worker.
"""
from __future__ import annotations

import datetime
import hashlib
import itertools
import json
import os
from pathlib import Path
import sys
import time
from typing import Optional

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import session_tidy as st  # noqa: E402
import session_tidy_runner as runner  # noqa: E402
import tidy_decisions as td  # noqa: E402

MAX_BATCH = 40
MAX_BATCHES = 50
LOCK_NOTICE = 5.0       # another tidy is running: say so after this long, then wait for it
BETWEEN_BATCHES = 1.0   # a tidy already waiting for the lock takes its turn between two batches


def _batch_id() -> str:
    return "s-" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + os.urandom(3).hex()


def _clamp(value, low, high, default) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _project(mem, structure, cwd: str, everywhere: bool) -> str:
    return structure.EVERY_PROJECT if everywhere else td.project_origin(mem, cwd)


def build_input(mem, structure, cwd: str, batch: str, *, size: int, include_reviewed: bool,
                exclude=(), everywhere: bool = False) -> Optional[dict]:
    """The structure-mode input document for one batch, read from one snapshot; None when nothing is left.
    ``exclude``: records an earlier batch of this run already offered; ``everywhere``: the records of every
    project, which get a part alone or a short title alone."""
    project = _project(mem, structure, cwd, everywhere)

    def read(con):
        # One committed state, read only: the serving store is not opened for writing (a dry run
        # leaves the database file byte for byte as it was).
        parts = structure.part_list(mem, con, project)
        # What no batch looked at comes first, records without a topic before those that lack only a part;
        # a record that lacks only its short title comes after all of these.
        kinds = [("parts", structure.select_without_part)]
        if not everywhere:
            kinds.insert(0, ("", structure.select_unclassified))
        rounds = (False, True) if include_reviewed else (False,)
        for again, (fill, select) in [*itertools.product(rounds, kinds),
                                      *((again, ("titles", structure.select_without_title)) for again in rounds)]:
            ids = select(mem, con, project, limit=size, include_reviewed=again, exclude=exclude)
            if ids:
                break
        if not ids:
            return None
        if fill == "titles" or everywhere:
            return parts, fill, [structure.title_card(mem, con, rid) for rid in ids], [], [], [], structure.bases_of(con, ids)
        visible = structure.fence_ids(mem, con, project)
        hist_visible = structure.history_visible_ids(mem, con, project)
        cards = [structure.record_card(mem, con, rid, visible=visible, hist_visible=hist_visible,
                                       parts=structure.part_names(parts)) for rid in ids]
        groups, linked, vocabulary = [], [], []
        if not fill:
            groups = structure.mechanical_groups(mem, con, ids, project, visible=visible)
            linked = structure.linked_context(mem, con, ids, project, visible=visible, hist_visible=hist_visible)
            vocabulary = structure.topic_vocabulary(mem, con, project, visible=visible, ids=ids)
        offered = [*ids, *(rid for g in groups for rid in g["ids"]), *(c["id"] for c in linked)]
        return parts, fill, cards, groups, linked, vocabulary, structure.bases_of(con, offered)

    found = mem._one_committed_state(read)
    if found is None:
        return None
    parts, fill, cards, groups, linked, vocabulary, bases = found
    doc = {"schema_version": 1, "mode": "structure", "batch_id": batch, "cwd": cwd, "project_key": project,
           "records": [c for c in cards if c], "topic_vocabulary": vocabulary, "mechanical_groups": groups,
           "linked_context": linked, "bases": bases,
           "limits": {"max_classify": MAX_BATCH, "max_topics": structure.MAX_TOPICS_PER_ACTION,
                      "max_candidates": structure.MAX_CANDIDATES}}
    if fill == "titles":
        doc["limits"] = {"max_classify": MAX_BATCH, "max_short_title": structure.MAX_TITLE}
    elif parts:
        doc["project_parts"] = structure.offered_parts(parts)
        doc["limits"]["max_parts"] = structure.MAX_PARTS
    if fill:
        doc["fill"] = fill
    return doc


def _nothing_left(mem, structure, cwd: str, everywhere: bool = False) -> str:
    project = _project(mem, structure, cwd, everywhere)
    parts, problem = mem._one_committed_state(lambda con: (
        structure.part_list(mem, con, project), structure.part_list_problem(mem, con, project)))
    if everywhere:  # `mem topics` says it of a project's list; these records have no other place that does
        return ("[tidy] 모든 프로젝트의 기억에 " + ("부분을 더 붙일 기록 없음 · " if parts else "")
                + "짧은 제목을 더 붙일 기록 없음" + (f" ({problem})" if problem else ""))
    return ("[tidy] 미분류 기록 없음" + (" · 부분을 더 붙일 기록 없음" if parts else "")
            + " · 짧은 제목을 더 붙일 기록 없음")


def list_batches(mem, structure, cwd: str, everywhere: bool = False) -> int:
    project = _project(mem, structure, cwd, everywhere)
    rows = mem._one_committed_state(lambda con: structure.batches(con, mem.project_names(project, con)))
    if not rows:
        print("[tidy] 모든 프로젝트의 기억에 부분이나 짧은 제목을 붙인 묶음이 없습니다" if everywhere else
              "[tidy] 이 프로젝트의 분류 묶음이 없습니다")
        return 0
    for row in rows:
        batch = row["batch"]
        extra = f" · 분류만: mem tidy-undo {batch} --classification-only" if row["mode"] == "conversation" else ""
        parts = "".join(f"{word} {row[name]} · " for name, word in (("parts", "부분"), ("titles", "짧은 제목"))
                        if row[name])
        print(f"[tidy] 묶음 {batch} [{row['mode']}] 주제 {row['topics']} · 후보 {row['candidates']} · {parts}"
              f"검토 {row['reviews']} · {row['first']} — 되돌리기: mem tidy-undo {batch}{extra}")
    return 0


def _mark_failed(mem, structure, doc: dict) -> None:
    rows = [(card["id"], doc["batch_id"], doc["project_key"], "structure", doc["bases"].get(card["id"]), "failed")
            for card in doc["records"] if doc["bases"].get(card["id"])]
    if doc.get("fill") == "titles":
        mem.structure_review_write(rows, titles=True)
    if not doc.get("fill"):
        mem.structure_review_write(rows)
    if "project_parts" in doc:
        mem.structure_review_write(rows, parts=[row["part"] for row in doc["project_parts"]])


def run_batch(mem, structure, cwd: str, harness: str, doc: dict) -> tuple:
    """Dispatch one structure batch and apply its answer → (exit code, summary line)."""
    batch = doc["batch_id"]
    run_dir = st.ensure_dir(runner._runs_dir() / batch)
    path = run_dir / "input_v1.json"
    st.atomic_write_json(path, doc)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    allowed = {c["id"] for c in doc["records"]} | {rid for g in doc["mechanical_groups"] for rid in g["ids"]} | {
        c["id"] for c in doc["linked_context"]}
    bundle = runner.Bundle(path, digest, cursors=[], empty=False, unread=[], allowed_ids=allowed)
    bundle.mode, bundle.fill = "structure", doc.get("fill", "")
    item = {"id": batch, "harness": harness, "sid": "", "cwd": cwd, "seat": {}, "origin": "structure"}
    clean = False
    try:
        item["exchange"] = str(runner.prepare_exchange(item, batch, bundle))
        receipt = runner.dispatch_worker(item, batch, run_dir, bundle)
        runner.wait_worker(receipt, run_dir, bundle.exchange / "actions.json")
        runner.validate_actions(run_dir, batch, bundle)
        line = runner.apply_actions(item, run_dir, bundle)
        clean = True
        return 0, line
    except runner.RunnerFailure as exc:
        _mark_failed(mem, structure, doc)
        return 1, (f"[tidy] 묶음 {batch}: 구조 정리 실패 — {str(exc)[:160]} (이 묶음의 기록은 다음 실행에서 건너뜀 · "
                   f"다시 넣으려면: mem tidy-undo {batch})")
    finally:
        runner.end_batch_files(item, run_dir, clean)


def _take_lock():
    """The one tidy lock, waiting for a running tidy as long as the queue's own runner would; None past that."""
    fd = runner.acquire_runner_lock(LOCK_NOTICE)
    if fd is None:
        wait = runner.tunable("LOCK_WAIT")
        print(f"[tidy] 다른 정리가 실행 중입니다. 끝나기를 기다립니다(최대 {wait / 60:.0f}분)", flush=True)
        fd = runner.acquire_runner_lock(wait)
    return fd


def run(cwd: str, harness: str, *, batch_size: int = MAX_BATCH, batches: int = 1, dry_run: bool = False,
        include_reviewed: bool = False, list_only: bool = False, everywhere: bool = False) -> int:
    if st.is_worker():
        print("[tidy] 구조 정리는 작업자 세션에서 실행하지 않습니다", file=sys.stderr)
        return 2
    mem = td.load_mem()
    import structure  # tools/memory, on the path once mem is loaded
    if not mem.DB.exists():
        print("[tidy] 기억 저장소가 없습니다", file=sys.stderr)
        return 1
    cwd = str(Path(cwd).resolve())
    if list_only:
        return list_batches(mem, structure, cwd, everywhere)
    size = _clamp(batch_size, 1, MAX_BATCH, MAX_BATCH)
    count = _clamp(batches, 1, MAX_BATCHES, 1)
    if dry_run:  # reads one snapshot and writes nothing, so it needs no turn of its own
        doc = build_input(mem, structure, cwd, _batch_id(), size=size, include_reviewed=include_reviewed,
                          everywhere=everywhere)
        if doc is None:
            print(_nothing_left(mem, structure, cwd, everywhere))
            return 0
        raw = len(json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        what = {"titles": "짧은 제목만 · ", "parts": "부분만 · "}.get(
            doc.get("fill"), "주제와 부분 · " if "project_parts" in doc else "")
        print(f"[tidy] dry-run: 대상 {len(doc['records'])}건 · 카드 {len(doc['records'])} · {what}"
              f"묶음 {raw} bytes — 기억은 바뀌지 않았습니다")
        return 0
    code = 0
    offered: set = set()
    for number in range(count):
        if number:
            time.sleep(BETWEEN_BATCHES)
        fd = _take_lock()
        if fd is None:
            print("[tidy] 다른 정리가 아직 실행 중입니다. 잠시 뒤 같은 명령을 다시 실행하면 이어집니다", file=sys.stderr)
            return 1
        try:
            batch = _batch_id()
            doc = build_input(mem, structure, cwd, batch, size=size, include_reviewed=include_reviewed,
                              exclude=offered if include_reviewed else (), everywhere=everywhere)
            if doc is None:
                print(_nothing_left(mem, structure, cwd, everywhere))
                break
            offered.update(card["id"] for card in doc["records"])
            code, line = run_batch(mem, structure, cwd, harness, doc)
            print(line, flush=True)
            if code:
                break
        finally:
            os.close(fd)
    print(report_line(mem, structure, cwd, everywhere))
    return code


def _titles_part(counts: dict) -> str:
    rest = counts["withoutShortTitle"]
    return (f"짧은 제목 {counts['withShortTitle']} (남음 {rest.get('toOffer', 0)} · 못 붙임 {rest.get('unclassified', 0)} · "
            f"건너뜀 {rest.get('skipped', 0)} · 실패 {rest.get('failed', 0)})")


def _parts_part(counts: dict) -> str:
    """``structure.part_counts``, or the report's own; "" without a list."""
    rest = counts["withoutPart"]
    return (f" · 부분 {counts['withPart']} (남음 {rest.get('toOffer', 0)} · 맞는 부분 없음 {rest.get('unclassified', 0)} · "
            f"건너뜀 {rest.get('skipped', 0)} · 실패 {rest.get('failed', 0)} · 가장 큰 부분 {counts['largestPart']})"
            if counts["parts"] else "")


def report_line(mem, structure, cwd: str, everywhere: bool = False) -> str:
    if everywhere:
        titles, parts = mem._one_committed_state(lambda con: tuple(
            count(mem, con, structure.EVERY_PROJECT) for count in (structure.title_counts, structure.part_counts)))
        return f"[structure] 모든 프로젝트의 기억 {titles['count']}{_parts_part(parts)} · {_titles_part(titles)}"
    project = td.project_origin(mem, cwd)
    doc = mem._one_committed_state(lambda con: structure.report(mem, con, project))
    c = doc["structure"]["projectActive"]
    left = c["unclassifiedUnreviewed"]
    s = doc["structure"]
    parts = _parts_part({**s, "withPart": c["withPart"]})
    titles = " · " + _titles_part({**c, "withoutShortTitle": s["withoutShortTitle"]})
    return (f"[structure] 활성 {c['count']} · 주제 {c['withSubjectTopic']} (추론만 {c['withInferredTopicOnly']}) · "
            f"미분류 남음 {left} · 검토 {c['unclassifiedReviewed']} · 건너뜀 {c['unclassifiedSkipped']} · "
            f"실패 {c['unclassifiedFailed']} · 묶음 {s['inferredBatches']}{parts}{titles}")


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="session_tidy structure", description=__doc__.splitlines()[0])
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--harness", choices=("claude", "codex", "opencode"))
    parser.add_argument("--batch-size", type=int, default=MAX_BATCH)
    parser.add_argument("--batches", type=int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--include-reviewed", action="store_true")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--global", dest="everywhere", action="store_true",
                        help="parts (once listed) and short titles for the records of every project, no topics")
    args = parser.parse_args(argv)
    harness = args.harness or st.session_from_env(None)[0] or "claude"
    return run(args.cwd, harness, batch_size=args.batch_size, batches=args.batches, dry_run=args.dry_run,
               include_reviewed=args.include_reviewed, list_only=args.list, everywhere=args.everywhere)


if __name__ == "__main__":
    sys.exit(main())
