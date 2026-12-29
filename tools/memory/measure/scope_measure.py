#!/usr/bin/env python3
"""Are project and common records in the right place? (read-only measurement)

  count   store counts: the three rule-like types, labels, tidy writes, invisible records
  sample  draw the scope sample (seed 1223) into a private file to be judged
  score   estimates from a judged file

Stdout carries counts only. The sample file holds record text.
"""
import argparse
import collections
import concurrent.futures
import math
import os
import random
import sys
from pathlib import Path

import measure_common as common

TYPES = (("user-correction", 80), ("feedback", 40), ("lesson", 30))
GLOBAL_SAMPLE = 80
COLUMNS = ("id", "type", "tier", "cwd_origin", "created", "updated", "source", "tags", "topics",
           "headline", "body", "strength", "last_accessed", "injection_flag", "delivery_state")
INSTALL_MARKS = ("hearting-releases", "harness-bundles")


def _look(folder, is_root=False):
    """``(has a label, sub-folders)``; nothing below a repository found under a root is read."""
    try:
        with os.scandir(folder) as found:
            entries = list(found)
    except OSError:
        return False, []
    names = {entry.name for entry in entries}
    below = []
    if is_root or ".git" not in names:
        for entry in entries:
            if not entry.name.startswith(".") and entry.name != "node_modules":
                try:
                    if entry.is_dir(follow_symlinks=False):
                        below.append(Path(entry.path))
                except OSError:
                    continue
    return ".claude-project-id" in names, below


def labelled_folders(roots, depth):
    """Folders at most ``depth`` below a root that carry a folder label."""
    found, level = [], [Path(r).expanduser() for r in roots]
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:  # network folders are slow
        for step in range(depth + 1):
            results = list(pool.map(_look, level, [step == 0] * len(level)))
            found += [folder for folder, (labelled, _) in zip(level, results) if labelled]
            level = [child for _, below in results for child in below] if step < depth else []
    return found


def invisible_records(con, mem, roots, depth):
    """Project records no folder on this device resolves to any more."""
    folders = labelled_folders(roots, depth)
    labels = collections.defaultdict(set)
    for folder in folders:
        key = mem.project_key(folder, seed=False)
        labels[mem._folder_label(folder)].update(mem.project_names(key))    # every name read there
    records, names = collections.Counter(), collections.Counter()
    for key, count in con.execute("SELECT cwd_origin,COUNT(*) FROM records "
                                  "WHERE status='active' AND scope='project' GROUP BY 1"):
        key = key or ""
        if key.startswith("git:"):
            kind = "visible"
        elif key.startswith("id:"):
            resolved = labels.get(key[3:])
            if resolved is None:
                kind = "label_folder_not_found" if roots else "label_not_checked"
            else:
                kind = "visible" if key in resolved else "renamed_label"
        else:
            path = key.removeprefix("root:")
            folder = (mem._decode_enc_cwd(path) if path.startswith("-")
                      else Path(path) if path.startswith("/") and Path(path).is_dir() else None)
            if any(mark in key for mark in INSTALL_MARKS):
                kind = "visible" if folder and mem.project_key(folder, seed=False) == key \
                    else "old_install_folder"
            elif folder is None:
                kind = "folder_gone"
            else:
                kind = "visible" if mem.project_key(folder, seed=False) == key else "renamed_path"
        records[kind] += count
        names[kind] += 1
    hidden = ("renamed_label", "renamed_path", "old_install_folder", "folder_gone")
    return {"records": dict(records), "names": dict(names),
            "invisible_records": sum(records[k] for k in hidden),
            "invisible_after_a_rename": records["renamed_label"] + records["renamed_path"]}


def command_count(args):
    con = common.open_readonly(args.db)
    types = tuple(t for t, _ in TYPES)
    marks = ",".join("?" * len(types))
    by_type = {t: {"project": 0, "global": 0} for t in types}
    tidy = collections.Counter()
    labelled = collections.Counter()
    for scope, rtype, source, topics in con.execute(
            f"SELECT scope,type,source,topics FROM records WHERE status='active' AND type IN ({marks})",
            types):
        by_type[rtype][scope] += 1
        if (source or "").startswith("tidy-"):
            tidy[scope] += 1
        if scope == "project" and rtype == "user-correction":
            labelled["corrections"] += 1
            labelled["with_delivery_label"] += any(
                f'"{p}:' in (topics or "") for p in ("unit", "field", "repo"))
    report = {
        "by_type": by_type,
        "project_rule_like_records": sum(v["project"] for v in by_type.values()),
        "global_records": con.execute(
            "SELECT COUNT(*) FROM records WHERE status='active' AND scope='global'").fetchone()[0],
        "project_corrections_with_delivery_label": common.share(
            labelled["with_delivery_label"], labelled["corrections"]),
        "tidy_written_rule_like": {"project": tidy["project"], "global": tidy["global"]},
    }
    if not args.no_folders:
        mem, _structure = common.load_mem()
        report["visibility"] = invisible_records(con, mem, args.label_root or [], args.label_depth)
    common.emit(report)
    return 0


