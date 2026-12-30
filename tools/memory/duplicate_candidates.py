"""Read-only duplicate candidates and related records of the current project (`mem duplicates`).

Only two records whose bodies really overlap are a **duplicate candidate** (``overlaps``). A shared
opening, headline, topic with entity, source or artifact makes them **related records**: in the
2026-12-23 sample none of twenty such pairs said the same thing.

The command lists evidence, never a verdict: it merges, supersedes and deletes
nothing. A person reads both records and decides, then uses the guarded
commands. Two records whose bodies overlap can still give opposite instructions,
so the report always says whether the bodies differ.

Population: active working and durable records of the current project that a
current read may serve (not superseded, pending, flagged, expired, disputed or
in an unresolved sync conflict). Global and other-project records are not read.
Pairs stay inside one tier.

Stdout carries counts only. Record IDs and headlines go to a private review
file (0600) outside the repository. The body field is never printed, but a
headline nobody wrote is the body's first line, so the page marks those.
"""
from collections import Counter, defaultdict
from contextlib import closing
import datetime
import hashlib
import itertools
import os
from pathlib import Path
import shlex
import sqlite3
import sys

# A shared key held by more records than this is listed as one group instead of
# every combination.
MAX_BUCKET = 12
REVIEW_PAIRS = 20
# Strongest evidence first. It names the stratum a pair is sampled from.
EVIDENCE_ORDER = ("same-body", "body-overlap", "prefix80", "headline", "topic+entity",
                  "source", "artifact", "headline-words")
# Bodies overlap when their 5-character pieces are half the same (Jaccard), or when most of the
# shorter body stands in the longer one.
PIECE = 5
OVERLAP_JACCARD = 0.5
OVERLAP_CONTAINED = 0.7
# Topics that restrict who a rule reaches; two records that differ here are
# not interchangeable even when their words are close.
AUDIENCE_PREFIXES = ("unit:", "field:", "repo:")


def exclusion_case(mem, con, alias="r", *, allow_superseded=False):
    """SQL ``CASE`` naming why a row is outside the current-read fence, ``''`` when inside.

    One ``?`` placeholder: ``mem.today()``. The memory-structure reads (memory-system D-89)
    share this fence; ``allow_superseded`` admits a superseded row for history lines only.
    """
    conflict = ""
    if mem.has_sync_conflicts(con):
        conflict = f"""WHEN EXISTS (SELECT 1 FROM sync_conflicts c
                      WHERE c.record_id={alias}.id AND c.resolved_by IS NULL) THEN 'sync-conflict'"""
    status = (f"WHEN {alias}.status NOT IN ('active','superseded') THEN 'superseded'" if allow_superseded
              else f"WHEN {alias}.status IS NOT 'active' THEN 'superseded'")
    return f"""CASE
            WHEN {alias}.tier NOT IN ('working','durable') THEN 'other-tier'
            WHEN {mem.problem_sql(alias)} THEN 'fixed-problem'
            WHEN {mem.own_list_sql(alias)} THEN 'project-names'
            {status}
            WHEN {alias}.delivery_state='pending' THEN 'pending'
            WHEN COALESCE({alias}.delivery_state,'ordinary') NOT IN ('ordinary','consumed') THEN 'other-state'
            WHEN COALESCE({alias}.injection_flag,0)!=0 THEN 'flagged'
            WHEN NOT {mem._unexpired_sql(alias)} THEN 'expired'
            WHEN NOT ({mem.settled_preference_sql(con, alias + '.id')}) THEN 'disputed-preference'
            {conflict}
            ELSE '' END"""


