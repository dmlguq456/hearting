"""Bounded shell presentation of Fleet-owned facts, never input authority."""
import functools
import json
import os
import re
from pathlib import Path
from .config import ui_text
from .session_line import pending_wait, route_text, status_lines, _clean_model, _model_key, _effort_text, _eff_key, _percent, _level
from .session_handle import sanitize_title
from .token_budget import compaction_imminent
from .render_stages import route_stage_key


def state_label(value):
    code = {"active": "working", "running": "working", "working": "working",
            "done": "done", "completed": "done", "pending": "waiting", "todo": "waiting",
            "waiting": "waiting", "wait": "waiting", "idle": "idle", "failed": "failed",
            "dead": "failed", **{key: key for key in ("reconciling", "recovering", "attention", "degraded", "unrecorded")}}.get(str(value or ""), "unknown")
    return ui_text("fleet.session_panel.state_" + code)


def evidence_text(value):
    text = sanitize_title(str(value or ""))
    text = re.sub(r"\b[0-9a-f]{40}\b", lambda match: match[0][:7], text, flags=re.I)
    return " · ".join(part.strip() for part in re.split(r"\s*·\s*", text) if part.strip() not in {"", "·"})


def route_evidence(visibility, unit=False):
    """Translate reader codes only; quoted evidence is never a verdict."""
    codes = visibility.get("codes")
    if not isinstance(codes, dict) or codes.get("schema") != "route_visibility_codes_v1":
        return {"summary": ui_text("fleet.session_panel.evidence_unknown"), "next": "", "lines": []}
    text = lambda key: ui_text("fleet.session_panel." + key)
    verification = codes.get("verification") or {}
    stages = codes.get("stages") or []
    shape = codes.get("shape") or "unknown"
    shape = shape if shape in {"direct", "solo", "staged", "framed"} else "unknown"
    if unit:
        shape = "unit"          # (11-19: a unit route's recorded shape is `solo`, but its form is `unit`)
    summary = [text("shape_" + shape)]
    tests = [row for row in stages if len(row) == 4 and row[1] == "test"]
    test_state = "pass" if tests and all(row[2] == "done" and row[3] == "1" for row in tests) else "recorded" if tests else "none"
    summary.append(text("short_test_" + test_state))
    review = verification.get("review")
    passed, total = verification.get("review_passed"), verification.get("review_total")
    review_state = "pass" if not unit and review == "stages" and total and total != "0" and passed == total else "recorded" if review not in {None, "none"} else "none"
    summary.append(text("short_review_" + review_state))
    if verification.get("ci") == "same-head":
        summary.append(text("short_ci_same_head"))
    else:
        summary.append("CI ?")
    # The route's completion gate, as Fleet's route card marks it (``gate ✓``): a one-shot
    # route has no test or review stage, so this is its one recorded verification.
    if verification.get("gate") in {"proven", "failed", "unproven"}:
        summary.append(text("short_gate_" + verification["gate"]))
    lines = [[text("evidence_route"), text("shape_" + shape), "info"]]
    basis = codes.get("basis") or {}
    kind = basis.get("kind")
    lines.append([text("evidence_why"), text("basis_" + (kind if kind in {"user", "default", "frame-proposal", "preset"} else "unknown")), "dim"])
    for row in stages[:16]:
        if len(row) != 4: continue
        role = row[1] if row[1] in {"work", "review", "test", "gate", "frame", "resource"} else "work"
        lines.append([text("evidence_stages"), evidence_text(" · ".join([row[0], text("role_" + role), state_label(row[2])])), "info"])
    lines.extend([[text("evidence_test"), text("test_" + test_state), "dim"],
                  [text("evidence_review"), text("review_" + review_state), "dim"]])
    if verification.get("ci") in {"recorded", "same-head"}:
        lines.append(["CI", evidence_text(verification.get("ci_text_short")), "info"])
    else:
        lines.append(["CI", text("not_recorded"), "dim"])
    gate = verification.get("gate")
    finish = [text("gate_" + (gate if gate in {"none", "proven", "unproven", "failed"} else "none")),
              verification.get("head"), verification.get("closed_at")]
    lines.append([text("evidence_gate"), evidence_text(" · ".join(str(part) for part in finish if part)), "dim"])
    for label, quote in (codes.get("quoted") or [])[:8]:
        if label in {"test", "review", "CI", "result"} and quote:
            lines.append([text("evidence_" + label.lower()), evidence_text(quote), "info"])
    nxt = codes.get("next") or {}
    kind = nxt.get("kind")
    kind = kind if kind in {"closed", "attention", "no-response", "wait", "resume", "person", "start", "close"} else "unknown"
    accepted = verification.get("close_reason") == "accepted-by-parent"
    next_label = ui_text("route.close.accepted_by_parent") if accepted else text("next_" + kind)
    following = evidence_text(" · ".join(filter(None, [next_label, nxt.get("node"), nxt.get("harness")])))
    lines.append([text("evidence_next"), following, "info"])
    return {"summary": summary[0] + " · " + " ".join(summary[1:]), "next": following, "lines": lines}


def stage_mark(state):
    """A stage's mark as Fleet's stage rail draws it: done ✓, running ●, failed ✕, else none."""
    return {"active": "●", "running": "●", "working": "●", "reconciling": "●", "recovering": "●",
            "done": "✓", "completed": "✓", "failed": "✕", "dead": "✕"}.get(str(state or ""), "")


def stage_doer(node):
    """The stage's own doer values from Fleet's route record: harness, model, effort, time, round."""
    from .session_line import _clean_model, effort_label
    shown = {}
    harness = sanitize_title(str(node.get("h") or ""))[:32]
    if harness:
        shown["harness"] = harness
    if node.get("m"):
        shown["model"] = _clean_model(node["m"]) or sanitize_title(str(node["m"]))[:64]
    if effort_label(node.get("e")):
        shown["effort"] = effort_label(node.get("e"))
    if node.get("el"):
        shown["elapsed"] = sanitize_title(str(node["el"]))[:32]
    if type(node.get("r")) is int and node["r"] > 1:
        shown["round"] = node["r"]
    if node.get("gate") is True:
        shown["gate"] = True
    for key in ("verdict", "when", "unit", "out", "note", "says"):
        if node.get(key):
            shown[key] = sanitize_title(str(node[key]))[:160]
    return shown


def route_kind(row):
    """``autopilot-code (dev·q)``, the owner's model words and context: Fleet's unfolded kind line."""
    from .session_line import _clean_model, effort_label, token_text, _percent
    short = {"standard": "std", "light": "lt", "quick": "q", "thorough": "thr", "adversarial": "adv"}
    suffix = "·".join(short.get(value, value) for value in (row.get("mode"), row.get("intensity")) if value)
    kind = sanitize_title(str(row.get("capability") or ""))[:64]
    shown = {"kind_text": (kind or "·") + ("(" + suffix + ")" if suffix else "") if kind or suffix else ""}
    profile = sanitize_title(str(row.get("profile") or ""))[:32]
    if profile and profile != "deep":
        shown["profile"] = profile
    if _percent(row.get("owner_ctx_pct")) != "?":
        shown["owner_ctx"] = _percent(row["owner_ctx_pct"])
    elif token_text(row.get("owner_ctx_tokens")):
        shown["owner_ctx"] = token_text(row["owner_ctx_tokens"])
    for key in ("age", "resume", "worker_unit"):
        if row.get(key):
            shown[key] = sanitize_title(str(row[key]))[:64]
    if row.get("after"):
        shown["after"] = sanitize_title(str(row["after"]))[:200]
    if type(row.get("legs")) is int and row["legs"] > 0:
        shown["legs"] = row["legs"]
    # 11-17 (route row 5): the kind's own intensity word and the chain of kinds the route continues (name and state).
    intensity = sanitize_title(str(row.get("intensity") or ""))[:32]
    # 11-19 (the person, in order: "unit, one-shot, staged을 괄호로 넣어야하나 싶은데" / "unit도 어떤 모델을 부르냐에 따라서 강도는 정해질 수 있는 거잖아" /
    # "강도도 표기해 항상" / "unit과 one-shot의 의미가 딱 들으면 잘 구분이 되나? staged도 그 framed랑 함께 잘 표현이 되는 단어인가? 전반적으로 전향적
    # 검토가 필요해" / "team도 괜찮은데?"): the intensity of every route is sent, a unit route's too (11-20: the panel's drawing leaves a unit's out, `code(unit)`; this is the record's value); and the route's FORM (`unit`, `solo`, `team`:
    # who makes the work; `palette.route_form`, decided here once), which the panel draws in the bracket before the intensity (`code(team·standard)`).
    unit_route = str(row.get("capability") or "") == "unit"
    if intensity:
        shown["intensity"] = intensity
    from .palette import route_form
    form = route_form(row.get("capability"), row.get("shape"), row.get("field"))
    if form:
        shown["kind_form"] = form
    chain = [{"name": sanitize_title(str(leg[0]))[:24], "state": sanitize_title(str(leg[1]))[:12]}
             for leg in (row.get("chain") or ())[:6]
             if isinstance(leg, (list, tuple)) and len(leg) >= 2 and sanitize_title(str(leg[0]))]
    if chain and not unit_route:
        shown["chain"] = chain
    return shown


def route_workers(row):
    """Each live worker's stage, harness, model and context (Fleet's ``└ stage · n`` rows)."""
    from .session_line import _clean_model, _percent
    workers = []
    for item in row.get("worker_contexts") or ():
        if not isinstance(item, dict) or not item.get("stage"):
            continue
        worker = {"stage": sanitize_title(str(item["stage"]))[:64]}
        if item.get("harness"):
            worker["harness"] = sanitize_title(str(item["harness"]))[:32]
        if item.get("model"):
            worker["model"] = _clean_model(item["model"]) or sanitize_title(str(item["model"]))[:64]
        if _percent(item.get("ctx_pct")) != "?":
            worker["ctx"] = _percent(item["ctx_pct"])
        workers.append(worker)
    return {"workers": workers[:8]} if workers else {}


def compact_status(values, columns, native_owned=()):
    """One common bottom row; native-owned fields and full IDs are not repeated."""
    groups = []
    if "context" not in native_owned:
        percentage = _percent(values.get("ctx_pct"))
        groups.append([(ui_text("fleet.session_panel.context") + " ", "dim"),
                       (percentage, _level(values.get("ctx_pct")) if percentage != "?" else "dim")])
    if "quota" not in native_owned:
        for label, used, _reset in values.get("quota_windows") or [("5h", None, None), ("7d", values.get("weekly_pct"), None)]:
            groups.append([(str(label) + " ", "dim"), (_percent(used), _level(used) if used is not None else "dim")])
    mcp = values.get("mcp")
    if isinstance(mcp, dict) and mcp.get("total"):
        # OpenCode's hidden native sidebar listed these servers; keep the count.
        groups.append([("MCP ", "dim"), (f"{mcp.get('connected', 0)}/{mcp['total']}",
                                         "lvl_r" if mcp.get("failed") else "lvl_g")])
    parts = []
    for group in groups:
        if parts:parts.append((" · ", "dim"))
        parts.extend(group)
    return [parts] if parts else []


# No thread ID: a session is told apart by its number and title. The shell
# conceals Codex's own thread-id field instead (session_shell._codex_footer_plan).
SESSION_FIELDS = frozenset({"folder", "title", "branch", "model_quota"})


def session_status(values, columns):
    """The statusline items the panel paints besides its model row and summary.

    Folder, title, branch with its Git state and observation, per-model
    quotas, quota resets and running jobs, in the native statusline's order and
    glyphs. Context, 5h/7d, model, route and answer counts are already painted
    elsewhere in the panel; an item without a value is left out.
    """
    from .session_line import _remaining, SEPARATOR, _text
    from .explorer.grid import cell_width
    known = {**values, "jobs": None, "model_quotas": [(label, used) for label, used in values.get("model_quotas") or ()
                                                      if _percent(used) != "?"]}
    rows = status_lines(known, columns, wrap_long=True, fields=SESSION_FIELDS)
    if values.get("jobs"):
        # Running jobs join the last row when they fit, saving a row at 80.
        job = [(">_", "lvl_g"), (" running: ", "dim"), (_text(values["jobs"]), "loc_repo")]
        width = lambda parts: sum(cell_width(text) for text, _key in parts)
        if rows and width(rows[-1]) + cell_width(SEPARATOR) + width(job) <= columns:
            rows[-1] = rows[-1] + [(SEPARATOR, "dim")] + job
        else:
            rows.extend(status_lines({"jobs": values["jobs"]}, columns, wrap_long=True, fields=()))
    resets = [(str(label), _remaining(reset)) for label, _used, reset in values.get("quota_windows") or ()]
    resets = [(label, left) for label, left in resets if left]
    if resets:
        parts = [("↻ ", "dim")]
        for index, (label, left) in enumerate(resets):
            parts += [(" · " if index else "", "dim"), (label + " ", "dim"), (left, "dim")]
        rows.append([part for part in parts if part[0]])
    return rows


def session_brief(values):
    """Title, running jobs and branch as short items, most needed first.

    The panel packs these into whatever is left (a spare row or its bottom
    edge) when a question takes the rows the full session rows would use, so
    no observed value leaves the screen while the question is shown first.
    """
    from .session_line import line_segments, _text
    items = []
    title = line_segments(values, 10000, complete=True, fields={"title"})
    if title:
        items.append(title)
    if values.get("jobs"):
        items.append([(">_ ", "lvl_g"), (_text(values["jobs"]), "loc_repo")])
    if values.get("branch"):
        items.append([("⎇ ", "dim"), (_text(values["branch"]), "branch_s")])
    return items


def notice_line(values, routes, questions):
    """The one line under Claude's input while the panel paints the status area.

    Only what the person must do now, one item by priority: an answer this session
    owes, compaction imminent, a context or usage reading at Fleet's red level, then
    a failed, attention-needing or blocked route. No item means an empty line. News
    (a received report, a route's result) and the release lines stand in MESSAGES,
    the ROUTE box and the panel's tidy-notice slot instead. Values, glyphs and colors
    are the panel's own; nothing here collects, judges or authorizes anything new.
    """
    from .render_cells import _LIVE_GLYPH
    here = sum(1 for item in questions or () if isinstance(item, dict) and item.get("answerable") is True
               and (item.get("request_state") or "open") == "open")
    # The panel's own count (11-14): every wait of this session a person must answer, the ones
    # answered in another place too. `Ctrl+]` is named only when the panel answers one; else the
    # place the answer goes, from the guidance line.
    counted = values.get("answer_wait")
    waiting = counted if type(counted) is int and counted > here else here
    if waiting:
        from .session_line import answer_wait_word
        place = sanitize_title(str(values.get("wait_place") or ""))[:40]
        return [(answer_wait_word() + " " + str(waiting), "g_blocked"),
                *([(" │ Ctrl+]", "dim")] if here else [(" │ " + place, "dim")] if place else [])]
    if compaction_imminent(values.get("compaction_pressure")):
        return [("⚠ ", "lvl_r"), (ui_text("fleet.context.compaction_imminent"), "lvl_r")]
    readings = [(ui_text("fleet.session_panel.context"), values.get("ctx_pct"))]
    readings += [(str(label), used) for label, used, _reset in values.get("quota_windows") or ()]
    readings += [(str(label), used) for label, used in values.get("model_quotas") or ()]
    for label, used in readings:
        if _percent(used) != "?" and _level(used) == "lvl_r":
            return [("⚠ ", "lvl_r"), (label + " ", "dim"), (_percent(used), "lvl_r")]
    for route in routes or ():
        if route.get("state") in {"dead", "failed", "attention", "degraded"}:
            return [(_LIVE_GLYPH["dead"] + " ", "g_dead"), (route.get("state_label") or "", "g_dead"),
                    (" · " + (route.get("title") or route.get("id") or ""), "loc_repo")]
        if route.get("state") == "blocked":
            # The common reader's blocked route waits on a person: Fleet's ◑ and
            # its "answer needed" wording, not a failure.
            return [(_LIVE_GLYPH["blocked"] + " ", "g_blocked"), (ui_text("fleet.session_block.open"), "lvl_y"),
                    (" · " + (route.get("title") or route.get("id") or ""), "loc_repo")]
    return []


