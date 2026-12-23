#!/usr/bin/env python3
"""``hearting run session_tidy structure``: classify older unclassified memory records (memory-system D-91).

An explicit foreground command.  Each batch selects this project's oldest unclassified records (the
current-read fence, preferences and profiles excluded, records already reviewed left out), gives their
cards to the same memory worker the conversation tidy uses, and applies its answer with
``mem tidy-apply``: classification only, kept in the local ``structure_inferred`` table, reversible
with ``mem tidy-undo <batch>``.  Records, sync and delivery do not change.  A worker session is
refused.  A failed batch marks its records ``failed`` so the next run moves on to later records.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Optional

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import session_tidy as st  # noqa: E402
import session_tidy_runner as runner  # noqa: E402
import tidy_decisions as td  # noqa: E402

MAX_BATCH = 40
MAX_BATCHES = 50
LOCK_WAIT = 60.0


def _batch_id() -> str:
    return "s-" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + os.urandom(3).hex()


def _clamp(value, low, high, default) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def build_input(mem, structure, cwd: str, batch: str, *, size: int, include_reviewed: bool) -> Optional[dict]:
    """The structure-mode input document for one batch, read from one snapshot; None when nothing is left."""
    project = td.project_origin(mem, cwd)

    def read(con):
        # One committed state, read only: the serving store is not opened for writing (a dry run
        # leaves the database file byte for byte as it was).
        ids = structure.select_unclassified(mem, con, project, limit=size, order="oldest",
                                            include_reviewed=include_reviewed)
        if not ids:
            return None
        visible = structure.fence_ids(mem, con, project)
        hist_visible = structure.history_visible_ids(mem, con, project)
        cards = [structure.record_card(mem, con, rid, visible=visible, hist_visible=hist_visible) for rid in ids]
        groups = structure.mechanical_groups(mem, con, ids, project, visible=visible)
        linked = structure.linked_context(mem, con, ids, project, visible=visible, hist_visible=hist_visible)
        vocabulary = structure.topic_vocabulary(mem, con, project, visible=visible, ids=ids)
        offered = [*ids, *(rid for g in groups for rid in g["ids"]), *(c["id"] for c in linked)]
        return ids, cards, groups, linked, vocabulary, structure.bases_of(con, offered)

    found = mem._one_committed_state(read)
    if found is None:
        return None
    _ids, cards, groups, linked, vocabulary, bases = found
    return {"schema_version": 1, "mode": "structure", "batch_id": batch, "cwd": cwd, "project_key": project,
            "records": [c for c in cards if c], "topic_vocabulary": vocabulary, "mechanical_groups": groups,
            "linked_context": linked, "bases": bases,
            "limits": {"max_classify": MAX_BATCH, "max_topics": structure.MAX_TOPICS_PER_ACTION,
                       "max_candidates": structure.MAX_CANDIDATES}}


def list_batches(mem, structure, cwd: str) -> int:
    project = td.project_origin(mem, cwd)
    rows = mem._one_committed_state(lambda con: structure.batches(con, project))
    if not rows:
        print("[tidy] 이 프로젝트의 분류 묶음이 없습니다")
        return 0
    for batch, mode, topics, candidates, reviews, first in rows:
        extra = f" · 분류만: mem tidy-undo {batch} --classification-only" if mode == "conversation" else ""
        print(f"[tidy] 묶음 {batch} [{mode}] 주제 {topics} · 후보 {candidates} · 검토 {reviews} · {first}"
              f" — 되돌리기: mem tidy-undo {batch}{extra}")
    return 0


def _mark_failed(mem, structure, doc: dict) -> None:
    rows = [(card["id"], doc["batch_id"], doc["project_key"], "structure", doc["bases"].get(card["id"]), "failed")
            for card in doc["records"] if doc["bases"].get(card["id"])]
    mem.structure_review_write(rows)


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
    bundle.mode = "structure"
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
        return 1, f"[tidy] 묶음 {batch}: 구조 정리 실패 — {str(exc)[:160]} (이 묶음의 기록은 다음 실행에서 건너뜀)"
    finally:
        runner.end_batch_files(item, run_dir, clean)


def run(cwd: str, harness: str, *, batch_size: int = MAX_BATCH, batches: int = 1, dry_run: bool = False,
        include_reviewed: bool = False, list_only: bool = False) -> int:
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
        return list_batches(mem, structure, cwd)
    size = _clamp(batch_size, 1, MAX_BATCH, MAX_BATCH)
    count = _clamp(batches, 1, MAX_BATCHES, 1)
    code = 0
    for _number in range(count):
        fd = runner.acquire_runner_lock(LOCK_WAIT)
        if fd is None:
            print("[tidy] 다른 정리가 실행 중입니다. 잠시 뒤 다시 실행하세요", file=sys.stderr)
            return 1
        try:
            batch = _batch_id()
            doc = build_input(mem, structure, cwd, batch, size=size, include_reviewed=include_reviewed)
            if doc is None:
                print("[tidy] 미분류 기록 없음")
                break
            if dry_run:
                raw = len(json.dumps(doc, ensure_ascii=False).encode("utf-8"))
                print(f"[tidy] dry-run: 대상 {len(doc['records'])}건 · 카드 {len(doc['records'])} · "
                      f"묶음 {raw} bytes — 기억은 바뀌지 않았습니다")
                break
            code, line = run_batch(mem, structure, cwd, harness, doc)
            print(line)
            if code:
                break
        finally:
            os.close(fd)
    if not dry_run:
        print(report_line(mem, structure, cwd))
    return code


def report_line(mem, structure, cwd: str) -> str:
    project = td.project_origin(mem, cwd)
    doc = mem._one_committed_state(lambda con: structure.report(mem, con, project))
    c = doc["structure"]["projectActive"]
    left = c["unclassifiedUnreviewed"]
    return (f"[structure] 활성 {c['count']} · 주제 {c['withSubjectTopic']} (추론만 {c['withInferredTopicOnly']}) · "
            f"미분류 남음 {left} · 검토 {c['unclassifiedReviewed']} · 건너뜀 {c['unclassifiedSkipped']} · "
            f"실패 {c['unclassifiedFailed']} · 묶음 {doc['structure']['inferredBatches']}")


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
    args = parser.parse_args(argv)
    harness = args.harness or st.session_from_env(None)[0] or "claude"
    return run(args.cwd, harness, batch_size=args.batch_size, batches=args.batches, dry_run=args.dry_run,
               include_reviewed=args.include_reviewed, list_only=args.list)


if __name__ == "__main__":
    sys.exit(main())