def systematic_sample(rows, size, rng):
    """Every k-th row after grouping by project, so project shares carry into the sample."""
    groups = collections.defaultdict(list)
    for row in rows:
        groups[row["cwd_origin"]].append(row)
    ordered = []
    for key in sorted(groups, key=lambda k: (-len(groups[k]), k or "")):
        group = sorted(groups[key], key=lambda r: r["id"])
        rng.shuffle(group)
        ordered += group
    if len(ordered) <= size:
        return ordered
    step = len(ordered) / size
    start = rng.random() * step
    return [ordered[int(start + i * step)] for i in range(size)]


def draw_sample(con):
    rng = random.Random(common.SEED)
    columns = ",".join(COLUMNS)

    def rows(where, args=()):
        return [dict(zip(COLUMNS, r)) for r in con.execute(
            f"SELECT {columns} FROM records WHERE status='active' AND {where} ORDER BY id", args)]

    population, project = {}, []
    for rtype, size in TYPES:
        found = rows("scope='project' AND type=?", (rtype,))
        population[rtype] = len(found)
        project += systematic_sample(found, size, rng)
    everything = rows("scope='global'")
    population["global"] = len(everything)
    shuffled = list(everything)
    rng.shuffle(shuffled)
    chosen = [dict(r) for r in shuffled[:GLOBAL_SAMPLE]]
    for prefix, group in (("P", project), ("G", chosen)):
        for number, row in enumerate(group, 1):
            row.update(n=f"{prefix}{number}", **{"class": ""})
            if prefix == "P":
                row["global"] = None
    return population, {"P": project, "G": chosen}, everything


def command_sample(args):
    population, sample, everything = draw_sample(common.open_readonly(args.db))
    common.write_private(args.out, {
        "seed": common.SEED, "rubric": common.rubric("scope"), "pop": population,
        "sample": sample, "global_all": everything})
    common.emit({"population": population, "project_sample": len(sample["P"]),
                 "global_sample": len(sample["G"])})
    return 0


def stratified(rows, population, pick):
    """Population count and 95% half-width from a sample stratified by type."""
    estimate = variance = 0.0
    total = 0
    for rtype, _ in TYPES:
        found = [pick(r) for r in rows if r["type"] == rtype]
        size, whole = len(found), population[rtype]
        total += whole
        if not size:
            continue
        p = sum(found) / size
        estimate += whole * p
        if size > 1:
            variance += whole ** 2 * p * (1 - p) / (size - 1) * max(0.0, 1 - size / whole)
    half = 1.96 * math.sqrt(variance)
    return {"sampled": sum(bool(pick(r)) for r in rows), "records": round(estimate),
            "plus_minus": round(half),
            "percent": round(100 * estimate / total, 1) if total else None,
            "percent_plus_minus": round(100 * half / total, 1) if total else None}


def score(data):
    population = data["pop"]
    project = [r for r in data["sample"]["P"] if r.get("class")]
    common_rows = [r for r in data["sample"]["G"] if r.get("class")]
    anywhere = lambda r: r["class"] == "나"
    report = {
        "unjudged": len(data["sample"]["P"]) + len(data["sample"]["G"])
        - len(project) - len(common_rows),
        "project_population": sum(population[t] for t, _ in TYPES),
        "project_sample": {t: dict(collections.Counter(
            r["class"] for r in project if r["type"] == t)) for t, _ in TYPES},
        "true_in_any_project": stratified(project, population, anywhere),
        "of_those_already_common": stratified(
            project, population, lambda r: anywhere(r) and r.get("global") == "있음"),
        "of_those_only_similar_common": stratified(
            project, population, lambda r: anywhere(r) and r.get("global") == "비슷"),
        "of_those_missing_from_common": stratified(
            project, population, lambda r: anywhere(r) and r.get("global") == "없음"),
        "common_sample_about_one_project": common.share(
            sum(r["class"] == "한 프로젝트" for r in common_rows), len(common_rows)),
    }
    return report


def command_score(args):
    common.emit(score(common.read_json(args.file)))
    return 0


def parser():
    top = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], allow_abbrev=False)
    sub = top.add_subparsers(dest="command", required=True)
    for name, handler in (("count", command_count), ("sample", command_sample),
                          ("score", command_score)):
        one = sub.add_parser(name, allow_abbrev=False)
        one.set_defaults(handler=handler)
        if name == "score":
            one.add_argument("file", help="judged sample file")
            continue
        one.add_argument("--db", default=common.default_db())
        if name == "sample":
            one.add_argument("--out", required=True, help="new private file, outside the repository")
        else:
            one.add_argument("--label-root", action="append",
                             help="folder to search for labelled project folders; repeatable")
            one.add_argument("--label-depth", type=int, default=3)
            one.add_argument("--no-folders", action="store_true",
                             help="skip the visibility count (it looks at folders on this device)")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