ROLES = ("owner", "frame", "worker")


def route_gauge_cells(columns):
    """Gauge width for doers that use the older, separate context row."""
    return max(5, min(10, (int(columns or 40) - 8) // 4))


def doer_paint(row, cells=None):
    """Paint the doer's values. The side panel uses gauge5 on wide owner and worker rows."""
    from .session_line import effort_label, gauge_parts, token_text
    shown = {}
    harness = sanitize_title(str(row.get("harness") or ""))[:32]
    if harness:
        shown.update(harness=harness, harness_key="hb_" + harness)
    model = row.get("model")
    if model:
        shown.update(model_text=_clean_model(model) or "", model_key=_model_key(model, harness=harness or None))
    effort = effort_label(row.get("effort"))
    if effort:
        shown.update(effort=effort, effort_key=_eff_key(row.get("effort"), False))
    # 11-17 (panel route row, CTX and NOW): what the session is on now, one line (Fleet's NOW value).
    now_text = sanitize_title(str(row.get("now") or ""))[:160]
    if now_text:
        shown["now"] = now_text
    percent = row.get("ctx_pct")
    if _percent(percent) != "?":
        shown.update(ctx=_percent(percent), ctx_key=_level(percent), gauge=[list(part) for part in gauge_parts(percent)],
                     gauge5=[list(part) for part in gauge_parts(percent, cells=5)])
        if cells:
            # Still emitted for older readers; the panel draws no separate context row (11-30): its context stands on the identity row.
            shown["gauge_row"] = [list(part) for part in gauge_parts(percent, cells=cells)]
    elif token_text(row.get("ctx_tokens")):
        # No window known: the exact token count, as Fleet writes it, never a made-up percent.
        tokens = token_text(row["ctx_tokens"])
        shown.update(ctx=tokens, ctx_key="dim", gauge=[[tokens, "dim"]], gauge5=[[tokens, "dim"]])
        if cells:
            shown["gauge_row"] = [[tokens, "dim"]]
    return shown


def called_rows(items, now, depth=0):
    """The unit legs a row's attempt started and still runs, painted as a worker's row is: its mark, the unit's short
    name, its harness, model and effort, its time; the ones it started in turn under it."""
    from .session_line import route_glyph, elapsed_text, _number
    out = []
    for item in (items if isinstance(items, list) else ())[:8]:
        if not isinstance(item, dict):
            continue
        unit = sanitize_title(str(item.get("unit") or ""))[:48]
        if not unit:
            continue
        marker = item.get("marker") if item.get("marker") in ("working", "idle", "blocked", "dead", "stale") else "idle"
        glyph, key = route_glyph(marker)
        shown = {"glyph": glyph, "glyph_key": key, "kind": marker, "unit_word": unit, **doer_paint(item, None)}
        # Under the route the unit is a row of its own: its title and its kind (its field: `code`, `docs`), as a unit route's.
        title = sanitize_title(str(item.get("title") or ""))[:160]
        if title:
            shown["title"] = title
        # (The word and its hue come from the recorded field, here at the boundary where they are drawn: `kind` is Fleet's tree label,
        # already a display word (`explore`), and is no field. Only an older record with no field falls back to its `kind`.)
        from .palette import route_field, route_word, ROUTE_FIELDS
        word = sanitize_title(str(item.get("field") or ""))[:16]
        if word not in ROUTE_FIELDS:
            word = sanitize_title(str(item.get("kind") or ""))[:16]
        if word in ROUTE_FIELDS:
            shown["kind_word"] = route_word(word, unit)
            if route_field(word, word):
                shown["kind_field"] = route_field(word, word)
        if _number(item.get("since")) is not None:
            shown["elapsed"] = elapsed_text(max(0.0, (now - item["since"]) / 60))
        below = called_rows(item.get("called"), now, depth + 1) if depth < 3 else []
        if below:
            shown["called"] = below
        out.append(shown)
    return out


def route_row(row, now=None, *, cells=None):
    """A route row's painted values (spec rules 5-7); an unreported value is left out."""
    import time
    from .session_line import (route_glyph, effort_label, gauge_parts, elapsed_text,
                               stage_glyph, stage_at, token_text, _number)
    from .explorer.live import _short_capability
    now = time.time() if now is None else now
    # The producer's Fleet marker; an older cache row has only its state.
    marker = row.get("marker")
    if marker not in ("working", "idle", "blocked", "dead", "done", "stale"):
        state = str(row.get("state") or "")
        marker = {"failed": "dead", "attention": "dead", "degraded": "dead"}.get(state, state)
        marker = marker if marker in ("working", "idle", "blocked", "dead", "done", "stale") else "idle"
    glyph, key = route_glyph(marker)
    shown = {"glyph": glyph, "glyph_key": key, "kind": marker}
    # Spec E9 rule 36: the doer's recorded role (owner, frame or worker; none unrecorded) and
    # the route's kind in Fleet's own word (``code``, ``lab``, ``frame``: Fleet's KIND).
    if row.get("role") in ROLES:
        shown["role"] = row["role"]
    kind_word = _short_capability(sanitize_title(str(row.get("capability") or ""))[:64] or None)
    if kind_word:
        shown["kind_word"] = kind_word
        # 11-18: the field whose hue the kind word and its bracket wear (one of five); none = the body color.
        from .palette import route_field, route_word, ROUTE_FIELDS
        field = route_field(sanitize_title(str(row.get("field") or ""))[:16], kind_word)
        if field:
            shown["kind_field"] = field
        # A unit route (one worker, no owner): its first word is the route's field (what the work is: `code`, `docs`; an
        # older route that records none keeps `unit`) and the unit's short name (`qa/code-review` reads `code-review`) stands
        # on the worker's line. It is nobody's leg, and its bracket is its form alone (`code(unit)`, 11-20): its intensity is not a choice.
        if kind_word == "unit":
            shown["unit_route"] = True
            whole = sanitize_title(str(row.get("worker_unit") or ""))
            unit = whole.rsplit("/", 1)[-1][:48]
            if unit:
                shown["unit_word"] = unit
            word = sanitize_title(str(row.get("field") or ""))[:16]
            if word in ROUTE_FIELDS:
                shown["kind_word"] = route_word(word, whole)     # (`other` says nothing: the unit's last word, `explore`)
                field = route_field(word, word)
                if field:
                    shown["kind_field"] = field
                else:
                    shown.pop("kind_field", None)
    aligned = shown.get("role") in ("owner", "worker") and not shown.get("unit_route")
    shown.update(doer_paint(row, None if aligned else cells))
    minutes = None
    if _number(row.get("since")) is not None:
        minutes = max(0.0, (now - row["since"]) / 60)
    elif _number(row.get("elapsed_min")) is not None:
        minutes = row["elapsed_min"]
    if minutes is not None:
        shown["elapsed"] = elapsed_text(minutes)
    # Spec E9 rule 43: the owner's values when a worker leads the row, and each stage worker
    # running now (its mark, role, stage, open tool and its own time); a row from an older
    # producer has neither and keeps its one doer.
    if isinstance(row.get("owner_doer"), dict):
        shown["owner_paint"] = doer_paint(row["owner_doer"], cells if shown.get("unit_route") else None)
    if isinstance(row.get("workers_live"), list):
        shown["workers_live"] = []
        for item in row["workers_live"][:8]:
            if not isinstance(item, dict):
                continue
            marker = item.get("marker") if item.get("marker") in ("working", "idle", "blocked", "dead", "stale") else "idle"
            glyph, key = route_glyph(marker)
            role = "frame" if item.get("role") == "frame" else "worker"
            worker = {"glyph": glyph, "glyph_key": key, "kind": marker, "role": role,
                      "stage": sanitize_title(str(item.get("stage") or ""))[:64],
                      **doer_paint(item, cells if role == "frame" or shown.get("unit_route") else None)}
            for name, limit in (("tool", 48), ("target", 120)):
                value = sanitize_title(str(item.get(name) or ""))[:limit]
                if value and (name == "tool" or worker.get("tool")):
                    worker[name] = value
            if _number(item.get("since")) is not None:
                worker["elapsed"] = elapsed_text(max(0.0, (now - item["since"]) / 60))
            # The worker's stage name in the color Fleet gives that stage of this route (matched by its name).
            keys = {sanitize_title(str(node.get("name") or ""))[:64]: route_stage_key(i, node.get("st"))
                    for i, node in enumerate(n for n in (row.get("stages") or ())[:16] if isinstance(n, dict))}
            if worker["stage"] in keys:
                worker["stage_key"] = keys[worker["stage"]]
            if item.get("called"):
                worker["called"] = called_rows(item["called"], now)
            shown["workers_live"].append(worker)
    if row.get("called"):
        shown["called"] = called_rows(row["called"], now)
    # The doer reports its open tool only while it works (Fleet's ``_route_doer``).
    tool = sanitize_title(str(row.get("tool") or ""))[:48]
    if tool:
        shown["tool"] = tool
    if type(row.get("agents")) is int and row["agents"] > 0:
        shown["agents"] = row["agents"]
    # What the doer is on now and just finished: Fleet's own unfolded activity rows.
    for key, limit in (("target", 120), ("tool_age", 16), ("after_tool", 160)):
        value = sanitize_title(str(row.get(key) or ""))[:limit]
        if value and (key == "after_tool" or tool):
            shown[key] = value
    if row.get("idle_tool") is True and not tool:
        shown["idle_tool"] = True
    stages = [node for node in (row.get("stages") or ()) if isinstance(node, dict)][:16]
    if len(stages) > 1:
        flow = []
        for node in stages:
            name = sanitize_title(str(node.get("name") or ""))[:64]
            mark = stage_glyph(node.get("st"))
            flow.append(name + (" " + mark if mark else ""))
        shown["flow"] = " › ".join(flow)
        current = stage_at(stages)
        if stage_glyph(stages[current].get("st")) in {"●", "✕"}:
            shown["step"] = (sanitize_title(str(stages[current].get("name") or ""))[:32] + " "
                             + stage_glyph(stages[current].get("st")) + " " + str(current + 1) + "/" + str(len(stages)))
    return shown


_REQUEST_STATES = ("preparing", "open", "partial", "final", "rejected", "cancelled")
_REQUEST_BODY_LINES = 200


def _request_age(seconds):
    seconds = int(max(0, seconds))
    if seconds < 90:
        return "%ds" % seconds
    if seconds < 90 * 60:
        return "%dm" % round(seconds / 60)
    if seconds < 48 * 3600:
        return "%dh" % round(seconds / 3600)
    return "%dd" % round(seconds / 86400)


def _request_delivery(row, gone=False):
    """The delivery word of one message's pending row (never the work state)."""
    state = (row or {}).get("state")
    # 11-17: a message the receiving window has not taken in is `waiting` (its words are `peer-steward show`'s:
    # `awaiting delivery` and why), not `sent`.
    word = {"pending": "waiting", "unverified": "sent", "queued": "delivered",
            "received": "seen"}.get(state)
    if state == "queued" and pending_wait(row):
        word = "waiting"
    if gone and word in ("waiting", "sent", "delivered"):
        word = "gone"
    return word


def _request_delivery_text(row, delivery):
    """The complete delivery text and the short status that fits on a panel row."""
    if delivery == "waiting":
        waiting = pending_wait(row)
        if waiting:
            return waiting
        label = ui_text("peer.delivery.waiting")
    else:
        label = ui_text("fleet.session_panel.request_delivery_" + delivery) if delivery else ""
    return label, label


def request_rows(views, now, tag_of, doer_of=None, own_repo=None, past=False):
    """The panel's lines for requests this session sent (``out``) and received (``in``).

    ``views`` are plain dicts made by the host (a ``peer-request-v1`` record, which side this
    session is on, the pending rows its messages are in, whether the receiver is confirmed
    ended, the sealed body): this function only words them, so Fleet's later request list
    can reuse it. Delivery (``sent``/``delivered``/``seen``) and the work state (``open``,
    ``partial``, ``final``, ``rejected``, ``cancelled``) are two columns and are never mixed;
    no ``in progress`` word appears (a route is what would say it). A closed request stays
    ``DONE_AFTERGLOW_MIN`` minutes after it closed, sent or received (11-16: the receiving
    window shows that it answered); a sent one longer while its last answer (or cancel
    notice) has not been seen by this session. A value that is unknown is left out.

    11-16 (the person: "[6c] claude opus 5.5 xhigh 이런식으로"): the other session's harness
    (the record's), and its model and effort from ``doer_of(harness, session_id)`` (a session
    value already read: ``{"model", "effort"}`` or None; nothing is collected here), painted as
    a route's doer (:func:`doer_paint`). A session that is gone keeps its name alone. (12-01, the
    person: "request 형식에 모델명은 제외하게끔 하자. 모델은 바뀔수가 있으니까. 하네스까지만 쓰면 될것
    같네..": the panel draws the harness alone of the paint, the model and effort stay in the row.)

    ``past`` (12-22, the MESSAGES popup's past ones): the closed requests alone, however long ago they closed; a row's
    ``age`` is when it closed (:func:`session_line.when_text`), and ``at`` the time itself.
    """
    from .session_line import when_text
    from .model import DONE_AFTERGLOW_MIN
    rows = []
    for view in views or ():
        record = view.get("record") if isinstance(view, dict) else None
        if not isinstance(record, dict) or record.get("state") not in _REQUEST_STATES:
            continue
        state = record["state"]
        side = "out" if view.get("side") == "out" else "in"
        deliveries = view.get("rows") or {}
        revisions = record.get("revisions") or []
        reports = [r for r in record.get("reports") or () if isinstance(r, dict)]
        current = next((r for r in reversed(revisions) if r.get("state") == "current"),
                       revisions[-1] if revisions else {})
        closed = state in ("final", "rejected", "cancelled")
        if past and not closed:
            continue
        event_at = None
        if state == "cancelled":
            event_at = (record.get("cancel") or {}).get("at")
        elif closed or state == "partial":
            event_at = max((r["at"] for r in reports if not r.get("late")
                            and type(r.get("at")) in (int, float)), default=None)
        if closed:
            closed_at = event_at or record.get("updated") or 0
            last_ref = ((record.get("cancel") or {}).get("notice_ref") if state == "cancelled"
                        else next((r.get("transfer_ref") for r in reversed(reports) if not r.get("late")), None))
            # (Only a sent one waits for this session to see its answer; a received one's answer is this session's own.)
            unseen = (side == "out" and bool(last_ref)
                      and (deliveries.get(last_ref) or {}).get("state") != "received")
            if now - closed_at >= DONE_AFTERGLOW_MIN * 60 and not unseen and not past:
                continue
        age = when_text(closed_at, now) if past else _request_age(now - (record.get("updated") or now))
        other = record.get("recipient" if side == "out" else "requester") or {}
        # (A session on another registered server has its own server's number, `74@server-b`; this one's say nothing of it.)
        tag = other.get("name") if other.get("server") else tag_of(other.get("harness"), other.get("session_id"))
        who = "[" + str(tag).strip("[]") + "]" if tag else str(other.get("name") or "")
        # The other session as a route's doer reads (`[6c] claude`; 12-01: the panel draws the harness alone, the
        # model and effort stay in the paint): only while it has its Fleet number; its model and effort only
        # as far as a value already read knows them.
        doer = {}
        if tag and other.get("harness") in ("claude", "codex", "opencode"):
            known = None
            if doer_of is not None and not other.get("server"):
                try:
                    known = doer_of(other.get("harness"), other.get("session_id"))
                except Exception:  # noqa: BLE001 - a display value never costs the row
                    known = None
            known = known if isinstance(known, dict) else {}
            doer = doer_paint({"harness": other["harness"], "model": known.get("model"), "effort": known.get("effort")})
            # 11-18 (the person: "세션 id 외에도 repo 위치까지 request는 표시를 해주는게 좋겠네"): the other session's repository name as
            # Fleet writes it (a value the shared pass already read); not drawn for a session of this window's own repository.
            repo = known.get("repo")
            if isinstance(repo, str) and repo and repo != own_repo:
                doer["repo"] = repo
        delivery_row = deliveries.get(current.get("transfer_ref"))
        delivery = _request_delivery(delivery_row, gone=bool(view.get("gone")))
        word = lambda key: ui_text("fleet.session_panel." + key)  # noqa: E731
        work = word("request_state_" + state)
        # A reserved message whose seal is not there is shown, never dropped (not confirmed).
        unconfirmed = [e for e in record.get("sending") or () if isinstance(e, dict)]
        # Folded: what this session still waits to see (a sent request not yet seen), else the work.
        delivery_text, delivery_head = _request_delivery_text(delivery_row, delivery)
        status = (delivery_text
                  if side == "out" and state in ("open", "partial") and delivery in ("waiting", "sent", "delivered")
                  else work)
        # 11-27 (the person: "방향만 다르면 화살표 방향만 반대로 하면 되는걸 왜 삼각형을써? 메시지는 안그러잖아"): a received
        # request is `←`, the arrow a received message wears; only the direction differs from a sent one's `→`.
        glyph = {"final": "✓", "rejected": "✕", "cancelled": "✕"}.get(state, "→" if side == "out" else "←")
        kind = ("request-rejected" if state in ("rejected", "cancelled")
                else "request-done" if closed else "request-in" if side == "in" else "request-out")
        title = " ".join(str(record.get("title") or "").split())
        details = []
        head = ("%s %s %s · %s" % (str((record.get("requester") or {}).get("name") or ""), "→",
                                  str((record.get("recipient") or {}).get("name") or ""), record["id"])).strip()
        details.append(["", head, "dim"])
        label = str(current.get("label") or "")
        revision = ("%d %s" % (current.get("n", 1), label)).strip()
        superseded = [r for r in revisions if r.get("state") == "superseded"]
        if superseded:
            revision += " · " + ", ".join("%d %s" % (r["n"], word("request_superseded")) for r in superseded[-2:])
        details.append([word("request_label_revision"), revision, "loc_repo"])
        if delivery:
            details.append([word("request_label_delivery"), delivery_text, "dim"])
        work_text = work
        if state == "cancelled":
            # The cancel reason stands here whole: it is where the requester
            # leaves what remains ('일부 해 두고 인계 글로 넘김: <path>'), and
            # the record, the notice body and `show` already carry it verbatim.
            cancel_reason = " ".join(str((record.get("cancel") or {}).get("reason") or "").split())
            if cancel_reason:
                work_text += " · " + cancel_reason
        if state in ("partial", "final", "rejected") and reports:
            tail = reports[-1]
            if tail.get("remaining"):
                work_text += " · %s %s" % (word("request_label_remaining"), tail["remaining"])
            if state == "rejected" and tail.get("result"):
                work_text += " · " + tail["result"]
        if unconfirmed and state != "preparing":
            work_text += " · %s %d" % (word("request_state_preparing"), len(unconfirmed))
        details.append([word("request_label_work"), work_text,
                        "lvl_r" if state in ("rejected", "cancelled") else "loc_repo"])
        details.append([word("request_label_last"), age, "dim"])
        for report in reports[-4:]:
            kind_word = word("request_report_" + str(report.get("kind")))
            mark = "%d %s" % (report.get("n", 0), kind_word)
            if report.get("late"):
                rev = next((r for r in revisions if r.get("n") == report.get("revision")), {})
                # (12-16: a late answer to a revision still current, after its discussion ended or its request closed, is `늦은 답`.)
                mark += " · %d(%s)" % (report.get("revision", 0), word(
                    "request_superseded" if rev.get("state") == "superseded"
                    else "request_late" if rev.get("state") == "current" else "request_state_cancelled"))
            result = str(report.get("result") or "")
            details.append([word("request_label_reports"), (mark + (" · " + result if result else "")), "dim"])
        body = str(view.get("body") or "")
        body_lines = body.splitlines()
        rows.append({
            "id": record["id"], "way": "→" if side == "out" else "←", "glyph": glyph,
            "who": who, "title": title, "status": status, "age": age, **({"at": closed_at} if past else {}),
            "kind": kind, "state": state, "side": side, "delivery": delivery or "",
            # 11-30: a sent request that has just brought an answer, a refusal or a withdrawal (the panel folds the long list of
            # requests and keeps the ones this session must answer, then these, on top).
            **({"news": True} if side == "out" and event_at is not None
               and 0 <= now - event_at < DONE_AFTERGLOW_MIN * 60 else {}),
            **({"status_head": delivery_head} if delivery == "waiting" and status == delivery_text else {}),
            **({"delivery_held": True} if delivery == "waiting" and status == delivery_text
               and delivery_row["state"] == "queued" else {}),
            # 12-16: a discussion's record names its box (the requests tab draws it there alone, `discussion_rows`).
            **({"discussion": discussion_anchor(record)} if discussion_anchor(record) else {}),
            "details": details, "body": body_lines[:_REQUEST_BODY_LINES],
            "body_more": len(body_lines) > _REQUEST_BODY_LINES,
            "body_label": word("request_body"), **doer})
    order = {"request-in": 0, "request-rejected": 1, "request-out": 2, "request-done": 4}
    rows.sort(key=lambda row: order.get(row["kind"], 2))
    return rows


def discussion_anchor(record):
    """The id of the discussion a request record belongs to, or None for an ordinary request (12-16).

    A request opened as a discussion carries ``discussion_deadline``; a three-session discussion's second record
    names its root (``discussion_parent``), whose id is the discussion's. Only revision 1 is the discussion: a record
    with a later revision is an ordinary request again (``peer_request.discussion_revision``)."""
    if not isinstance(record, dict) or type(record.get("discussion_deadline")) not in (int, float):
        return None
    if any(isinstance(r, dict) and type(r.get("n")) is int and r["n"] > 1 for r in record.get("revisions") or ()):
        return None
    parent = record.get("discussion_parent")
    anchor = parent if isinstance(parent, str) and parent else record.get("id")
    return anchor if isinstance(anchor, str) and anchor else None


_SUMMARY_KEYS = ("result", "remaining", "evidence")
# `peer_request.discussion_summary`'s form: the summary a deadline, a stop, a new revision or a cancel writes itself.
_AUTOMATIC_SUMMARY = re.compile(r"결론: [^\n]*\n남은 이견: [^\n]*\n근거: [^\n]*")
# Before a label only: a list mark or a number (`- `, `* `, `• `, `1. `, `1) `); never a quote's `>`.
_SUMMARY_MARK = re.compile(r"^(?:[-*+•]\s+|\d+[.)]\s+)+")
# One list mark off a value taken from the line under its label (`근거:` / `- rq-…` reads `rq-…`); a number stays.
_SUMMARY_BULLET = re.compile(r"^[-*+•]\s+")
_SUMMARY_HEADING = re.compile(r"^#{1,6}(?:\s+|$)")
_SUMMARY_FENCE = re.compile(r"^(`{3,}|~{3,})(.*)$")
# A value of dashes alone says "none" (`peer_request.discussion_summary` writes `-`).
_SUMMARY_NONE = re.compile(r"[-—–]+")
_SUMMARY_EMPHASIS = ("**", "__", "*", "_")


def _summary_alnum(text):
    return any(c.isalnum() for c in str(text or ""))


@functools.lru_cache(maxsize=1)
def _summary_words():
    """``({label word: key}, {synthesis word}, label pattern, synthesis lead)``, the words casefolded: the three labels and
    `종합` in every language the screen's catalog has (12-16: a synthesis is written in its writer's language, read in this
    window's; the automatic one is always Korean), a label line with its value (`결론: 값`, `**결론:** 값`, `**결론**: 값`),
    and the `종합:` a synthesis may begin with, its emphasis taken off only in pairs (`**종합:**`, `**종합**:`)."""
    from .config import _ui_catalog
    words, synthesis = {"결론": "result", "남은 이견": "remaining", "근거": "evidence"}, {"종합"}
    try:
        catalog = _ui_catalog()
        for lang in catalog.LANGUAGES:
            for key in _SUMMARY_KEYS:
                word = " ".join(catalog.text("fleet.session_panel.discussion_" + key, lang).strip().rstrip(":：").split())
                if word:
                    words.setdefault(word, key)
            word = " ".join(catalog.text("fleet.session_panel.discussion_synthesis", lang).strip().rstrip(":：").split())
            if word:
                synthesis.add(word)
    except Exception:  # noqa: BLE001 - a missing catalog still reads the automatic summary's Korean labels
        pass

    def either(names):
        return "|".join(r"\s+".join(re.escape(part) for part in word.split()) for word in sorted(names, key=len, reverse=True))
    labelled = re.compile(r"^(?P<open>\*\*|__|\*|_)?(?P<word>%s)(?P<close>\*\*|__|\*|_)?\s*[:：](?P<rest>.*)$" % either(words), re.I)
    mark, word = r"\*\*|__|\*|_", "(?:%s)" % either(synthesis)
    lead = re.compile(r"^(?:(?P<a>%s)%s(?P=a)\s*[:：]|(?P<b>%s)%s\s*[:：](?P=b)|%s\s*[:：])\s*" % (mark, word, mark, word, word), re.I)
    return ({word.casefold(): key for word, key in words.items()}, {word.casefold() for word in synthesis}, labelled, lead)


def _summary_unwrap(value):
    """A value without the one pair of emphasis or backquotes that wraps it whole (`**한 번**` → `한 번`); any other mark stays
    (`2) B안`, `` `a()` 뒤에 `b()` ``)."""
    value = value.strip()
    for mark in (*_SUMMARY_EMPHASIS[:2], "`", *_SUMMARY_EMPHASIS[2:]):
        inner = value[len(mark):-len(mark)]
        if len(value) > 2 * len(mark) and value.startswith(mark) and value.endswith(mark) and mark not in inner:
            return inner.strip()
    return value


def _summary_word(line, marks=True):
    """The one word a line is once its heading mark, a number or list mark (``marks``), the emphasis around the whole line
    and a closing colon are off, casefolded (`## 1. 결론` → `결론`, `**종합:**` → `종합`)."""
    bare = _SUMMARY_HEADING.sub("", line, count=1)
    bare = (_SUMMARY_MARK.sub("", bare, count=1) if marks else bare).strip().rstrip(":：").strip()
    for mark in _SUMMARY_EMPHASIS:
        if len(bare) > 2 * len(mark) and bare.startswith(mark) and bare.endswith(mark):
            bare = bare[len(mark):-len(mark)].strip()
            break
    return " ".join(bare.rstrip(":：").split()).casefold()


def _summary_lines(summary):
    """``(kind, line)`` for each line of a summary, its spaces made one: ``"skip"`` (blank, or without a letter or a digit),
    ``"fence"`` (a code fence's line or one inside it, followed to its closing fence; an unclosed one runs to the end),
    ``"code"`` (indented four spaces at the top, or after a blank line, a heading or a closing fence), ``"quote"`` (`>`),
    ``"heading"`` (`#`) or ``"text"``. A byte order mark at its start is no character of it."""
    fence, opens = None, True
    for raw in str(summary or "").removeprefix("\ufeff").splitlines():
        line = " ".join(raw.split())
        if fence is not None:
            if re.fullmatch(re.escape(fence[0]) + "{%d,}" % len(fence), line):
                fence, opens = None, True
            yield "fence", line
            continue
        indent = len(raw.expandtabs(4)) - len(raw.expandtabs(4).lstrip(" "))
        if line and indent >= 4 and opens:
            yield "code", line
            continue
        if (opened := _SUMMARY_FENCE.match(line)) and not (opened[1][0] == "`" and "`" in opened[2]):
            fence = opened[1]
            yield "fence", line
            continue
        kind = ("skip" if not _summary_alnum(line) else "quote" if line.startswith(">")
                else "heading" if _SUMMARY_HEADING.match(line) else "text")
        opens = kind in ("skip", "heading")
        yield kind, line


def _summary_label(kind, line):
    """``(key, value)`` of a label's line, or None: ``value`` None for a label alone (`결론:`, `## 결론`, `**결론**`,
    `결론`, `- 결론`, `결론: **`), ``"-"`` for one that says none (`결론: -`). A label alone is exactly a label word once its
    heading mark, number or list mark, the emphasis around the whole line and a closing colon are off (`## 결론 (요약)` is none)."""
    if kind not in ("text", "heading"):
        return None
    words, _synthesis, labelled, _lead = _summary_words()
    if key := words.get(_summary_word(line)):
        return key, None
    match = labelled.match(_SUMMARY_MARK.sub("", _SUMMARY_HEADING.sub("", line, count=1), count=1).strip())
    if not match or (match["close"] and match["close"] != match["open"]):
        return None
    rest = match["rest"].strip()
    if match["open"] and not match["close"]:
        # (`**결론:** 값`: the emphasis closes after the colon; `**결론: 값**`: at the end of the line.)
        if rest.startswith(match["open"]):
            rest = rest[len(match["open"]):].strip()
        elif rest.endswith(match["open"]):
            rest = rest[:-len(match["open"])].strip()
    rest = _summary_unwrap(rest)
    key = words[" ".join(match["word"].split()).casefold()]
    return key, ("-" if _SUMMARY_NONE.fullmatch(rest) else rest if _summary_alnum(rest) else None)


def _summary_parts(summary):
    """``{"result", "remaining", "evidence", "synthesis"}`` of a stored summary (an automatic one's who and which step, worded
    here in this window's language; an older record's three lines; or the opener's own synthesis in any form), the one reading
    the box, the timeline and the popup share; a part whose value is ``"-"`` says it has none.

    12-16 (the supervisor's rule, the third review of #2537): only what a synthesis begins with is read; nothing is looked
    for further down. Its beginning is its first line past blank lines, lines without a letter or a digit and a line
    that is `종합` alone (`## 종합`, `**종합**`, `종합:`). There, label lines that follow one another are read (`라벨: 값`;
    a label alone with the text line under it, one list mark off, unless another label, a heading, a quote or a fence
    comes first; a dash says none and takes nothing) up to the first other line. A sentence there stands as ``synthesis``
    (`종합: …`, a leading `종합:` off); anything else (a heading, a quote, a fence, indented code) gives nothing."""
    if isinstance(summary, dict):
        from .explorer.output import utility
        return utility("peer_request").discussion_summary_parts(summary, ui_text)
    _words, synthesis, _labelled, lead = _summary_words()
    lines = list(_summary_lines(summary))
    at = 0
    while at < len(lines) and (lines[at][0] == "skip" or lines[at][0] in ("text", "heading")
                               and _summary_word(lines[at][1], marks=False) in synthesis):
        at += 1
    if at == len(lines):
        return {}
    if _summary_label(*lines[at]) is None:
        if lines[at][0] != "text":
            return {}
        first = _summary_unwrap(lead.sub("", _summary_unwrap(lines[at][1]), count=1))
        return {"synthesis": first} if _summary_alnum(first) else {}
    found = {}
    while at < len(lines):
        kind, line = lines[at]
        at += 1
        if kind == "skip":
            continue
        if (label := _summary_label(kind, line)) is None:
            break
        key, value = label
        if value is None:                         # a label alone: the text line under it
            under = at
            while under < len(lines) and lines[under][0] == "skip":
                under += 1
            if under < len(lines) and lines[under][0] == "text" and _summary_label(*lines[under]) is None:
                value, at = _summary_unwrap(_SUMMARY_BULLET.sub("", lines[under][1], count=1)), under + 1
        if value is not None:
            found.setdefault(key, value)
    return found


def _summary_automatic(summary):
    """A summary nobody wrote: stored as who and which step, or (an older record) as `peer_request.discussion_summary`'s lines."""
    return isinstance(summary, dict) or (isinstance(summary, str) and _AUTOMATIC_SUMMARY.fullmatch(summary) is not None)


def _discussion_delivery(view, revision):
    """``(concern, unreached)`` for the opener, from this member's own request view: the current delivery concern, and whether
    the opener's follow-up (the message read once one is sent) has not reached that session."""
    record = view["record"]
    followups = revision.get("followups") or ()
    row = (view.get("rows") or {}).get(followups[-1] if followups else revision.get("transfer_ref"))
    delivery = _request_delivery(row, gone=bool(view.get("gone")))
    detail, head = _request_delivery_text(row, delivery) if delivery in ("waiting", "gone") else ("", "")
    sending = sum(isinstance(entry, dict) for entry in record.get("sending") or ())
    if sending or record["state"] == "preparing":
        preparing = ui_text("fleet.session_panel.request_state_preparing")
        if sending:
            preparing += " %d" % sending
        detail = detail + " · " + preparing if detail else preparing
        head = head or preparing
    return ({"head": head, "text": detail} if head else None), bool(followups) and delivery in ("waiting", "gone")


def _discussion_answers(record):
    return [r for r in (record or {}).get("reports") or () if isinstance(r, dict)
            and r.get("revision") == 1 and not r.get("late")]


def discussion_afterglow_expired(views, now, closed_at):
    """A closed discussion ages out unless the opener has an unseen last reply or cancellation."""
    from .model import DONE_AFTERGLOW_MIN
    if now - closed_at < DONE_AFTERGLOW_MIN * 60:
        return False
    for view in views:
        if view.get("side") != "out":
            continue
        record = view["record"]
        last = ((record.get("cancel") or {}).get("notice_ref") if record.get("state") == "cancelled"
                else next((r.get("transfer_ref") for r in reversed(_discussion_answers(record))), None))
        if last and ((view.get("rows") or {}).get(last) or {}).get("state") != "received":
            return False
    return True


def discussion_rows(views, now, tag_of, own=None, past=False):
    """The requests tab's discussion boxes (12-16): one dict a discussion, worded from the records alone.

    ``views`` are :func:`request_rows`' views; a view of a discussion record may carry ``group``, the discussion's
    records the host read (``peer_request.discussion_records``: a three-session discussion's root and its second
    record, so a session in it sees the other session's turns and the opener's synthesis). A discussion is open until
    its record closes (two sessions) or its synthesis is written (three; ended too once both records closed and the
    deadline passed). It stays as a request row does (``DONE_AFTERGLOW_MIN``, longer for the opener while its last
    answer is not seen). Nothing here changes a record; the rule of turns is ``peer_request``'s, read back:
    each session's first answer (partial), the opener's one follow-up once every partial is in, then each session's
    final answer; with three sessions the opener closes it with a synthesis (or a cancel, whose summary is automatic).
    ``own`` is this window's ``(harness, session_id)``: its number is drawn bold. (12-16: so is the number of a session
    this one took over, as the commands' ``current_requester``/``current_recipient`` follow it: the records this
    session's views list are its own on their side.) Open boxes whose next turn is this window's come first.
    ``past`` (12-22, the MESSAGES popup's past ones): the ended ones alone, however long ago; each says when it ended (``at``)
    and how (``ended``: a conclusion somebody gave, or the word for an end without one)."""
    from .session_line import when_text
    word = lambda key, **fields: ui_text("fleet.session_panel." + key, **fields)  # noqa: E731
    groups = {}
    own = tuple(own) if own else None
    mine = {own} if own else set()
    for view in views or ():
        record = view.get("record") if isinstance(view, dict) else None
        if not isinstance(record, dict) or record.get("state") not in _REQUEST_STATES:
            continue
        endpoint = record.get("requester" if view.get("side") == "out" else "recipient")
        if own and isinstance(endpoint, dict):
            mine.add((endpoint.get("harness"), endpoint.get("session_id")))
        anchor = discussion_anchor(record)
        if anchor is None or view.get("discussion_expired"):
            continue
        group = groups.setdefault(anchor, {"records": {}, "views": []})
        group["views"].append(view)
        # (12-16: a record stays in its discussion after a new revision made it an ordinary request: the root keeps the synthesis,
        # either record the answers its opening took. What came of its later revisions is not the discussion's, below.)
        for item in [record, *(view.get("group") or ())]:
            if (isinstance(item, dict) and isinstance(item.get("id"), str)
                    and (item["id"] == anchor or discussion_anchor(item) == anchor
                         or (item.get("discussion_parent") == anchor and type(item.get("discussion_deadline")) in (int, float)))):
                group["records"].setdefault(item["id"], item)
    own_tag = tag_of(*own) if own else None
    rows = []
    for anchor, group in groups.items():
        records = sorted(group["records"].values(), key=lambda r: (r["id"] != anchor, r.get("created") or 0))
        root = records[0]
        pair = root.get("discussion_pair") if isinstance(root.get("discussion_pair"), dict) else None
        opener_end = root.get("requester") or {}

        def entry(endpoint):
            endpoint = endpoint if isinstance(endpoint, dict) else {}
            me = (endpoint.get("harness"), endpoint.get("session_id")) in mine
            # (A session this one took over reads as this window: its number, its harness.)
            if me and own_tag:
                endpoint = {**endpoint, "harness": own[0], "session_id": own[1]}
            harness = endpoint.get("harness") if endpoint.get("harness") in ("claude", "codex", "opencode") else "other"
            tag = tag_of(endpoint.get("harness"), endpoint.get("session_id"))
            name = str(tag).strip("[]") if tag else sanitize_title(str(endpoint.get("name") or ""))[:16] or "?"
            # (12-22: a temporary member, `discussion_guest`, has no number: its harness's name and 「임시」, in that harness's color)
            guest = str(endpoint.get("session_id") or "").startswith("temporary-")
            return {"tag": name, "key": "hb_" + harness if tag or guest else "dim", **({"me": True} if me else {})}
        opener = entry(opener_end)
        # The sessions in it, the root's first: each with its own record (a second record not opened yet has none).
        members = [(record.get("recipient") or {}, record) for record in records]
        if pair and len(records) == 1 and isinstance(pair.get("recipient"), dict):
            members.append((pair["recipient"], None))
        three = bool(pair)
        deadline = root.get("discussion_deadline")
        summary = pair.get("summary") if pair and isinstance(pair.get("summary"), (str, dict)) else None

        closed = lambda record: (record or {}).get("state") in ("final", "rejected", "cancelled")  # noqa: E731
        # 12-16: a record a new revision made an ordinary request again ended its part then (`peer_request.settle_discussion`
        # writes the synthesis of the answers secured the same moment): its later revisions are not this discussion's.
        revised = {}
        for record in records:
            later = [float(v.get("created") or 0) for v in record.get("revisions") or ()
                     if isinstance(v, dict) and type(v.get("n")) is int and v["n"] > 1]
            if later:
                revised[record["id"]] = min(later)
        if three:
            done = (summary is not None or bool(revised)
                    or (len(records) == 2 and all(closed(r) for r in records) and now >= deadline))
        else:
            done = closed(root)
        # The latest close, including a synthesis written to the root, or the deadline that ended it.
        closed_at = max(revised.get(r["id"], float(r.get("updated") or 0)) for r in records)
        if three and summary is None:
            closed_at = max(closed_at, float(deadline))
        if not done if past else done and discussion_afterglow_expired(group["views"], now, closed_at):
            continue
        outgoing = {v["record"]["id"]: v for v in group["views"] if v.get("side") == "out"}
        turns, waiting_first, waiting_followup, waiting_final = [], [], [], []
        for endpoint, record in members:
            replies = _discussion_answers(record)
            partial = next((r for r in replies if r.get("kind") == "partial"), None)
            terminal = next((r for r in replies if r.get("kind") in ("final", "reject")), None)
            first = next((r for r in (record or {}).get("revisions") or () if isinstance(r, dict) and r.get("n") == 1), {})
            followup = bool(first.get("followups"))
            cancelled = (record or {}).get("state") == "cancelled" and (record or {}).get("id") not in revised
            final_mark = ("✓" if terminal and terminal.get("kind") == "final" else "✕" if terminal or cancelled else "·")
            turns.append({**entry(endpoint), "turns": [
                {"word": word("request_report_partial"), "mark": "✓" if partial else "·"},
                {"word": word("discussion_turn_followup"), "mark": "✓" if followup else "·"},
                {"word": word("request_report_final"), "mark": final_mark}]})
            if closed(record):
                continue
            unreached = False
            if record and not done and (view := outgoing.get(record["id"])):
                delivery, unreached = _discussion_delivery(view, first)
                if delivery:
                    turns[-1]["delivery"] = delivery
            if not partial and not terminal:
                waiting_first.append(entry(endpoint))
            elif partial and not followup:
                waiting_followup.append(entry(endpoint))
            # A follow-up that has not reached it is no final answer owed: its delivery line says where it stands.
            elif followup and not terminal and not unreached:
                waiting_final.append(entry(endpoint))
        next_turn = None
        if not done:
            # (12-22: a temporary member that could not answer is out, and the discussion goes on with who is left)
            stuck = any(closed(record) and not (record.get("guest") and record["state"] == "rejected")
                        and not any(r.get("kind") == "partial" for r in _discussion_answers(record))
                        for _endpoint, record in members if record)
            if three and (all(record is not None and closed(record) for _e, record in members) or stuck):
                next_turn = ([opener], word("discussion_synthesis"))
            elif waiting_first:
                next_turn = (waiting_first, word("request_state_partial"))
            # (A session that has its follow-up answers before the opener's next follow-up is named: the further turn first.)
            elif waiting_final:
                next_turn = (waiting_final, word("request_state_final"))
            elif waiting_followup:
                next_turn = ([opener], word("discussion_followup"))
        # Its words once ended: the written summary (the synthesis, or the cancel's automatic one), else the answers.
        names = {}
        for endpoint in [opener_end, *(endpoint for endpoint, _record in members)]:
            endpoint = endpoint if isinstance(endpoint, dict) else {}
            name = str(endpoint.get("name") or str(endpoint.get("session_id") or "")[:8])     # peer_request._name
            names.setdefault(name, []).append(entry(endpoint)["tag"])
        def tagged(value):
            # A `[name]` the records write for a session reads as its Fleet number where the name is one session's.
            for name, tags in names.items():
                if name and len(set(tags)) == 1 and tags[0] != name:
                    value = value.replace("[%s]" % name, "[%s]" % tags[0])
            return " ".join(str(value or "").split())
        parts = {}
        # A written synthesis keeps the evidence it quoted. Format references we generate from replies in the screen language.
        if summary is not None:
            parts = _summary_parts(summary)
        elif not three and root.get("state") == "cancelled" and isinstance((root.get("cancel") or {}).get("summary"), (str, dict)):
            parts = _summary_parts(root["cancel"]["summary"])
        elif done:
            results, remaining, evidence = [], [], []
            for endpoint, record in members:
                replies = _discussion_answers(record)
                answer = next((r for r in reversed(replies) if r.get("kind") != "reject"), {})
                if answer.get("result"):
                    results.append(answer["result"] if not three else "[%s] %s" % (entry(endpoint)["tag"], answer["result"]))
                if answer.get("remaining"):
                    remaining.append(answer["remaining"] if not three else "[%s] %s" % (entry(endpoint)["tag"], answer["remaining"]))
                evidence.extend(word("discussion_evidence_report", id=record["id"], revision=r["revision"], n=r.get("n", 0))
                                for r in replies)
                evidence.extend(str(r["artifact"]) for r in replies if r.get("artifact"))
            parts = {key: " · ".join(value) for key, value in
                     (("result", results), ("remaining", remaining), ("evidence", evidence)) if value}
        # (12-16: a synthesis that begins with a sentence reads `종합: <it>` in the conclusion's place, never `결론:`; a part that
        # says none, `-`, stands as no line.)
        label = lambda key: word("discussion_synthesis") + ":" if key == "synthesis" else word("discussion_" + key)  # noqa: E731
        lines = [{"label": label(key), "text": tagged(parts[key]), **({"evidence": True} if key == "evidence" else {})}
                 for key in ("synthesis", *_SUMMARY_KEYS) if parts.get(key) and parts[key] != "-"]
        left = max(0, int(-(-(deadline - now) // 60))) if not done else 0
        note = word("discussion_done") if done else word("discussion_left", n=left)
        # (12-16: a synthesis the opener wrote ended it whatever its form: `✕` is for an automatic summary without a conclusion,
        # and for one that says its conclusion is none, `결론: -`, as the automatic one does.)
        written = summary is not None and not _summary_automatic(summary)
        result = parts.get("result") if parts.get("result") != "-" else None
        mark = "⇄" if not done else ("✕" if parts.get("result") == "-" or not result and not written else "✓")
        # The popup's steps by time: the opening, each answer, the follow-ups, a cancel.
        steps = []
        opened = min((float(r.get("created") or 0) for r in records), default=0)
        steps.append((opened, {"who": opener, "text": word("discussion_opening"), "key": "dim",
                               "to": [entry(endpoint) for endpoint, _record in members]}))
        for endpoint, record in members:
            if not record:
                continue
            for event in record.get("events") or ():
                if isinstance(event, dict) and event.get("event") == "followup" and event.get("revision") == 1:
                    steps.append((float(event.get("at") or 0), {"who": opener, "text": word("discussion_followup"), "key": "dim",
                                                                "to": [entry(endpoint)]}))
            # (12-16: an answer that came after the discussion ended, its new revision or its synthesis, reads `늦은 답` first.)
            for report in [r for r in record.get("reports") or () if isinstance(r, dict) and r.get("revision") == 1]:
                kind = report.get("kind")
                said = [word("request_late")] if report.get("late") else []
                said += [word("request_state_partial" if kind == "partial" else "request_state_final" if kind == "final"
                              else "request_report_reject")]
                said += [tagged(report[k]) for k in ("result",) if report.get(k)]
                if report.get("remaining"):
                    said.append(word("discussion_remaining") + " " + tagged(report["remaining"]))
                steps.append((float(report.get("at") or 0), {"who": entry(endpoint), "text": " · ".join(said),
                                                             "key": "lvl_r" if kind == "reject" else "loc_repo"}))
            # 12-22: the person's words the opener put into it (`peer_request_cmd.say`), between the turns.
            for item in record.get("said") or ():
                steps.append((float(item.get("at") or 0), {"who": opener, "text": "%s 「%s」" % (word("discussion_said"), item.get("text") or ""),
                                                           "key": "loc_repo", "to": [entry(endpoint)]}))
            # (A cancel after a new revision cancelled that ordinary request, not the discussion.)
            cancel = record.get("cancel") if isinstance(record.get("cancel"), dict) and record["id"] not in revised else None
            if cancel:
                said = word("discussion_deadline") if cancel.get("deadline") else word("request_state_cancelled")
                reason = " ".join(str(cancel.get("reason") or "").split())
                steps.append((float(cancel.get("at") or 0), {"who": opener, "text": said + (" · " + reason if reason else ""),
                                                             "key": "lvl_r", "to": [entry(endpoint)]}))
        # 12-16: the synthesis is a step too (written then, or written by the new revision that ended it), with what the box reads
        # from it (its conclusion, else its first body line); an automatic summary without a conclusion, which nobody wrote, is none.
        headline = result or parts.get("synthesis") if summary is not None else None
        if summary is not None and (written or result):
            # (A new revision wrote it, the first of them: a later write to the root, a cancel of that ordinary request, does not move it.)
            at = min(revised.values()) if revised else float(root.get("updated") or 0)
            steps.append((at, {"who": opener, "text": " · ".join([word("discussion_synthesis"), *(
                [tagged(headline)] if headline else [])]), "key": "loc_repo"}))
        steps.sort(key=lambda item: item[0])
        timeline = [{**step, "when": when_text(at, now)} for at, step in steps]
        body = next((str(view.get("body") or "") for view in group["views"] if view.get("body")), "")
        body_lines = body.splitlines()
        head = word("discussion_head", id=anchor, deadline=when_text(deadline, now))
        # 12-16: the popup carries a written synthesis whole, in place of the lines the box reads from it: its indents, and one
        # blank line between its paragraphs.
        synthesis = []
        for line in (summary.splitlines() if written else ()):
            line = line.rstrip().expandtabs(4)
            if line or (synthesis and synthesis[-1]):
                synthesis.append(line)
        while synthesis and not synthesis[-1]:
            synthesis.pop()
        ended = {}
        if past:
            # A conclusion is the synthesis somebody wrote (three sessions) or the final answer (two): the one a stored automatic summary
            # takes from an answer that was only partial is nobody's, so such an end is said by its word alone.
            concluded = (isinstance(summary, str) if three else root.get("state") == "final") and any(parts.get(k) and parts[k] != "-" for k in ("synthesis", "result"))
            cancel = next((r["cancel"] for r in records if isinstance(r.get("cancel"), dict) and r["id"] not in revised), None)
            ended = {"at": closed_at, "concluded": concluded, "ended": word(
                "request_row_concluded" if concluded else "discussion_deadline" if cancel and cancel.get("deadline")
                else "request_state_cancelled" if cancel
                else "request_state_rejected" if any(r.get("state") == "rejected" for r in records) else "discussion_done")}
        mine_next = bool(next_turn) and any(e.get("me") for e in next_turn[0])
        rows.append((done, not mine_next, opened, {
            "id": anchor, "title": " ".join(str(root.get("title") or "").split()), "done": done, "mark": mark, "note": note, **ended,
            "opener": opener, "members": turns,
            "next": ({"label": word("discussion_next"), "who": next_turn[0], "word": next_turn[1], **(
                {"key": "synthesis"} if next_turn[1] == word("discussion_synthesis") else {})} if next_turn else None),
            "lines": lines,
            "popup": {"head": head + ("" if done else " · " + note), "timeline": timeline, "body": body_lines[:_REQUEST_BODY_LINES],
                      "body_more": len(body_lines) > _REQUEST_BODY_LINES, "body_label": word("discussion_opening"),
                      **({"lines": [], "synthesis": synthesis, "synthesis_label": word("discussion_synthesis")} if synthesis else {})}}))
    # Open ones first, this window's turn first among them (a low window keeps it when the others fold), then the ended ones;
    # each by when it opened.
    return [row for *_key, row in sorted(rows, key=lambda item: item[:3])]


def past_rows(views, now, tag_of, own=None, doer_of=None, own_repo=None):
    """What the MESSAGES popup lists as past (12-22), newest first: ``[(line, whole)]``, a discussion once and the requests
    that are none. ``whole`` is what the panel's own list opens (:func:`discussion_rows`, :func:`request_rows`); ``line`` is
    the little of it a row needs: a request's head, or a discussion's title, its other sessions, how and when it ended and,
    where somebody gave one, its conclusion."""
    from .session_line import when_text
    out = []
    for talk in discussion_rows(views, now, tag_of, own=own, past=True):
        others = [{key: end[key] for key in ("tag", "key")} for end in [talk["opener"], *talk["members"]] if not end.get("me")]
        said = next((line for line in talk["lines"] if not line.get("evidence")), None) if talk["concluded"] else None
        out.append(({"id": talk["id"], "talk": True, "at": talk["at"], "title": talk["title"], "who": others, "state": talk["ended"],
                     "when": when_text(talk["at"], now), "said": ("%s %s" % (said["label"], said["text"]))[:200] if said else ""}, talk))
    for row in request_rows(views, now, tag_of, doer_of, own_repo=own_repo, past=True):
        if not row.get("discussion"):
            out.append(({key: row[key] for key in ("id", "at", "way", "glyph", "who", "harness", "repo", "title", "status", "age", "kind",
                                                   "state", "side") if key in row}, row))
    return sorted(out, key=lambda item: -item[0]["at"])


def _git_part(part):
    return part[1] == "dim" and str(part[0]).startswith(" (")


def _head_and_git(values):
    """The folder group's parts up to its Git parentheses, and the parentheses' parts on."""
    from .session_line import line_segments
    parts = line_segments(values, 10000, complete=True, fields={"folder"})
    at = next((index for index, part in enumerate(parts) if _git_part(part)), len(parts))
    return parts[:at], parts[at:]


def session_head(values):
    """``[e9] hearting``: the session number and project (the panel's top row)."""
    return _head_and_git(values)[0]


def session_git(values):
    """``(main ↑2 🚧 3)``: the Git observation the panel paints on the row below, dim but
    ``↑N``/``↓N`` in Fleet's green and red (spec E9 rule 50)."""
    git = _head_and_git(values)[1]
    return [(str(text).lstrip() if not index else text, key) for index, (text, key) in enumerate(git)]


def session_git_side(values, columns=40):
    """``fix/fleet-opencode-d… ✓``: the ``GIT`` row's value beside the native area (spec E9
    rules 40 (b)-(e), 41 (b)): the branch cut at 20 cells (32 with 60 cells inside), then
    ``✓`` or ``↑N``/``↓N``, then the existing warning; all dim but ``↑N``/``↓N`` in Fleet's
    green and red (rule 50), no parentheses, and the worktree count on the ``REPO`` row. Empty
    when Git has nothing else to say."""
    from .session_line import _git_words, fresh_key, git_branch_cells
    if not session_git(values):
        return []
    if (values.get("git") or {}).get("repo") == 0:
        return [("no-git", "dim")]
    words = _git_words(values, branch_cells=git_branch_cells(int(columns) - 4))
    # One part per word, so the panel can shorten the branch and keep the status and warning whole.
    shown = [(part, key) for part, key in ((words["branch"], "dim"), *((word, fresh_key(word)) for word in words["fresh"]),
                                           (words["flag"], "dim")) if part]
    return [((" " if index else "") + part, key) for index, (part, key) in enumerate(shown)]


def session_repo_side(values):
    """``hearting``: the ``REPO`` row's name beside the native area (spec E9 rule 41 (a)), the
    repository row's own name and color without the trailing ``/``."""
    repo = [part for part in session_head(values) if part[1] != "tag"]
    if not repo:
        return []
    *head, (name, key) = repo
    return [*head, (name[:-1] if name.endswith("/") and len(name) > 1 else name, key)]


def session_worktrees(values):
    """``wt 12`` beside the repository name (spec E9 rules 37 (a), 41 (a)), dim: the Git row's own
    ``extra_worktrees``; nothing for none or an unknown count."""
    git = values.get("git") or {}
    count = git.get("extra_worktrees")
    return [("wt " + str(count), "dim")] if git and git.get("repo") != 0 and type(count) is int and count > 0 else []


def _memory_values(row, now=None):
    """``(text, age, type)`` of one saved memory row: its headline (else the start of its
    snippet), its age and its recorded type; no text for a row without either."""
    import datetime
    from .session_line import elapsed_text
    headline = sanitize_title(str(row.get("headline") or "")).strip()
    snippet = sanitize_title(str(row.get("snippet") or "")).strip()
    if not headline and snippet.startswith("superseded_by="):
        snippet = ""
    text = (headline or snippet)[:160]
    at = None
    try:
        saved = datetime.datetime.fromisoformat(str(row.get("ts") or ""))
        clock = now or (datetime.datetime.now(saved.tzinfo) if saved.tzinfo else datetime.datetime.now())
        if len(str(row["ts"])) == 10:   # the day alone (the store's): no hour is made up, and it lights no "new" dot
            days = max(0, (clock.date() - saved.date()).days)
            age = f"{days}d" if days else "<1d"
        else:
            age = elapsed_text(max(0.0, (clock - saved).total_seconds() / 60))
            at = saved.timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        age = ""
    return text, age, sanitize_title(str(row.get("type") or "")).strip()[:32], at


def session_memory(values, now=None):
    """``3m decision <headline>`` (spec E9 rule 37 (b)): this repo's newest saved memory row,
    its age and type dim and its headline (else the start of its snippet) in the body color.
    Nothing for no row; a body is never carried. (An earlier panel's MEM row reads this.)"""
    row = values.get("memory_latest")
    if not isinstance(row, dict):
        return []
    text, age, kind, _at = _memory_values(row, now)
    if not text:
        return []
    parts = []
    if age:
        parts.append((age + " ", "dim"))
    if kind:
        parts.append((kind + " ", "dim"))
    return parts + [(text, "loc_repo")]


# Spec E9 rule 46 (b): a memory type as its short word; another type stays as recorded.
MEMORY_KIND_WORDS = {"user-correction": "correction", "completion": "done"}


def memory_kind(kind):
    """``decision``, ``lesson``, ``correction`` (``user-correction``), ``done`` (``completion``);
    any other type as recorded, cut to twelve cells with ``…``."""
    word = MEMORY_KIND_WORDS.get(kind, kind)
    return word if len(word) <= 12 else word[:11] + "…"


# 11-27 (the person, on the MEM row: "그 앞의 종류가 중요한데 그거 에따라서 컬러를 부여해주고"; of the design's two, "세 무리"): the
# kind word's color says what that kind of record can be for a worker. ``work``: a preference carrying a ``unit:`` or ``field:`` label
# (the work-style records a worker's prompt is given by its labels); ``guide``: another type the worker bootstrap's own type fence
# takes (``mem_base.BOOTSTRAP_TYPE_FENCE``: read from that file and evaluated as it is, never copied); ``""``: every other type, and
# any type where the fence cannot be read. It is the kind's qualification, not whether a worker was given the record, as stored now.
MEMORY_LABEL_KINDS = ("unit:", "field:")
_MEM_BASE = Path(__file__).resolve().parents[1] / "memory" / "mem_base.py"


@functools.lru_cache(maxsize=1)
def _bootstrap_type_fence():
    """``mem_base.BOOTSTRAP_TYPE_FENCE`` as that file defines it (its literal, parsed, not imported), or None."""
    import ast
    try:
        tree = ast.parse(_MEM_BASE.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return None
    for node in tree.body:
        if (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "BOOTSTRAP_TYPE_FENCE" for t in node.targets)):
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                return None
            return value if isinstance(value, str) else None
    return None


@functools.lru_cache(maxsize=256)
def _bootstrap_type(kind):
    """True where the fence takes a record of type ``kind``, False where it does not, None where it cannot be asked."""
    import sqlite3
    fence = _bootstrap_type_fence()
    if not fence:
        return None
    try:
        con = sqlite3.connect(":memory:")
        try:
            return bool(con.execute("SELECT " + fence + " FROM (SELECT ? AS type) AS r", (kind,)).fetchone()[0])
        finally:
            con.close()
    except sqlite3.Error:
        return None


def memory_group(kind, topics=None):
    """``work``, ``guide`` or ``""`` for a record of type ``kind`` (as stored, uncut) whose capsule topics are ``topics``."""
    if not isinstance(kind, str) or not kind or not _bootstrap_type(kind):
        return ""
    labelled = isinstance(topics, (list, tuple)) and any(
        isinstance(topic, str) and topic.casefold().startswith(MEMORY_LABEL_KINDS) and topic.split(":", 1)[1].strip()
        for topic in topics)
    return "work" if labelled and "preference" in kind.casefold() else "guide"


# 11-15 (panel polish 5): the memory system's own tier and scope names, as its records carry them.
MEMORY_TIERS = ("durable", "working")
MEMORY_SCOPES = ("project", "global")
# 11-16 (panel polish 1116): the MEM section's records (the panel's `MEM_MAX`); 11-18 (the person: "MEM는 최대 최근 3개만 띄워도 되겠다"): the newest three.
# 12-02 (the records tab; the person: "기록에 MEM, Backlog 같은거는 좀 5줄 정도"): five.
MEMORY_ITEMS = 5
MEMORY_LIST = 90        # the MEM popup's list (12-22), read when it opens
# The words a kept decision is written with (``utilities/tidy_decisions.py`` ``decision_body``), whatever the screen's language.
DECISION_MARK, ANSWER_MARK = "[결정]", "고른 답:"


def _memory_marks(row, kind, topics):
    """What a record is, as both the panel's row and the popup's say it."""
    return {"kind": memory_kind(sanitize_title(str(kind or "")).strip()[:32]),
            "tier": row.get("tier") if row.get("tier") in MEMORY_TIERS else "",
            "scope": row.get("scope") if row.get("scope") in MEMORY_SCOPES else "",
            "group": memory_group(kind, topics), "day": str(row.get("ts") or "")[:10]}


def memory_list(rows):
    """The MEM popup's records (12-22), from ``memory.newest_records(…, whole=True)``: each with its ``lines``, the title first, then its
    body in its own line breaks. A decision that names what was chosen has its question as the title and the choice as ``answer``
    (``answer_at``: the line that says it). Another record's title is its stored headline; one that only repeats the body's start is
    not said twice, the body's own first line being the title then."""
    out = []
    for row in rows:
        lines = ["".join(ch for ch in line.expandtabs(4) if ch.isprintable()).rstrip() for line in str(row.get("body") or "").splitlines()]
        while lines and not lines[0]:
            lines.pop(0)
        while lines and not lines[-1]:
            lines.pop()
        headline = sanitize_title(str(row.get("headline") or "")).strip()
        at = next((n for n, line in enumerate(lines) if n and line.startswith(ANSWER_MARK)), None)
        if at is not None:
            lines[0] = lines[0].removeprefix(DECISION_MARK).strip()
        elif headline and not " ".join(" ".join(lines).split()).startswith(" ".join(headline.rstrip("…").split())):
            lines.insert(0, headline)
        if lines:
            out.append({"id": str(row.get("id") or ""), **_memory_marks(row, row.get("type"), row.get("topics")), "lines": lines,
                        **({"answer": lines[at][len(ANSWER_MARK):].strip(), "answer_at": at} if at is not None else {})})
    return out


def session_memory_items(values, now=None):
    """Spec E9 rule 46: the MEM section's records, ``MEMORY_ITEMS`` at most, newest first: each its short type
    word, its age and its headline (else the start of its snippet), and (11-15) its tier and scope
    as the record carries them (none where it carries neither name), its id and its day (12-22: the MEM popup
    opens on it). Nothing without a record or a text."""
    items = []
    for row in values.get("memory_recent") or ():
        if not isinstance(row, dict):
            continue
        text, age, _kind, at = _memory_values(row, now)
        if text:
            # 11-27: the shown record's stored type (whole) and topics where the read has them, else the journal row's type.
            record = row.get("record") if isinstance(row.get("record"), dict) else {}
            kind = record["type"] if isinstance(record.get("type"), str) and record["type"] else row.get("type")
            items.append({"id": str(row.get("headline_id") or row.get("id") or ""), "age": age, "text": text,
                          **_memory_marks(row, kind, record.get("topics")),
                          # 12-14: when the record was saved (epoch), for the records tab's
                          # new-memory dot; the displayed age above stays as it was.
                          "at": at})
        if len(items) >= MEMORY_ITEMS:
            break
    return items


def quota_windows_parts(values):
    """The reported windows, each ``(kind, parts)``: ``period`` for a window of time (the producer's ``quota_windows``:
    5h, 7d, a week, a month …), ``model`` for a model's own quota (``model_quotas``). 11-27 (review of #1911): the USAGE
    section takes the kind from here; the panel never guesses it from the label."""
    from .session_line import _remaining, _text
    out = []
    windows = [window for window in values.get("quota_windows") or () if _percent(window[1]) != "?"]
    if not windows and _percent(values.get("weekly_pct")) != "?":
        windows = [("7d", values["weekly_pct"], None)]
    for label, used, reset in windows:
        parts = [(_text(label) + " ", "dim"), (_percent(used), _level(used))]
        left = _remaining(reset)
        if left:
            parts.append(("(↻ " + left + ")", "dim"))
        out.append(("period", parts))
    for label, used in values.get("model_quotas") or ():
        if _percent(used) != "?":
            out.append(("model", [(_text(label) + " ", _model_key(label)), (_percent(used), _level(used))]))
    return out


def quota_row(values):
    """``5h 12%(↻ 2h) │ 7d 66%(↻ 5d)`` and per-model quotas; unreported values left out."""
    parts = []
    for _kind, window in quota_windows_parts(values):
        parts += ([(" │ ", "dim")] if parts else []) + window
    return parts


USAGE_HARNESSES = ("claude", "codex", "opencode")


def usage_rows(harness, values):
    """Spec E9 rule 59 (11-16): the USAGE section's rows, one per harness in Fleet's header order (Claude, Codex,
    OpenCode), each ``{"harness", "parts"}`` with the parts as the last row showed them (:func:`quota_row`).
    This session's own harness takes the values the panel observed (its native callback included); the others
    read the usage record Fleet already keeps (``usage_cache``): nothing is fetched here. A harness with no
    reported window has no parts (the panel draws ``?``)."""
    from .collectors import usage_cache
    from .native_display import quota_windows
    from .session_view import weekly_quota
    rows = []
    for name in USAGE_HARNESSES:
        if name == harness:
            source = values
        else:
            try:
                payload = dict((usage_cache.read(name).get("payload")) or {})
            except Exception:
                payload = {}
            source = {"quota_windows": quota_windows(payload), "weekly_pct": weekly_quota(payload),
                      "model_quotas": payload.get("rl_ms") or []}
        windows = quota_windows_parts(source)
        # (11-27: ``columns``, each window's kind in its order, for the shared columns; the parts are as they were.)
        rows.append({"harness": name, "parts": quota_row(source), "columns": [kind for kind, _parts in windows]})
    return rows


# 11-18 (the person: "패널 제일 하단에 RESOURCES도 띄우자. USAGE 위에 그리고 어떤 세션이 잡고 있는지만 추가로 표시하고"): a host sample older than this is
# not drawn (the producer takes a new one at most once a minute, and only while a side panel draws it: `human_wait_state.RESOURCE_SAMPLE_S`).
# 12-11 (the person: "resources도 떴다가 사라졌다가 그러네 애초에"): the bound is the producer's real cycle, not a 30-second pass's, and the
# age is counted at the producer's pass that carried the sample (the projection's `observed_at`; `session_shell` passes it as `now`), so
# the time the panel waits for the next write no longer counts: a projection is shown only while it is fresh anyway (180 s, or a late
# producer's 600 s). A sample is started at most once a minute, its round takes up to the collector's 40 s (`compute_hosts.COLLECT_TIMEOUT`)
# and it reaches the pass after it: at its pass it is at most 60 + 40 + one pass gap old. Measured under load (12-11, load 57–119, 30
# writes): a pass gap of 60 s at most (26–90 s on 12-11 morning), a pass's own run 13–59 s; so 160–190 s, and 300 leaves over 100 s. With
# 150 by the wall clock a panel lost its section for a while about every few minutes while Fleet was closed.
RESOURCES_MAX_AGE = 300.0
# The widths of the memory gauge a GPU's group may take (11-19): the panel picks one of these, 4 to 10 cells.
GAUGE_MIN, GAUGE_MAX = 4, 10


def resource_rows(value, now):
    """The RESOURCES section's hosts, one dict each, its values painted as ``(text, key)`` parts: the host, its CPU and memory
    use and one entry per GPU in its number's order (the percent, ``21/24G``, and the numbers of the sessions that hold it:
    none where it does not know them). A GPU a process runs on has its percent in its level's color; one nothing runs on is
    shown the same way with the sample's own values, all of it ``dim`` and with no session numbers (11-19, the person: "빈 GPU도
    일관성있게 표시해줘. 그냥 0% 0/48GB 이런식으로 해놔. 컬러만 좀 어둡게 하면 되잖아. 0%에"). Fleet's host sample as the shared
    producer kept it; nothing is read here. A sample older than ``RESOURCES_MAX_AGE`` gives no rows.

    11-19 (the person, on v4.59.6's panel: "가로로 길어지면 RESOURCE에 게이지도 넣어주면 좋고"): each GPU also carries its memory
    gauge drawn at every width the panel may give it (``gauge4`` … ``gauge10``, the keys the panel picks one of; it never draws a
    fill of its own). It is Fleet's VRAM gauge: the fill is ``_gauge_segs`` over the memory ratio and the fill's color
    ``_resource_level_key(ratio, True)``, so it reads the same as Fleet's ``VRAM ━━━━━─ 21/24GB``. A GPU nothing runs on has all of
    it ``dim``; an unknown memory is Fleet's unknown gauge (the empty track, ``dim``) at the same width."""
    if not _resources_fresh(value, now):
        return []
    from .render_gpu import _gauge_segs, _resource_level_key
    percent = lambda x: "%d%%" % round(x)  # noqa: E731

    def vram_gauge(used, total, busy, cells):
        ratio = 100.0 * used / total if used is not None and total else None
        key = _resource_level_key(ratio, True) if busy else "dim"
        (filled, _), (empty, _) = _gauge_segs(ratio, cells, track=cells)
        return [part for part in ((filled, key), (empty, "dim")) if part[0]]
    rows = []
    for host in value.get("hosts") or ():
        gpus = []
        for gpu in host["gpus"]:
            busy = bool(gpu["busy"])
            util, used, total = gpu["util"], gpu["used"], gpu["total"]
            row = {"label": [("GPU%d" % gpu["i"], "dim")]}
            if util is not None:
                # 11-18: the use is its number, in its level's color (the gauge, 11-19, is the memory's).
                row["pct"] = [(percent(util), _level(util) if busy else "dim")]
            for cells in range(GAUGE_MIN, GAUGE_MAX + 1):
                row["gauge%d" % cells] = vram_gauge(used, total, busy, cells)
            if used is not None and total:
                row["mem"] = [("%d/%dG" % (round(used), round(total)), "dim")]
            users = [("[" + str(tag).strip("[]") + "]", "loc_repo") for tag in gpu["users"]] if busy else []
            if users:
                row["users"] = [part for i, one in enumerate(users) for part in ((one,) if not i else ((" ", "dim"), one))]
            # 12-08 (the folded row, one group a GPU: ``resource_gpu_brief``): its number and, on a busy GPU, who holds it.
            row.update(resource_gpu_brief(gpu))
            gpus.append(row)
        row = {"host": [(host["name"], "loc_repo")], "gpus": gpus}
        stats = []
        for word, number in (("CPU", host.get("cpu")), ("MEM", host.get("mem"))):
            if number is not None:
                stats.append([(word + " ", "dim"), (percent(number), "loc_repo")])
        row["stats"] = stats
        row["brief"] = resource_brief(host, stats)
        note = resource_unread(host)
        if note:
            # 12-11 (the design: "GPU 값을 읽지 못한 호스트는 `?` 칸 대신 그 까닭 한 마디"): a host whose GPU values were not read has no GPU
            # groups of `?`; its one word why (and the sessions that hold its GPUs, where the sample knows them) stands in their place,
            # folded after its name and open on the row under it (`note`).
            row.update(gpus=[], note=note, brief=[note])
        rows.append(row)
    return rows


def _resources_fresh(value, now):
    """Whether the producer's ``resources`` view is a sample no older than ``RESOURCES_MAX_AGE``."""
    return isinstance(value, dict) and isinstance(value.get("observed_at"), (int, float)) and now - value["observed_at"] <= RESOURCES_MAX_AGE


def _holders(gpus):
    """The marks of the sessions that hold the busy GPUs among ``gpus`` (``[4f]``), each once in GPU order. A GPU whose holder is no
    session, or not known, adds none (12-11, the person: "[?] 대신 그냥 아무것도 띄우지마")."""
    marks = []
    for gpu in gpus:
        for tag in (gpu["users"] or ()) if gpu["busy"] else ():
            mark = "[" + str(tag).strip("[]") + "]"
            if mark not in marks:
                marks.append(mark)
    return marks


_UNREAD_WORDS = {"host": "resources_unreachable", "driver": "resources_unread_driver", "gpu": "resources_unread"}


def resource_unread(host):
    """12-11: a host whose GPU values the sample did not read (the producer's ``unread``: not reached, a driver that does not match its
    library, or not observed otherwise): its one word why, dim (``읽기 못 함(드라이버)``), then the sessions that hold its GPUs where the
    sample knows them. None for a host whose values were read."""
    word = _UNREAD_WORDS.get(host.get("unread"))
    if word is None:
        return None
    marks = _holders(host["gpus"])
    return [(ui_text("fleet.session_panel." + word), "dim")] + ([(" ", "dim"), ("".join(marks), "loc_repo")] if marks else [])


def resource_summary(value, now):
    """12-11 (the person: "resources도 떴다가 사라졌다가 그러네 애초에"; the design's "한 줄 요약은 끝까지 남김"): the one row RESOURCES keeps
    where the panel has no room for its hosts, after its name: ``GPU 3/10 쓰는 중`` (the GPUs a process runs on, of all the sample has on
    every host) and the sessions that hold them (``· [0f]``, each once, in host and GPU order). A GPU whose holder is no session, or not
    known, adds no mark and is not counted apart. No parts where the sample is too old or has no GPU."""
    if not _resources_fresh(value, now):
        return []
    gpus = [gpu for host in value.get("hosts") or () for gpu in host["gpus"]]
    if not gpus:
        return []
    marks = _holders(gpus)
    return ([("GPU ", "dim"), ("%d/%d" % (sum(1 for gpu in gpus if gpu["busy"]), len(gpus)), "loc_repo"),
             (" " + ui_text("fleet.session_panel.resources_in_use"), "dim")]
            + ([(" · ", "dim"), ("".join(marks), "loc_repo")] if marks else []))


def resource_brief(host, stats):
    """11-27 (the person: "RESOURCES는 기본값을 접은것으로 두고 그때는 서버별로 1줄로만 뜨는 형식으로"; of the design's two, "세션 먼저"): the host's
    folded row after its name, its fields in the order the panel lets them in from the first: ``GPU 2/4`` (the GPUs a process runs on, of
    all), the sessions that hold them (each once, in GPU order; none for a busy GPU whose holder is no session or not known, 12-11), ``max 92%`` (the highest
    use the sample observed; ``max ?`` where it observed none), then ``CPU`` and ``MEM`` as the host row has them. A host with no GPU has
    ``GPU 0/0`` and no use; no value is made up. (12-08: the panel draws a host with GPUs as one group a GPU, ``resource_gpu_brief``; this
    summary stands for a host with no GPU.)"""
    gpus = host["gpus"]
    fields = [[("GPU ", "dim"), ("%d/%d" % (sum(1 for gpu in gpus if gpu["busy"]), len(gpus)), "loc_repo")]]
    users = _holders(gpus)
    if users:
        fields.append([("".join(users), "loc_repo")])
    if gpus:
        known = [gpu["util"] for gpu in gpus if gpu["util"] is not None]
        fields.append([("max ", "dim"), ("%d%%" % round(max(known)), "loc_repo")] if known else [("max ?", "dim")])
    return fields + [list(stat) for stat in stats]


def resource_gpu_brief(gpu):
    """12-08 (the person: "그 resources 부분에 GPU 사용량을 좀 더 상세히 표시하도록 다시 고쳐줘."; of the design's three, "접힌 줄을 GPU마다로"): the
    two fields the folded row's group of a GPU has besides the use and the memory the open rows already carry: ``num``, the GPU's number
    (``dim``, as its open label), and on a busy GPU sessions hold ``held``, the sessions that hold it, each once, one part each (``[4f]``,
    ``[b2]``: the panel shows the first and how many more). A GPU nothing runs on, or one whose holder is no session or not known, has no
    ``held`` (12-11, the person: "[?] 대신 그냥 아무것도 띄우지마"; it was a dim ``[?]``). The panel lays the groups out and writes ``?`` where
    the use or the memory was not observed; no value is made up here."""
    out = {"num": [("%d" % gpu["i"], "dim")]}
    marks = _holders([gpu])
    if marks:
        out["held"] = [(mark, "loc_repo") for mark in marks]
    return out


# 12-18 (the person: "2개 이상이면 +N 식으로 띄우고, 최대 1시간으로 하고, 세션에 입력에 무관하게
# 두는게 어때? 그 대신 사용자가 직접 체크를 눌러서 닫을 수 있게"; then "체크가 아니라 x 표시를
# 하는게 맞을듯"): a finished route's result row stays until the person closes it with the row's
# ✕ button -- a passed result for at most RESULT_SECONDS (one hour), a result that did not pass
# until it is closed -- and the session's own human input never clears it. A result that did not
# pass takes Fleet's failure mark. The producer sends every finished route this rule keeps (the
# panel shows the newest two as rows and folds the rest into one `+N` button).
RESULT_SECONDS = 3600
PASSED = re.compile(r"(?i)pass(ed)?|success(ful)?|succeeded|ok|done|complete(d)?")
# The closed-results record's bound: entries past their result's hour go first, then the oldest
# beyond this many stay gone by the cap alone (the record never grows without bound).
RESULT_DISMISSED_MAX = 1000


def _passed(outcome):
    return PASSED.fullmatch((outcome or "").strip()) is not None


def result_kept(state, outcome, result_at, now, dismissed=False):
    """Whether a finished route's result row stands at ``now``: not dismissed, and -- for a result
    that passed -- ended within ``RESULT_SECONDS``; any other result stands until dismissed. The
    person's input in the session plays no part. With no clock (``now`` is None) a result stands,
    as it did before the rule had a clock to read."""
    if dismissed or state != "done" or not outcome:
        return False
    if _passed(outcome):
        return now is None or (type(result_at) in (int, float) and 0 <= now - result_at <= RESULT_SECONDS)
    return True


def _dismissed_path(environ=None):
    """The panel's closed-results record: the hearting state folder (not a config file), so a
    result closed in the panel stays closed when the panel reopens or the machine restarts."""
    env = os.environ if environ is None else environ
    xdg = env.get("XDG_STATE_HOME") or str(Path(env.get("HOME") or Path.home()) / ".local" / "state")
    return Path(xdg) / "hearting" / "panel-results-dismissed.json"


def _dismissed_shape(value):
    if not isinstance(value, dict):
        return {}
    out = {}
    for rid, entry in value.items():
        if not isinstance(rid, str) or not rid or len(rid) > 128 or not isinstance(entry, dict):
            continue
        out[rid] = {"at": entry.get("at") if type(entry.get("at")) in (int, float) else 0,
                    "result_at": entry.get("result_at") if type(entry.get("result_at")) in (int, float) else None,
                    "passed": entry.get("passed") is True}
    return out


def dismissed_results(environ=None):
    """The closed-results record as ``{route id: {at, result_at, passed}}``; {} when there is none
    or it cannot be read (a result then stands by the retention rule alone)."""
    try:
        return _dismissed_shape(json.loads(_dismissed_path(environ).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def dismiss_results(rows, now=None, environ=None):
    """Record the results the person closed (each ``{id, result_at, passed}``) and prune the
    record: a passed entry whose hour has passed goes (its result has left by the rule anyway),
    then the oldest entries beyond ``RESULT_DISMISSED_MAX``. Returns the record as written."""
    import time
    now = time.time() if now is None else now
    stored = dismissed_results(environ)
    for row in rows if isinstance(rows, (list, tuple)) else ():
        if not isinstance(row, dict):
            continue
        rid = row.get("id")
        if not isinstance(rid, str) or not rid or len(rid) > 128:
            continue
        stored[rid] = {"at": now,
                       "result_at": row.get("result_at") if type(row.get("result_at")) in (int, float) else None,
                       "passed": row.get("passed") is True}
    stored = {rid: entry for rid, entry in stored.items()
              if not (entry["passed"] and entry["result_at"] is not None and now - entry["result_at"] > RESULT_SECONDS)}
    if len(stored) > RESULT_DISMISSED_MAX:
        keep = sorted(stored, key=lambda rid: stored[rid]["at"], reverse=True)[:RESULT_DISMISSED_MAX]
        stored = {rid: stored[rid] for rid in keep}
    path = _dismissed_path(environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(stored, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    return stored


def route_bands(items):
    """Fleet's leg band for a route (``live._panel_bands``), as the first screen of its page draws it: text only, bounded.
    A value not of its own shape (a text that is not a string, a line or a title that is not a list, a count that is not a
    whole number) is left out, never written as text; a list of more legs than the producer carries is no band."""
    def text(value, limit):
        return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", value)[:limit] if isinstance(value, str) else ""

    # (a piece keeps its own spaces, which the band's lines lay their words by: only control characters go)
    def pieces(parts, limit):
        return [[text(part[0], 80), part[1][:24] if isinstance(part[1], str) else ""]
                for part in (parts if isinstance(parts, (list, tuple)) else ())
                if isinstance(part, (list, tuple)) and len(part) >= 2 and isinstance(part[0], str)][:limit]

    def count(value):
        return type(value) is int and 0 <= value <= 10 ** 6

    rows = [item for item in (items if isinstance(items, list) else ()) if isinstance(item, dict)]
    if len(rows) > 6:
        return []
    bands = []
    for item in rows:
        lines = item.get("lines") if isinstance(item.get("lines"), (list, tuple)) else ()
        band = {"n": text(item.get("n"), 64), "st": text(item.get("st"), 16),
                "verdict": text(item.get("verdict"), 16), "kind": text(item.get("kind"), 8),
                "lines": [pieces(line, 8) for line in lines[:2] if isinstance(line, (list, tuple))],
                "title": pieces(item.get("title"), 10)}
        stage = item.get("stage")
        if (isinstance(stage, dict) and isinstance(stage.get("n"), str) and all(count(stage.get(key)) for key in ("at", "done", "of"))
                and 0 < stage["of"] and stage["done"] <= stage["of"] and stage["at"] < stage["of"]):
            band["stage"] = {"n": text(stage["n"], 64), "st": text(stage.get("st"), 16), "at": stage["at"], "done": stage["done"],
                             "of": stage["of"], **({"box": stage["box"]} if count(stage.get("box")) else {})}
        bands.append(band)
    return bands


def shell_rows(raw, now=None):
    """12-08 (the person: "그 세션이 돌리는 쉘이나 명령들이 패널에 떴으면", then "작업 탭에 SHELL 상자"): the work tab's SHELL box rows
    from the producer's ``session_shells`` (running first, a finished one for Fleet's 15 minutes). Its mark (``⠋`` running, ``✓`` exit
    0, ``✕ <code>`` (``✕`` without one), ``◌`` unknown), its name (the description, else the redacted command, else the Codex cell),
    its time (elapsed, or how long it took), the output's last lines and the popup's command, start time and output file.
    12-09 (the person: "실제 쉘파일 명령어나 종류 같은 것들도 함께 표시해서 두줄 정도가 뜨게끔 해줘."): its second row's values, the kind
    (``background``, ``Bash``, ``exec_command``, ``write_stdin``, ``exec``, ``shell``, worded; none where the producer did not tell it)
    and, where the name is the description, the redacted command (``detail``); a name that is the command already is not repeated."""
    import time
    from .session_line import elapsed_text, when_text
    now = time.time() if now is None else now
    clean = lambda value: sanitize_title(str(value))[:320] if isinstance(value, str) else ""
    kinds = ("background", "bash", "exec_command", "write_stdin", "exec", "shell")
    rows = []
    for job in raw if isinstance(raw, list) else ():
        if not isinstance(job, dict) or job.get("state") not in ("running", "done", "unknown"):
            continue
        code, started = job.get("exit") if type(job.get("exit")) is int else None, job.get("started_at")
        mark, key = {"running": ("⠋", "g_work"), "unknown": ("◌", "dim")}.get(job["state"]) or (
            ("✕" + (" %d" % code if code else ""), "g_dead") if job.get("failed") is True or code else ("✓", "lvl_g"))
        seconds = (job.get("elapsed_s") if job["state"] == "done" else
                   int(now - started) if type(started) in (int, float) and started <= now else None)
        cell, described = clean(job.get("cell")), clean(job.get("description"))
        rows.append({"state": job["state"], "mark": mark, "mark_key": key,
                     "name": described or clean(job.get("command"))
                     or ui_text("fleet.session_panel.shell_cell") + (" " + cell if cell else ""),
                     "kind": ui_text("fleet.session_panel.shell_kind_" + job["kind"]) if job.get("kind") in kinds else "",
                     "detail": clean(job.get("command")) if described else "",
                     "time": ("%ds" % seconds if seconds < 60 else elapsed_text(seconds // 60))
                     if type(seconds) is int and seconds >= 0 else "",
                     "command": clean(job.get("command")), "started": when_text(started, now), "output": clean(job.get("output")),
                     "lines": [clean(line) for line in job.get("tail") or () if clean(line).strip()][-3:]})
    return rows


def scheduled_rows(raw, now=None):
    """12-14 (the person's 12-11 ask): the work tab's SCHEDULED box rows from the producer's
    ``session_scheduled``: its mark (``◷`` scheduled, ``✓`` ran, ``✕`` failed, ``◌``
    cancelled-suspected or unknown), the ``[tag]·`` prefix when the reservation named its
    session, its elapse time and the state word; the popup's source and evidence lines."""
    import time
    from .session_line import when_text
    now = time.time() if now is None else now
    clean = lambda value: sanitize_title(str(value))[:320] if isinstance(value, str) else ""
    words = {"scheduled": "sched_scheduled", "ran": "sched_ran", "failed": "sched_failed",
             "cancelled": "sched_cancelled", "unknown": "sched_unknown"}
    rows = []
    for row in raw if isinstance(raw, list) else ():
        if not isinstance(row, dict) or row.get("state") not in words:
            continue
        mark, key = {"scheduled": ("◷", "dim"), "ran": ("✓", "lvl_g"),
                     "failed": ("✕", "g_dead")}.get(row["state"], ("◌", "dim"))
        tag, name = clean(row.get("tag")), clean(row.get("name"))
        at = row.get("at")
        rows.append({"state": row["state"], "mark": mark, "mark_key": key,
                     "name": f"[{tag}]·{name}" if tag and name else name,
                     "when": when_text(at, now) if type(at) in (int, float) else "",
                     "word": ui_text("fleet.session_panel." + words[row["state"]]),
                     "source": clean(row.get("source")), "evidence": clean(row.get("evidence")),
                     "at": at if type(at) in (int, float) else None})
    return rows


def _retry_label(value, now=None):
    """A resume-later route's wake time as the panel row reads it (``04:00``), or ""."""
    if type(value) not in (int, float) or value <= 0:
        return ""
    import time
    from .session_line import when_text
    return when_text(value, time.time() if now is None else now)


_DIRECTION_BOXES = 3


def _direction_entries(raw, routes, since, now):
    """Every direction-check box this session's route records carry, in the order they stand (the open ones first,
    then the ended ones from the newest); :func:`direction_rows` takes the first of them."""
    from .explorer.live import _short_capability
    from .palette import route_form
    word = lambda key, **fields: ui_text("fleet.session_panel." + key, **fields)  # noqa: E731
    clean = lambda value: sanitize_title(str(value or ""))[:320]
    shown = {route["id"]: route for route in routes if route.get("id")}
    closed = dismissed_results() if now is not None else {}
    found = []
    for row in raw if isinstance(raw, list) else ():
        facts = row.get("direction") if isinstance(row, dict) else None
        if not isinstance(facts, dict) or facts.get("state") not in ("open", "done"):
            continue
        rid, route = clean(row.get("id")), shown.get(clean(row.get("id")))
        if rid in closed:
            continue                    # the person closed this route's result (12-18): its box goes with it
        done = facts["state"] == "done"
        at = row.get("result_at") if type(row.get("result_at")) in (int, float) else None
        if row.get("direction_only") is True:
            # 12-18: an ended direction check whose route is gone follows the results' rule (one
            # hour from when the check ended), whatever the person's input since.
            if not done or (now is not None and (at is None or not 0 <= now - at <= RESULT_SECONDS)):
                continue
        elif route is None or route.get("kind") == "dead" or (not done and route.get("state") == "done"):
            continue
        entry = {"id": rid, "kind": "direction", "done": done, "mark": "✓" if done else "⇄",
                 "title": clean(row.get("title")) or word("direction_untitled"),
                 "note": word("discussion_done") if done else ""}
        lines = []
        if not done:
            count = facts.get("questions")
            entry["need"] = word("direction_need")
            entry["meta"] = {"text": word("direction_meta", n=count if type(count) is int and count >= 0 else "?"),
                             "elapsed": clean((route or {}).get("elapsed"))[:16]}
            entry["ask"] = {"label": word("direction_need_line"), "text": clean(facts.get("ask"))}
        else:
            # (an option named only "no" was chosen: said as 제안 거절, the supervisor's rule 라; `frame_discussion._conclusion`)
            result = word("direction_declined") if facts.get("declined") is True else clean(facts.get("result"))
            if result:
                lines.append({"field": "result", "label": word("discussion_result"), "text": result})
            decided = facts.get("decided")
            lines.append({"field": "decided", "label": word("direction_decided", n=decided if type(decided) is int else "?"),
                          "text": word("direction_on_behalf") if facts.get("on_behalf") is True else ""})
            if clean(facts.get("remaining")):
                lines.append({"field": "remaining", "label": word("direction_remaining"), "text": clean(facts["remaining"])})
            upcoming = facts.get("next") if isinstance(facts.get("next"), dict) else {}
            if clean(upcoming.get("route_id")):
                kind = _short_capability(clean(upcoming.get("capability"))) or "·"
                form = route_form(upcoming.get("capability"), upcoming.get("shape"), upcoming.get("field"))
                inner = "·".join(part for part in (form, clean(upcoming.get("intensity"))) if part)
                # `open`: the ROUTE popup opens that work (Fleet knows it for this session, or its row stands here).
                lines.append({"field": "next", "label": word("direction_next"), "route": clean(upcoming["route_id"]),
                              "open": upcoming.get("open") is True or clean(upcoming["route_id"]) in shown,
                              "text": kind + ("(" + inner + ")" if inner else "")})
        entry["lines"] = lines
        try:
            json.dumps(entry, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            continue                # a string the projection could not write: this box only, the route line stays
        found.append((done, -(at or 0), entry))
    return [entry for _done, _at, entry in sorted(found, key=lambda item: item[:2])]


def direction_rows(raw, routes, since, now):
    """The work tab's direction-check boxes (12-16): one dict a framed route whose record carries ``direction``
    (``frame_discussion.facts``), worded for the panel; :func:`presentation` hands it as ``directions``, at most
    three, and ``directions_open`` counts every open one (the tab row's `⇄N`, whatever the boxes shown).

    While the check is open its route row must still stand (the box takes that row's place). Once it ended the box
    follows the route results' rule (a passed result's ``RESULT_SECONDS``, any other until the person closes it,
    the session's input never clearing it; 12-18); a route still settling keeps it, a stopped one keeps its own
    route line. ``routes`` are the rows already shown."""
    return _direction_entries(raw, routes, since, now)[:_DIRECTION_BOXES]


def presentation(values, view, harness, sid, columns, *, native_owned=(), display=None, now=None):
    """``now`` (the clock) lets a passed finished route's result leave the ROUTE box after its
    hour; a result that did not pass stands until the person closes it, and the session's human
    input (``display``) never clears one (12-18)."""
    key = harness + "\0" + sid
    raw = (view.get("route_panels") or {}).get(key)
    routes = []
    for row in raw if isinstance(raw, list) else ():
        if not isinstance(row, dict) or row.get("direction_only") is True:     # its box only (``direction_rows``)
            continue
        clean = lambda value: sanitize_title(str(value or ""))[:320]
        stages = []
        for node in (row.get("stages") or ())[:16]:
            if isinstance(node, dict):
                stage = {"name": clean(node.get("name")), "state": state_label(node.get("st")),
                         "current": node.get("st") in {"active", "running", "working"},
                         "mark": stage_mark(node.get("st")),
                         # 11-16 (spec E9 rule 43): the name's color is Fleet's (`route_stage_key`), by its place in the route.
                         "key": route_stage_key(len(stages), node.get("st"))}
                stage.update(stage_doer(node))
                stages.append(stage)
        worker = row.get("worker") or []
        reason = "".join(str(part[0]) for part in worker if isinstance(part, (list, tuple)) and part)
        # The route's depth-1 owner, as Fleet's route row reads it. A one-shot owner runs its
        # node itself, so its body line already says ``owner …`` and no second line repeats it.
        owner = clean(row.get("owner"))
        owner_text = "owner · " + owner if owner else ""
        runs_itself = bool(worker) and isinstance(worker[0], (list, tuple)) and worker[0][:1] == ["owner"]
        visibility = row.get("visibility") if isinstance(row.get("visibility"), dict) else {}
        routes.append({**route_row(row, cells=route_gauge_cells(columns)), "id": clean(row.get("id")), "title": clean(row.get("title")),
                       "state": clean(row.get("state")), "state_label": state_label(row.get("state")), "stage": clean(row.get("worker_stage")),
                       "stages": stages, "stage_more": row.get("stage_more", 0), "bands": route_bands(row.get("bands")),
                       # (the label whole, as Fleet's head writes it: its rule cuts it; the producer's is its bounded `repo` and `/`)
                       "head_repo": sanitize_title(row.get("head_repo"))[:330], "session_tag": sanitize_title(row.get("session_tag"))[:16],
                       "visibility": route_evidence(visibility, unit=str(row.get("capability") or "") == "unit"),
                       "reason": clean(reason), "outcome": clean(row.get("outcome")),
                       "owner": owner_text, "owner_line": "" if runs_itself else owner_text,
                       # Spec E9 rule 24: the route's kind (its sealed topology) and, when a
                       # stage worker leads the row, the owner's own model for its third row.
                       # A direct route (the session does the work itself) is drawn with the shape word
                       # in the person's language; the other shapes keep their own words.
                       "shape": (ui_text("fleet.session_panel.shape_direct") if row.get("shape") == "direct"
                                 else clean(row.get("shape"))[:32]), "owner_model": clean(row.get("owner_model"))[:64],
                       "doer_worker": row.get("doer_worker") is True,
                       # The caller's shared route projection supplies the dispatch rows.
                       "zone": "direct" if row.get("shape") == "direct" else "dispatch",
                       **route_kind(row), **route_workers(row),
                       "result_at": row.get("result_at") if type(row.get("result_at")) in (int, float) else None,
                        # A resume-later route's wake time rides the ROUTE row (12-14); a
                        # record that carries none leaves the row unchanged.
                        "retry_at": _retry_label(row.get("retry_at"), now)})
    # 12-18: a finished result stands by ``result_kept`` alone -- a passed one for an hour, any
    # other until the person closes it -- and never for the session's human input; a result the
    # person closed (``dismissed_results``) never stands again.
    finished = [route for route in routes if route["state"] == "done" and route["outcome"]]
    if now is not None:
        closed = dismissed_results()
        kept = {id(route) for route in finished}
        routes = [route for route in routes if id(route) not in kept
                  or result_kept(route["state"], route["outcome"], route["result_at"], now,
                                 route["id"] in closed)]
        finished = [route for route in routes if route["state"] == "done" and route["outcome"]]
    # The current routes first, the finished results after them (the panel counts the current
    # ones by that prefix: `route_count` below), whatever order the producer sent.
    routes.sort(key=lambda route: route["state"] == "done" and bool(route["outcome"]))
    directions = _direction_entries(raw, routes, 0, now)
    for route in routes:
        if route["state"] == "done" and route["outcome"]:
            passed = _passed(route["outcome"])
            route["passed"] = passed
            route["outcome_key"] = "lvl_g" if passed else "g_dead"
            if not passed and route.get("kind") == "done":
                from .session_line import route_glyph
                route["glyph"], route["glyph_key"] = route_glyph("dead")
    model = values.get("model")
    model_line = [(_clean_model(model) or ui_text("fleet.session_panel.checking"), _model_key(model, harness=harness))]
    effort = _effort_text(values.get("effort"))
    model_line += [(" · " + (effort or "?"), _eff_key(values.get("effort"), False) if effort else "dim")]
    labels = {name: ui_text("fleet.session_panel." + name) for name in (
        *("gear_" + key for key in (
            "allocation allocation_exponent allocation_gate allocation_owner_pref allocation_policy "
            "allocation_pref_weight allocation_share_claude allocation_share_codex allocation_share_opencode "
            "allocation_strategy allocation_window allocation_worker_pref appearance attempts "
            "back choose cols context_window effort empty find follow hours interval_hint keys loading "
            "minutes model none panel people pick_hint placement "
            "policy_absent policy_count policy_edit policy_hint policy_keys policy_result policy_summary "
            "policy_title policy_translating preview preview_all preview_hide scenes_keys "
            "profiles restore rows save save_failed "
            "saved saving search_hint seconds steward_interval steward_max title tokens unread unsaved "
            "window_group "
            # 12-22: the settings window's harness connections (the words the command has too follow below).
            "connect_adjust connect_login_first connection files_in_place harness_off in_terminal usage "
            "why_absent why_files why_login why_unknown "
        ).split()),
        "settings", "settings_title", "checking", "work", "no_work", "routes",
        "results", "details", "back", "apply", "cancel", "defaults", "layout", "width",
        "narrow", "auxiliary", "height", "side", "bottom", "compact", "summary",
        "detail", "working", "answer", "ready", "unknown", "saved", "save_failed",
        "position", "position_right", "position_left", "theme", "theme_terminal", "theme_light",
        "theme_mono", "shade", "shade_none", "shade_light", "shade_medium",
        # 11-15: the table popups' keys (the question popup's are the editor's own).
        "popup_keys", "popup_unfold", "popup_fold", "popup_route", "popup_route_page",
        # A route's work basis, opened from its page.
        "popup_basis", "popup_basis_open",
        # 11-17: the NOW popup's keys.
        "popup_now", "popup_now_page", "popup_discussion",
        # 11-21: the status popup's keys on its list screen (the document read whole has the keys every popup has).
        "popup_status",
        # 11-26: the BACKLOG board's keys (scheme A: k/a/d group, t state, / find, Home/End); 11-29 adds o (topic).
        "popup_backlog",
        # 12-22: the MESSAGES popup's list: its groups, a request's state as this session reads it, whose the latest answer is, and the
        # labels its `details` rows carry (the popup tells the rows apart by them).
        *("requests_" + name for name in ("answer", "wait", "done", "messages", "past", "past_days", "past_talks")),
        *("request_row_" + name for name in ("open", "partial", "answered", "replied", "mine", "theirs")),
        *("request_label_" + name for name in ("revision", "delivery", "work", "last", "reports")),
        # 12-22: the MEM popup's list: its days, whose a global record is, what a decision chose.
        *("mem_" + name for name in ("today", "yesterday", "global", "answer")),
        # 11-15 (panel polish 1): the action under a question to answer here.
        "answer_action",
        # 11-17 (route row 5): a frame route whose two legs are done waits for the person's direction.
        "direction_wait",
        # 12-02: the tab row's names (the panel draws `작업 │ 소통 │ 기록` when a backend sends none).
        "tab_work", "tab_requests", "tab_records",
        # 12-24: the work tab's headings (what is under no goal, 12-26 the windows that launched work for one in the last day; 12-27 the SAID popup).
        "goal_none", "goal_running", "goal_worked", "goal_worked_short", "said_title", "said_answer",
        # 12-29: where a goal nobody works on stands, and the one row that counts them.
        "goal_stalled", "goal_resting", "goal_achieved", "goal_stopped", "goal_folded",
        # 12-07: the steward popup's keys, lines and reasons (its title and buttons are fixed words, as a section's name).
        "popup_steward", "steward_none", "steward_turn_on", "steward_saving", "steward_turning_off", "steward_failed",
        *("steward_" + why for why in ("limited", "target_gone", "not_on", "not_watched", "not_released", "not_off",
                                       "action_pending", "action_unavailable", "notice_waiting", "notice_failed")),
        # 12-09: what a SAVE or TURN OFF came to, under the popup's buttons (sian SIAN-STEWARD-PANEL-RESULT-1209).
        *("steward_" + what for what in ("taken_from", "kept_by", "took", "let_go", "rewatched", "clear_pending", "handed_over_to",
                                         "limited_by", "on", "off", "off_count", "unchanged", "current_session_unverified",
                                         "result_unread")),
        # 12-08: the memo board popup's keys and what its edit came to.
        "popup_board", *("board_" + what for what in ("told", "no_steward", "notice_failed", "same", "changed", "failed", "unread", "blank", "quick",
                                         "editor_failed",
                                         # 12-09 (part 2): a save another write held off, and one that could not be written.
                                         "busy", "unwritten",
                                         # 12-09: the records tab's word on a board that runs over.
                                         "over",
                                         # 12-10 (part 3): the count by the popup's input line (`32/60칸`).
                                         "cells")))}
    # 12-10 (the memo board's line keys, part 3): the keys while its input line stands (`Enter 넣기 · Esc 그만 · … · 60칸까지`).
    from .session_board import LINE_CELLS
    labels["popup_board_line"] = ui_text("fleet.session_panel.popup_board_line", cells=LINE_CELLS)
    # 12-22: the settings window's harness rows say what `hearting connect` says, in its own lines.
    labels.update({"connect_" + key.rpartition(".")[2]: ui_text("connect." + key) for key in (
        "on", "off", "absent", "files", "head.harness", "head.installed", "head.signed_in", "head.connected")})
    # Fixed words are English in every language (spec rule 3).
    # 12-18: the folded finished-results button's words (templates: the panel owns the counts).
    labels["results_more"] = ui_text("fleet.session_panel.results_more")
    labels["results_failed"] = ui_text("fleet.session_panel.results_failed")
    labels["popup_results"] = ui_text("fleet.session_panel.popup_results")
    labels["popup_results_keys"] = ui_text("fleet.session_panel.popup_results_keys")
    labels.update(settings="Settings", routes="route", context="context", route_line="route line", worker_box="worker box",
                  rule_motion="rule motion",
                  # The panel ⚙ allocation strategy values, short enough for its narrow rows.
                  **{"capacity-aware": "capacity", "least-recent-attempts": "least-recent"})
    from .session_line import effort_label, gauge_parts, answer_wait_word
    selected = [(_clean_model(model) or ui_text("fleet.session_panel.checking"), _model_key(model, harness=harness))]
    if effort_label(values.get("effort")):
        selected += [(" ", "dim"), (effort_label(values.get("effort")), _eff_key(values.get("effort"), False))]
    gauge = gauge_parts(values.get("ctx_pct"))
    count = values.get("answer_wait")
    # The producer's count is the session's whole current-route count; the kept
    # current rows (the recent finished ones follow them) are counted apart from it.
    current, total = len(routes) - len(finished), None
    from .session_line import ROUTE_LABEL
    match = ROUTE_LABEL.match(values.get("route_label") or "")
    if match:
        total = int(match.group(1))
    mcp = values.get("mcp")
    # OpenCode's hidden native sidebar listed these servers; keep the count.
    mcp_parts = ([("MCP ", "dim"), (f"{mcp.get('connected', 0)}/{mcp['total']}",
                                    "lvl_r" if mcp.get("failed") else "lvl_g")]
                 if isinstance(mcp, dict) and mcp.get("total") else [])
    # Spec E9 rule 29: Fleet's session-row head (number, harness, steward mark) goes to the
    # top border; the repository row keeps the project alone (`hearting/`).
    head = session_head(values)
    tag = sanitize_title(str(values.get("tag") or "")).strip()
    return {"head": head, "repo": [part for part in head if part[1] != "tag"],
            "tag": tag if re.fullmatch(r"\[[^\]?]{1,16}\]", tag) else "",
            "steward": values.get("steward") is True,
            "now": sanitize_title(str(values.get("now") or ""))[:320],
            "git": session_git(values), "git_side": session_git_side(values, columns), "worktrees": session_worktrees(values),
            "repo_side": session_repo_side(values),
            "memory": session_memory(values), "memory_items": session_memory_items(values), "selected": selected,
            "context": [("context ", "dim"), *gauge] if gauge else [],
            # Spec E9 rule 42 (b): beside the native area the reading stands without the word (the folded strip's `CTX`).
            "context_side": gauge,
            # 11-27: the open side panel ends the MODEL row with the gauge and percent; short of cells the gauge shortens
            # (ten cells down to five, each at Fleet's fill and level) before the percent stands alone.
            "context_gauges": [gauge_parts(values.get("ctx_pct"), cells=cells) for cells in range(10, 4, -1)] if gauge else [],
            "wait": answer_wait_word() + " " + (str(count) if count is not None else "?")
                    if count is None or type(count) is int and count > 0 else "",
            # A wait this panel cannot answer: one line saying where it is answered (11-14),
            # never counted with the answer wait.
            "wait_guide": sanitize_title(str(values.get("wait_guide") or ""))[:120],
            "session_title": sanitize_title(str(values.get("title") or ""))[:320],
            "jobs": [(">_", "lvl_g"), (" running: ", "dim"), (sanitize_title(str(values["jobs"]))[:200], "loc_repo")]
                    if values.get("jobs") else [],
            "quota": quota_row(values), "route_count": current, "route_total": total, "mcp": mcp_parts,
            # 11-16 (spec E9 rule 60): OpenCode's cost, once at the bottom of its own screen, stands beside the
            # context in this window's panel only (the value comes from the session record Fleet already reads).
            "cost": [("$%.2f" % values["cost"], "loc_repo")]
                    if values.get("harness") == "opencode" and type(values.get("cost")) in (int, float) and values["cost"] > 0 else [],
            "model": model_line, "model_value": model, "effort_value": values.get("effort"),
            "warning": ui_text("fleet.context.compaction_imminent") if compaction_imminent(values.get("compaction_pressure")) else "",
            "routes": routes, "routes_known": raw is not None,
            # 12-16: the direction checks of this session's framed routes, one box each at the top of the work tab.
            "directions": directions[:_DIRECTION_BOXES],
            "directions_open": sum(1 for entry in directions if entry["done"] is not True),
            "shells": shell_rows((view.get("session_shells") or {}).get(key), now),
            "scheduled": scheduled_rows((view.get("session_scheduled") or {}).get(key), now),
            "route_label": route_text(values.get("route_label") or ""),
            "title": routes[0]["title"] if routes else "", "labels": labels,
            "summary": compact_status(values, columns, native_owned),
            "session": session_status(values, max(20, columns - 4)),
            "brief": session_brief(values),
            "status": status_lines(values, max(20, columns - 4), wrap_long=True)}


def steward_choices(harness, sid, sessions=None):
    """The steward popup's list (12-07, panel supervision piece D): this repository's open sessions but this one (a linked
    worktree is the same repository) and every target this session holds wherever its folder is registered now (plan
    scene 6), a held one checked. Fleet's number is for the eye; a row is its harness and session id. ``sessions`` (a list)
    gets the screen's rows read here: a SAVE's takeover reads them again (12-08)."""
    from .collectors import herdr, steward
    from .session_tags import assigned_tag
    me, rows = (harness, sid), steward._projection_sessions()
    if sessions is not None:
        sessions.extend(rows)
    repository = steward.repository_for_session(harness, sid, sessions=rows)
    agents, seen = herdr.list_agents(), steward.end_observation()
    evidence = getattr(steward._peer_message_module(), "steward_evidence_targets", None)
    targets = steward.role_targets(harness, sid, sessions=rows, include_native=True)
    held = {(str(target.get("harness") or "").lower(), target.get("session_id")) for target in targets if target.get("session_id")}
    # An entry a person's /clear left on an old ID is the row it names now (`named_rows`): one checked row, never two.
    held |= steward.named_rows(evidence(steward.read_markers().get(me)) if evidence else (), rows, held)
    live = {(row.harness, row.session_id) for row in rows if row.session_id and repository
            and steward._repository_key(row.cwd) == repository
            and steward.session_liveness(row.harness, row.session_id, agents=agents, observation=seen) != "ended"}
    keys = sorted((key for key in (live | held) - {me} if key[0] in ("claude", "codex", "opencode")),
                  key=lambda key: (str(assigned_tag(*key) or "~"), key))
    return {"steward": bool(steward.role_flag(harness, sid, sessions=rows, _targets=targets)),
            "rows": [{"harness": h, "sid": s, "tag": assigned_tag(h, s), "held": (h, s) in held} for h, s in keys]}


def board_stewards(cwd):
    """The project's steward (flag) sessions, ``[(harness, sid)]``: the open sessions of the repository of ``cwd`` (a linked worktree
    is the same repository) that hold the steward role as Fleet flags it. The memo board tells them the person's edit (12-08)."""
    from .collectors import herdr, steward
    rows, repository = steward._projection_sessions(), steward._repository_key(cwd)
    agents, seen, markers, out = herdr.list_agents(), steward.end_observation(), steward.read_markers(), []
    for row in rows:
        key = (str(row.harness or "").lower(), row.session_id)
        if (repository and row.session_id and key[0] in ("claude", "codex", "opencode") and key not in out
                and steward._repository_key(row.cwd) == repository and steward.role_flag(*key, markers=markers, sessions=rows)
                and steward.session_liveness(*key, agents=agents, observation=seen) != "ended"):
            out.append(key)
    return out