def load(mem, db_file, project, *, authorizer=None):
    """Return ``(records, excluded)`` from one read-only snapshot of ``project``, under every name it reads."""
    uri = Path(db_file).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as con:
        con.row_factory = sqlite3.Row
        if authorizer is not None:
            con.set_authorizer(authorizer)
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        reason = exclusion_case(mem, con)
        names = mem._names_json(project, con)
        records, excluded = {}, Counter()
        for row in con.execute(
                f"""SELECT r.id,r.tier,r.type,r.source,r.headline,r.body,r.entities,
                           r.artifact_refs, {reason} AS excluded
                    FROM records r WHERE r.scope='project' AND r.{mem._NAMES_SQL} ORDER BY r.id""",
                (mem.today(), names)):
            if row["excluded"]:
                excluded[row["excluded"]] += 1
                continue
            item = dict(row)
            del item["excluded"]
            item["body"] = item["body"] or ""
            item["entities"] = {e for e in mem._normalize_capsule_list(item["entities"]) if not mem.is_maker_entity(e)}
            item["artifacts"] = set(mem._normalize_capsule_list(item.pop("artifact_refs")))
            item["topics"] = set()
            records[item["id"]] = item
        # The topic index is the current membership; the JSON column can lag it.
        for rid, topic in con.execute(
                f"""SELECT t.record_id,t.topic FROM record_topics t JOIN records r ON r.id=t.record_id
                   WHERE r.scope='project' AND r.{mem._NAMES_SQL}""", (names,)):
            if rid in records:
                records[rid]["topics"].add(topic)
    for item in records.values():
        item["norm"] = mem.norm_body(item["body"])
        item["words"] = tuple(item["body"].split())
        item["norm_headline"] = mem.norm_body(item["headline"] or "")
        item["headline_words"] = frozenset(item["norm_headline"].split())
        item["headline_from_body"] = item["headline"] == mem._default_headline(item["body"])
    return records, excluded


def _shared_keys(record):
    """The index keys under which this record can meet another one."""
    yield "same-body", record["words"]
    yield "prefix80", record["norm"][:80]
    if record["norm_headline"]:
        yield "headline", record["norm_headline"]
    # Topic and entity count only together: either alone is a theme, not a repeat.
    for topic in record["topics"]:
        for entity in record["entities"]:
            yield "topic+entity", (topic, entity)
    if record["source"]:
        yield "source", record["source"]
    for artifact in record["artifacts"]:
        yield "artifact", artifact


def _words_overlap(a, b):
    """``(shared, all)`` headline words when two different headlines share at least half.

    Headlines here run to dozens of words, so one shared word is a theme, not a
    repeat (the same reason topic or entity alone proposes nothing).
    """
    if a["norm_headline"] == b["norm_headline"]:
        return None
    x, y = a["headline_words"], b["headline_words"]
    shared, every = len(x & y), len(x | y)
    return (shared, every) if shared and 2 * shared >= every else None


def overlaps(norms):
    """``{(left, right): (jaccard, contained)}`` of every pair of normalized bodies that overlap."""
    pieces = {rid: frozenset(norm[at:at + PIECE] for at in range(max(1, len(norm) - PIECE + 1)))
              for rid, norm in norms.items() if norm}
    once, shared = set(), set()
    for own in pieces.values():
        shared |= once & own
        once |= own
    holders = defaultdict(list)
    for rid, own in pieces.items():
        for piece in own & shared:
            holders[piece].append(rid)
    found = {}
    for rid, own in pieces.items():
        # Either rule puts at least two thirds of the shorter body's pieces in the longer one, so among
        # any third of them and one more (here the rarest) at least one is there too.
        common = own & shared
        look = len(own) // 3 + 1 - (len(own) - len(common))
        if look <= 0:
            continue
        near = {other for piece in sorted(common, key=lambda piece: (len(holders[piece]), piece))[:look]
                for other in holders[piece]}
        for other in near:
            longer = pieces[other]
            if other == rid or (len(longer), other) < (len(own), rid):
                continue
            both = len(own & longer)
            jaccard, contained = both / (len(own) + len(longer) - both), both / len(own)
            if jaccard >= OVERLAP_JACCARD or contained >= OVERLAP_CONTAINED:
                found[tuple(sorted((rid, other)))] = (jaccard, contained)
    return found


