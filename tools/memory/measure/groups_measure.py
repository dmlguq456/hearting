#!/usr/bin/env python3
"""How much of the store carries a topic or a project part? (read-only measurement)

  count   per project: records with a topic, one-record topics, records with a part, the largest part
  sample  draw records that have a part (seed 1223) into a private file to be judged
  score   the share whose part is wrong, from a judged file

Stdout carries counts only. The sample file holds record text.
"""
import argparse
import collections
import random
import sys

import measure_common as common

SAMPLE_SIZE = 100
VERDICTS = ("ok", "wrong", "unknown")


def project_shape(mem, structure, con, scope, project):
    if scope == "project":
        visible = structure.fence_ids(mem, con, project)
    else:
        visible = {r[0] for r in con.execute(
            "SELECT id FROM records WHERE status='active' AND scope='global' AND cwd_origin IS ?",
            (project,))}
    inferred, authored = collections.defaultdict(set), collections.defaultdict(set)
    for topic, ids in structure.inferred_members(mem, con, project, visible=visible).items():
        inferred[structure.topic_key(topic)].update(ids)
    active = 0
    for rid, topics in con.execute("SELECT id,topics FROM records WHERE status='active' "
                                   "AND scope=? AND cwd_origin IS ?", (scope, project)):
        active += 1
        if rid in visible:
            for topic in structure.subject_topics(topics):
                authored[structure.topic_key(topic)].add(rid)
    keys = set(inferred) | set(authored)
    sizes = [len(inferred.get(k, set()) | authored.get(k, set())) for k in keys]
    written = set().union(*authored.values()) if authored else set()
    guessed = set().union(*inferred.values()) if inferred else set()
    parts = structure.part_members(mem, con, project if scope == "project" else structure.EVERY_PROJECT, visible=visible)
    with_part = set().union(*parts.values())
    return {"records": active, "written_topic": len(written), "inferred_topic": len(guessed),
            "with_topic": len(written | guessed), "with_part": len(with_part),
            "with_topic_or_part": len(written | guessed | with_part),
            "topics": len(keys), "one_record_topics": sum(s == 1 for s in sizes),
            "largest_topic": max(sizes, default=0), "listed_parts": len(parts),
            "largest_part": max(map(len, parts.values()), default=0)}


LARGEST = ("largest_topic", "listed_parts", "largest_part")


def command_count(args):
    con = common.open_readonly(args.db)
    mem, structure = common.load_mem()
    groups = con.execute("SELECT scope,cwd_origin,COUNT(*) FROM records WHERE status='active' "
                         "GROUP BY 1,2 ORDER BY 3 DESC,2").fetchall()
    rows = [(scope, project, project_shape(mem, structure, con, scope, project))
            for scope, project, _count in groups]
    total = collections.Counter()
    for _scope, _project, shape in rows:
        total.update({k: v for k, v in shape.items() if k not in LARGEST})
    largest = collections.OrderedDict()
    common_rows = collections.Counter()
    for scope, project, shape in rows:
        if scope == "global":
            common_rows.update({k: v for k, v in shape.items() if k not in LARGEST})
        elif len(largest) < args.top:
            label = common.project_label(project, scope)
            largest[label if label not in largest else f"{label}#{len(largest) + 1}"] = dict(
                shape,
                with_topic_percent=common.share(shape["with_topic"], shape["records"])[2],
                with_part_percent=common.share(shape["with_part"], shape["records"])[2],
                largest_part_percent=common.share(shape["largest_part"], shape["with_part"])[2])
    shared = structure.part_counts(mem, con, structure.EVERY_PROJECT)
    common.emit({
        "all": dict(total),
        "with_topic": common.share(total["with_topic"], total["records"]),
        "with_topic_or_part": common.share(total["with_topic_or_part"], total["records"]),
        "with_part": common.share(total["with_part"], total["records"]),
        "one_record_topics": common.share(total["one_record_topics"], total["topics"]),
        "project_names": len(rows), "largest_projects": largest,
        "common": dict(common_rows, listed_parts=shared["parts"], largest_part=shared["largestPart"]),
    })
    return 0


def draw_sample(mem, structure, con, size=SAMPLE_SIZE, everywhere=False):
    """Records with a part, each project by its share of them; one record of a project at least.  ``everywhere``:
    the records of every project alone."""
    held, lists = {}, {}
    for (project,) in [(structure.EVERY_PROJECT,)] if everywhere else con.execute(
            "SELECT DISTINCT cwd_origin FROM records WHERE scope='project' AND cwd_origin IS NOT ? ORDER BY 1",
            (structure.EVERY_PROJECT,)).fetchall():
        by_record = collections.defaultdict(list)
        for part, ids in structure.part_members(mem, con, project).items():
            for rid in ids:
                by_record[rid].append(part)
        if by_record:
            held[project] = by_record
            lists[project] = structure.offered_parts(structure.part_list(mem, con, project))
    whole = sum(map(len, held.values()))
    rng, sample = random.Random(common.SEED), []
    for project, by_record in held.items():
        take = min(len(by_record), max(1, round(size * len(by_record) / whole)))
        for rid in rng.sample(sorted(by_record), take):
            rtype, headline, body = con.execute("SELECT type,headline,body FROM records WHERE id=?", (rid,)).fetchone()
            sample.append({"id": rid, "project": project, "type": rtype, "headline": headline, "body": body,
                           "parts": by_record[rid], "verdict": ""})
    return whole, lists, sample


def command_sample(args):
    con = common.open_readonly(args.db)
    mem, structure = common.load_mem()
    whole, lists, sample = draw_sample(mem, structure, con, args.size, args.everywhere)
    common.write_private(args.out, {"meta": {"seed": common.SEED, "with_part": whole},
                                    "rubric": common.rubric("groups"), "lists": lists, "groups": sample})
    common.emit({"with_part": whole, "projects": len(lists), "sample": len(sample)})
    return 0


def score(data):
    def block(rows):
        wrong = sum(r["verdict"] == "wrong" for r in rows)
        return {"sample": len(rows), "wrong": common.share(wrong, len(rows)), "wrong_ci95": common.wilson(wrong, len(rows)),
                "unknown": sum(r["verdict"] == "unknown" for r in rows)}

    judged = [r for r in data["groups"] if r.get("verdict") in VERDICTS]
    projects = sorted({r["project"] for r in judged})
    return {"unjudged": len(data["groups"]) - len(judged), **block(judged),
            "by_project": {common.project_label(p, "project"): block([r for r in judged if r["project"] == p])
                           for p in projects}}


def command_score(args):
    common.emit(score(common.read_json(args.file)))
    return 0


def parser():
    top = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], allow_abbrev=False)
    sub = top.add_subparsers(dest="command", required=True)
    for name, handler in (("count", command_count), ("sample", command_sample), ("score", command_score)):
        one = sub.add_parser(name, allow_abbrev=False)
        one.set_defaults(handler=handler)
        if name == "score":
            one.add_argument("file", help="judged sample file")
            continue
        one.add_argument("--db", default=common.default_db())
        if name == "count":
            one.add_argument("--top", type=int, default=4, help="projects shown on their own (default 4)")
        else:
            one.add_argument("--size", type=int, default=SAMPLE_SIZE, help=f"records drawn (default {SAMPLE_SIZE})")
            one.add_argument("--out", required=True, help="new private file, outside the repository")
            one.add_argument("--global", dest="everywhere", action="store_true",
                             help="draw from the records of every project alone (default: from those of a project)")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
