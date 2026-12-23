#!/usr/bin/env python3
"""How much of the store is out of date? (read-only measurement)

  count   replacement chains that lead nowhere, and working records about to expire
  sample  draw the fact-record sample (seed 1223) into a private file to be judged
  score   the out-of-date share from a judged file

Stdout carries counts only. The sample file holds record text.
"""
import argparse
import collections
import datetime
import random
import sys

import measure_common as common

FACT_TYPES = ("fact", "project", "reference", "artifact-pointer", "convention")
SAMPLE_SIZE = 150
NAMED_PROJECTS = 6
COLUMNS = ("id", "type", "scope", "cwd_origin", "tier", "created", "updated", "body")


def chain_end(record, records, today):
    """Where a superseded record's replacement chain ends."""
    seen, current = set(), record
    while True:
        if current["id"] in seen:
            return "cycle"
        seen.add(current["id"])
        if current["status"] == "active":
            if current["tier"] == "working" and current["expires"] and current["expires"] < today \
                    and current["delivery_state"] != "pending":
                return "ends_expired"
            return "ends_in_an_undo" if current["type"] == "tidy-undo" else "reaches_a_live_record"
        following = current["superseded_by"]
        if not following:
            return "no_pointer"
        if following == current["id"]:
            return "points_to_itself"
        if following not in records:
            return "next_record_missing" if current is record else "later_record_missing"
        current = records[following]


def command_count(args):
    con = common.open_readonly(args.db)
    today = args.today or datetime.date.today().isoformat()
    week = (datetime.date.fromisoformat(today) + datetime.timedelta(days=7)).isoformat()
    fields = ("id", "status", "tier", "type", "expires", "delivery_state", "superseded_by", "updated")
    records = {r[0]: dict(zip(fields, r))
               for r in con.execute(f"SELECT {','.join(fields)} FROM records")}
    ends, recent = collections.Counter(), 0
    for record in records.values():
        if record["status"] != "superseded":
            continue
        end = chain_end(record, records, today)
        ends[end] += 1
        if args.since and end.endswith("record_missing") and (record["updated"] or "") >= args.since:
            recent += 1
    working = [r for r in records.values() if r["tier"] == "working" and r["status"] == "active"]
    report = {
        "superseded": sum(ends.values()), "chain_ends": dict(ends),
        "broken_chains": ends["next_record_missing"] + ends["later_record_missing"],
        "live_working": len(working),
        "live_working_expiring_within_7_days": sum(
            bool(r["expires"]) and today <= r["expires"] <= week for r in working),
    }
    if args.since:
        report["broken_chains_updated_since"] = recent
    common.emit(report)
    return 0


def draw_sample(con, today, size=SAMPLE_SIZE):
    """Proportional by project name and type; names beyond the six largest share one group."""
    rows = [dict(zip(COLUMNS + ("expires",), r)) for r in con.execute(
        f"SELECT {','.join(COLUMNS)},expires FROM records WHERE status='active' "
        "AND coalesce(injection_flag,0)=0 ORDER BY id")]
    rows = [r for r in rows
            if not (r["tier"] == "working" and r["expires"] and r["expires"] < today)]
    counts = collections.Counter(r["cwd_origin"] for r in rows if r["scope"] != "global")
    named = {common.project_label(k, "project") for k, _ in counts.most_common(NAMED_PROJECTS)}

    def group(row):
        if row["scope"] == "global":
            return "common"
        label = common.project_label(row["cwd_origin"], row["scope"])
        return label if label in named else "other"

    population = [r for r in rows if r["type"] in FACT_TYPES]
    strata = collections.defaultdict(list)
    for row in population:
        row.pop("expires", None)
        strata[(group(row), row["type"])].append(row)
    size = min(size, len(population))
    quota = {k: len(v) * size / len(population) for k, v in strata.items()} if population else {}
    take = {k: int(q) for k, q in quota.items()}
    for key in sorted(quota, key=lambda k: (-(quota[k] - take[k]), k))[:size - sum(take.values())]:
        take[key] += 1
    rng = random.Random(common.SEED)
    sample = []
    for key in sorted(strata):
        sample += [dict(r, project=key[0], verdict="") for r in rng.sample(strata[key], take[key])]
    summary = {"N": len(population),
               "by_project": dict(collections.Counter(group(r) for r in population)),
               "by_type": dict(collections.Counter(r["type"] for r in population))}
    return summary, sample


def command_sample(args):
    today = args.today or datetime.date.today().isoformat()
    population, sample = draw_sample(common.open_readonly(args.db), today)
    common.write_private(args.out, {
        "meta": {"seed": common.SEED, "date": today}, "rubric": common.rubric("stale"),
        "stale_pop": population, "stale": sample})
    common.emit({"population": population["N"], "sample": len(sample)})
    return 0


def score(data):
    def block(rows):
        verdicts = collections.Counter(r["verdict"] for r in rows)
        checked = verdicts["ok"] + verdicts["stale"]
        return {"sample": len(rows), "ok": verdicts["ok"], "stale": verdicts["stale"],
                "unknown": verdicts["unknown"],
                "stale_share": common.share(verdicts["stale"], len(rows)),
                "stale_ci95": common.wilson(verdicts["stale"], len(rows)),
                "stale_among_checked": common.share(verdicts["stale"], checked)}

    judged = [r for r in data["stale"] if r.get("verdict") in ("ok", "stale", "unknown")]
    population = data["stale_pop"]["N"]
    report = {"unjudged": len(data["stale"]) - len(judged), "population": population, **block(judged)}
    if judged:
        report["stale_records_estimate"] = round(population * report["stale"] / len(judged))
    for field in ("type", "project"):
        report[f"by_{field}"] = {
            value: block([r for r in judged if r.get(field) == value])
            for value in sorted({r.get(field) for r in judged if r.get(field)})}
    return report


def still_shown(data, con):
    """The same judged records as the store holds them now. One that was replaced, deleted or tagged as
    found by search only no longer misleads by itself: it leaves the out-of-date count, and the whole
    judged sample stays the denominator, so the share compares with the first one."""
    live = {row[0] for row in con.execute("SELECT id FROM records WHERE status='active' "
                                          "AND instr(COALESCE(tags,''),'\"reach:search-only:')=0")}
    judged = [r for r in data["stale"] if r.get("verdict") in ("ok", "stale", "unknown")]
    aside = collections.Counter(r["verdict"] for r in judged if r["id"] not in live)
    stale = sum(r["verdict"] == "stale" for r in judged) - aside["stale"]
    return {"replaced_or_put_aside": dict(aside), "stale_still_shown": common.share(stale, len(judged)),
            "stale_still_shown_ci95": common.wilson(stale, len(judged))}


def command_score(args):
    data = common.read_json(args.file)
    report = score(data)
    if args.db:
        report["now"] = still_shown(data, common.open_readonly(args.db))
    common.emit(report)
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
            one.add_argument("--db", help="also count what this store still shows of the judged records")
            continue
        one.add_argument("--db", default=common.default_db())
        one.add_argument("--today", help="date the expiry rules are read at (default today)")
        if name == "sample":
            one.add_argument("--out", required=True, help="new private file, outside the repository")
        else:
            one.add_argument("--since", help="also count broken chains updated on or after this date")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