def _headline_links(records):
    """Pairs of one tier that share half of their headline words."""
    return [(left, right) for left, right in itertools.combinations(sorted(records), 2)
            if records[left]["tier"] == records[right]["tier"] and _words_overlap(records[left], records[right])]


def _families(links):
    """``(members, links)`` of the records linked directly or in a chain."""
    root = {rid: rid for link in links for rid in link}

    def find(rid):
        while root[rid] != rid:
            root[rid] = root[root[rid]]
            rid = root[rid]
        return rid

    for left, right in links:
        root[find(left)] = find(right)
    families = defaultdict(lambda: (set(), []))
    for left, right in links:
        members, pairs = families[find(left)]
        members.update((left, right))
        pairs.append((left, right))
    return families.values()


def _first_difference(a, b):
    """Zero-based code point where two strings part, or None when equal."""
    if a == b:
        return None
    return next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))


def _describe(a, b, overlap=None):
    """Factual overlap of two records. No judgement."""
    evidence = []
    if a["words"] == b["words"]:
        evidence.append(("same-body", "body identical" if a["body"] == b["body"]
                         else "body identical except whitespace"))
    if overlap:
        evidence.append(("body-overlap", f"bodies overlap {overlap[0]:.0%},"
                                         f" {overlap[1]:.0%} of the shorter one"))
    if a["norm"][:80] == b["norm"][:80]:
        evidence.append(("prefix80", "same opening 80 characters"))
    if a["norm_headline"] and a["norm_headline"] == b["norm_headline"]:
        evidence.append(("headline", "same headline" if a["headline"] == b["headline"]
                         else "headline equal after normalization"))
    topics, entities = a["topics"] & b["topics"], a["entities"] & b["entities"]
    if topics and entities:
        evidence.append(("topic+entity", f"shared topics {len(topics)}, entities {len(entities)}"))
    if a["source"] and a["source"] == b["source"]:
        evidence.append(("source", "same source"))
    if a["artifacts"] & b["artifacts"]:
        evidence.append(("artifact", f"shared artifacts {len(a['artifacts'] & b['artifacts'])}"))
    words = _words_overlap(a, b)
    if words:
        evidence.append(("headline-words", f"headline words shared {words[0]} of {words[1]} distinct"))
    return evidence


def analyze(records):
    """Return candidate pairs, unexpanded groups and whitespace-identical sets."""
    buckets = defaultdict(set)
    for rid, record in records.items():
        for kind, key in _shared_keys(record):
            buckets[(record["tier"], kind, key)].add(rid)
    hits, groups, exact = set(), defaultdict(set), []
    for (_tier, kind, _key), members in buckets.items():
        if len(members) < 2:
            continue
        ids = tuple(sorted(members))
        if kind == "same-body":
            exact.append(ids)
        if len(ids) > MAX_BUCKET:
            groups[ids].add(kind)
        else:
            hits.update(itertools.combinations(ids, 2))
    overlap = {}
    for tier in {record["tier"] for record in records.values()}:
        overlap.update(overlaps({rid: r["norm"] for rid, r in records.items() if r["tier"] == tier}))
    # A template would otherwise expand into every combination.
    for kind, links in (("body-overlap", list(overlap)), ("headline-words", _headline_links(records))):
        for members, linked in _families(links):
            if len(members) > MAX_BUCKET:
                groups[tuple(sorted(members))].add(kind)
            else:
                hits.update(linked)
    pairs = []
    for left, right in sorted(hits):
        a, b = records[left], records[right]
        evidence = _describe(a, b, overlap.get((left, right)))
        kinds = {kind for kind, _ in evidence}
        audiences = [{t for t in r["topics"] if t.startswith(AUDIENCE_PREFIXES)} for r in (a, b)]
        pairs.append({
            "ids": (left, right),
            "kinds": kinds,
            "strongest": min(kinds, key=EVIDENCE_ORDER.index),
            "duplicate": bool(kinds & {"same-body", "body-overlap"}),
            "evidence": [text for _, text in evidence],
            "raw_difference": _first_difference(a["body"], b["body"]),
            "normalized_difference": _first_difference(a["norm"], b["norm"]),
            "lengths": (len(a["body"]), len(b["body"])),
            "audience_differs": audiences[0] != audiences[1],
        })
    return pairs, sorted((ids, sorted(kinds, key=EVIDENCE_ORDER.index))
                         for ids, kinds in groups.items()), sorted(exact)


