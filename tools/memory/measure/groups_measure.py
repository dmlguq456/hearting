#!/usr/bin/env python3
"""How much of the store carries a topic or a project part? (read-only measurement)

  count   per project: records with a topic, one-record topics, records with a part

Stdout carries counts only.
"""
import argparse
import collections
import sys

import measure_common as common

PART_TABLE = "structure_part"


def part_ids(con):
    """Records with a project part; empty until the part table exists."""
    columns = [r[1] for r in con.execute(f"PRAGMA table_info({PART_TABLE})")]
    if not columns:
        return set()
    if "record_id" not in columns:
        raise SystemExit("groups: the part table has no record_id column; update this measure")
    return {r[0] for r in con.execute(f"SELECT DISTINCT record_id FROM {PART_TABLE}")}


def project_shape(mem, structure, con, scope, project, parts):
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
    with_part = visible & parts
    return {"records": active, "written_topic": len(written), "inferred_topic": len(guessed),
            "with_topic": len(written | guessed), "with_part": len(with_part),
            "with_topic_or_part": len(written | guessed | with_part),
            "topics": len(keys), "one_record_topics": sum(s == 1 for s in sizes),
            "largest_topic": max(sizes, default=0)}


def command_count(args):
    con = common.open_readonly(args.db)
    mem, structure = common.load_mem()
    parts = part_ids(con)
    groups = con.execute("SELECT scope,cwd_origin,COUNT(*) FROM records WHERE status='active' "
                         "GROUP BY 1,2 ORDER BY 3 DESC,2").fetchall()
    rows = [(scope, project, project_shape(mem, structure, con, scope, project, parts))
            for scope, project, _count in groups]
    total = collections.Counter()
    for _scope, _project, shape in rows:
        total.update({k: v for k, v in shape.items() if k != "largest_topic"})
    largest = collections.OrderedDict()
    common_rows = collections.Counter()
    for scope, project, shape in rows:
        if scope == "global":
            common_rows.update({k: v for k, v in shape.items() if k != "largest_topic"})
        elif len(largest) < args.top:
            label = common.project_label(project, scope)
            largest[label if label not in largest else f"{label}#{len(largest) + 1}"] = dict(
                shape,
                with_topic_percent=common.share(shape["with_topic"], shape["records"])[2],
                with_part_percent=common.share(shape["with_part"], shape["records"])[2])
    common.emit({
        "all": dict(total),
        "with_topic": common.share(total["with_topic"], total["records"]),
        "with_topic_or_part": common.share(total["with_topic_or_part"], total["records"]),
        "with_part": common.share(total["with_part"], total["records"]),
        "one_record_topics": common.share(total["one_record_topics"], total["topics"]),
        "project_names": len(rows), "largest_projects": largest, "common": dict(common_rows),
    })
    return 0


def parser():
    top = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], allow_abbrev=False)
    sub = top.add_subparsers(dest="command", required=True)
    one = sub.add_parser("count", allow_abbrev=False)
    one.set_defaults(handler=command_count)
    one.add_argument("--db", default=common.default_db())
    one.add_argument("--top", type=int, default=4, help="projects shown on their own (default 4)")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