def sample(pairs, limit=REVIEW_PAIRS):
    """Duplicate candidates first, then related records; in each, take turns across the
    strata, in a stable hash order inside a stratum.

    A stratum is a pair's strongest evidence. Turns keep a rare stratum from
    being drowned, so a precision figure belongs to a stratum, not to all pairs.
    """
    chosen = []
    for duplicate in (True, False):
        strata = defaultdict(list)
        for pair in pairs:
            if pair["duplicate"] is duplicate:
                strata[pair["strongest"]].append(pair)
        for members in strata.values():
            members.sort(key=lambda p: hashlib.sha256("\0".join(p["ids"]).encode()).hexdigest())
        turns = itertools.zip_longest(*(strata[kind] for kind in EVIDENCE_ORDER if kind in strata))
        chosen += [pair for turn in turns for pair in turn if pair is not None]
    return chosen[:limit]


def _mechanical(records, exact):
    """How many whitespace-identical sets also agree on type and source."""
    strict = Counter()
    for ids in exact:
        same = Counter((records[rid]["type"], records[rid]["source"]) for rid in ids)
        strict.update(count for count in same.values() if count > 1)
    return (len(exact), sum(len(ids) - 1 for ids in exact),
            sum(strict.values()), sum((size - 1) * n for size, n in strict.items()))


def _counts(counter, order):
    """Every name with its count: a zero is a measured result, not an omission."""
    return " ".join(f"{name}={counter[name]}" for name in order) or "none"


def summary(records, excluded, pairs, groups, exact, chosen):
    """Counts only: safe to quote where IDs and headlines are not."""
    tiers = Counter(r["tier"] for r in records.values())
    exact_sets, extra, strict_sets, strict_extra = _mechanical(records, exact)
    by_kind = Counter(kind for pair in pairs for kind in pair["kinds"])
    duplicates = sum(pair["duplicate"] for pair in pairs)
    return [
        "# duplicate candidates and related records (read-only, current project)",
        f"records compared: {len(records)} (working={tiers['working']} durable={tiers['durable']})",
        f"records left out: {_counts(excluded, sorted(excluded))}",
        f"duplicate candidates: {duplicates} pairs (bodies overlap: {OVERLAP_JACCARD:.0%} of all their"
        f" {PIECE}-character pieces, or {OVERLAP_CONTAINED:.0%} of the shorter one's)",
        f"related records: {len(pairs) - duplicates} pairs (something else in common; not duplicates)",
        f"  by evidence (a pair can have several): {_counts(by_kind, EVIDENCE_ORDER)}",
        f"  by strongest evidence: {_counts(Counter(p['strongest'] for p in pairs), EVIDENCE_ORDER)}",
        f"groups over {MAX_BUCKET} records, not expanded into pairs: {len(groups)}"
        f" (bodies overlap in {sum('body-overlap' in kinds for _ids, kinds in groups)})",
        f"body identical except whitespace: {exact_sets} sets, {extra} extra records"
        f" (same type and source too: {strict_sets} sets, {strict_extra} extra)",
        f"review sample: {len(chosen)} of {REVIEW_PAIRS} pairs"
        f" (short by {REVIEW_PAIRS - len(chosen)})",
        "nothing was changed; whether a pair is a duplicate is for a person to decide",
    ]


def _title(record):
    title = " ".join((record["headline"] or "(no headline)").split())[:160]
    return f"(본문 첫 줄) {title}" if record["headline_from_body"] else title


def review_document(mem_path, records, pairs, groups, exact, chosen, counts):
    """The private page a person reads and fills in."""
    show = f"python3 {shlex.quote(str(mem_path))} show"
    lines = [
        "# 중복 후보와 관련 기록 검토",
        "",
        "비공개 파일입니다. 기록 ID와 제목이 들어 있으니 저장소·메시지·모델 입력에 넣지 마세요.",
        "본문 칸은 싣지 않습니다. 다만 '(본문 첫 줄)'로 표시한 제목은 본문 일부입니다.",
        "판정 칸은 사람이 적습니다(같음 / 다름 / 모름). 이 도구는 판정하지 않고 기억을 바꾸지 않습니다.",
        "중복 후보는 본문이 실제로 겹치는 쌍이고, 관련 기록은 제목·주제·출처 같은 것만 같은 쌍입니다.",
        "본문이 겹쳐도 반대 지시일 수 있으니 두 기록을 읽고 정하세요.",
        "",
        "```",
        *counts,
        "```",
    ]
    for number, pair in enumerate(chosen, 1):
        raw, norm = pair["raw_difference"], pair["normalized_difference"]
        if raw is None:
            body = "원문 같음"
        else:
            body = (f"원문 다름 (첫 차이 {raw}, 길이 {pair['lengths'][0]}/{pair['lengths'][1]}; "
                    + ("기호·대소문자·공백을 접으면 같음)" if norm is None else f"접은 뒤 첫 차이 {norm})"))
        lines += ["", f"## {number}. 판정(사람):", "",
                  f"- 구분: {'중복 후보' if pair['duplicate'] else '관련 기록'}",
                  f"- 근거: {', '.join(pair['evidence'])}", f"- 본문: {body}"]
        if pair["audience_differs"]:
            lines.append("- 주의: 적용 대상(unit·field·repo)이 서로 다름")
        for label, rid in zip("AB", pair["ids"]):
            record = records[rid]
            lines.append(f"- {label} [{record['tier']}/{record['type']}] {_title(record)}")
            lines.append(f"  `{show} {shlex.quote(rid)} --no-touch`")
    if exact:
        lines += ["", "## 공백 말고는 본문이 같은 묶음", ""]
        lines += [f"- {len(ids)}건: {' '.join(f'`{rid}`' for rid in ids)}" for ids in exact]
    if groups:
        lines += ["", f"## {MAX_BUCKET}건을 넘어 쌍으로 펴지 않은 묶음", ""]
        lines += [f"- {len(ids)}건, {', '.join(kinds)}: {' '.join(f'`{rid}`' for rid in ids)}"
                  for ids, kinds in groups]
    return "\n".join(lines) + "\n"


def _write_private(text, out):
    """Create a new 0600 file. A page a person has filled in is never replaced."""
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def run(mem, *, out=None, summary_only=False):
    """CLI entry. Returns the process exit code."""
    if not mem.DB.exists():
        print(f"  (DB missing: {mem.DB})")
        return 1
    try:
        records, excluded = load(mem, mem.DB, mem.project_key(Path.cwd()))
    except (OSError, sqlite3.Error) as exc:
        sys.stderr.write(f"[duplicates] store unreadable: {type(exc).__name__}: {exc}\n")
        return 1
    pairs, groups, exact = analyze(records)
    chosen = sample(pairs)
    counts = summary(records, excluded, pairs, groups, exact, chosen)
    print("\n".join(counts))
    if summary_only or not (pairs or groups):
        return 0
    if out is None:
        state_home = Path(os.environ.get("XDG_STATE_HOME", mem.HOME / ".local" / "state"))
        out = state_home / "agent-memory" / f"duplicate-review-{datetime.datetime.now():%Y%m%d-%H%M%S-%f}.md"
    out = Path(out).expanduser()
    page = review_document(Path(mem.__file__).resolve(), records, pairs, groups, exact, chosen, counts)
    try:
        _write_private(page, out)
    except OSError as exc:
        sys.stderr.write(f"[duplicates] review page not written: {type(exc).__name__}: {exc}\n")
        return 1
    print(f"review page (private): {out}")
    return 0
