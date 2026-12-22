"""Read what one worker is doing: the rows of its own record in a window under its route row.

The record is opened, cut and masked by the shared ``utilities/attempt_view.py`` through
``output.OutputReader``; this module turns those lines into one step a row (the task, a tool and what
it acts on, the worker's words) and draws them. The window is bound to the attempt it was opened on.
It sends nothing, and it is read only while it is open.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache
import os
import re
import shlex
import time

from ..config import ui_text
from .grid import cell_width, clip_cells
from .output import _EXIT, _STRIP, _without

HEAD_ROWS = 4                      # rows of a step's output Enter opens; ``f`` opens all of it
BODY_CHARS = 256 * 1024            # a longer body is cut there, and says so
MARK_W = 5
STEPS = 20                         # an opened window, and each look further back, brings about this many steps
READS = 16                         # and stops after this many bounded reads (long outputs hold few steps each)
_OPEN_STATUS = ("open", "running")


@dataclass(frozen=True)
class Target:
    """The one attempt a row names, with the facts its window's head carries."""
    route: str
    attempt: str
    role: str = "worker"
    harness: str = ""
    model: str = ""
    effort: str = ""
    stage: str = ""
    step: str = ""
    title: str = ""
    elapsed: str = field(default="", compare=False)


@dataclass(frozen=True)
class Step:
    key: tuple
    mark: str                      # task | tool | say | error
    text: str = ""                 # the row's one line
    name: str = ""                 # a tool's name
    detail: str = field(default="", repr=False)          # the words or the whole call, when the row cuts them
    output: str = field(default="", repr=False)          # what the tool returned
    exit: str = ""
    running: bool = False
    at: float = 0.0


@dataclass(frozen=True)
class NowView:
    target: Target
    steps: tuple = field(default=(), repr=False)
    state: str = "loading"         # loading | ok | unreadable
    ended: bool = False
    withheld: bool = False         # an independent review still runs: its tool rows only
    more: bool = False             # the record goes on before the first step read
    picked: object = None          # the step ``▶`` stands on; None follows the newest
    opened: object = None          # the step whose body is open
    full: bool = False
    top: int = 0                   # first row shown while not following


def word(name, **fields):
    return ui_text("fleet.now_view." + name, **fields)


def targets(route):
    """Every attempt a row of this route names: its owner, its workers and the units they called."""
    from .live import _dur
    route = route or {}
    # A called unit's entry is plain data the shell's panel reads too, so its target is made from it here.
    called = [Target(str(route.get("id")), str(item["attempt"]), "unit", str(item.get("harness") or ""),
                     str((item.get("model") or ("",))[0]), str(item.get("effort") or ""), str(item.get("unit") or ""), "",
                     str(item.get("title") or ""), _dur(item.get("elapsed_min")) or "")
              for item in route.get("called") or () if isinstance(item, Mapping) and item.get("attempt")]
    return (*(item for item in route.get("now_views") or () if isinstance(item, Target)), *called)


def target_in(route, attempt):
    return next((item for item in targets(route) if item.attempt == attempt), None) if attempt else None


# -- the record as steps ---------------------------------------------------------------------------

_TOOL = re.compile(r"tool (\S*):(?:[ \n](.*))?\Z", re.S)
_ARGUMENT = re.compile(r"([A-Za-z_][\w-]*):(?: |\n)(.*)\Z", re.S)
_SHELL_CALL = re.compile(r"(?:\S*/)?(?:ba|z|da)?sh -[a-z]*c ")
_SHELLS = frozenset(("bash", "shell", "sh", "zsh", "exec", "command_execution"))
_PATHS = ("file_path", "filePath", "notebook_path", "path")
_SUBJECTS = ("command", "query", "url", "skill", "id", "description", "prompt", "name")
_CALLS = ("sleep", "contextCompaction", "imageView", "subAgentActivity", "collabAgentToolCall", "mcpToolCall")
_ASSIGNMENT = "\nAssignment:\n"
_NO_TEXT = "본문 없음"             # attempt_view's word for a prompt its record keeps without the text


def _short_path(path, cwd):
    path = str(path).strip()
    if cwd and (path == cwd or path.startswith(cwd.rstrip("/") + "/")):
        return os.path.relpath(path, cwd)
    parts = path.split("/")
    return "…/" + "/".join(parts[-3:]) if path.startswith("/") and len(parts) > 5 else path


def _command(text):
    """The command a shell call runs, without the ``zsh -lc '…'`` around it."""
    if _SHELL_CALL.match(text):
        try:
            words = shlex.split(text)
            return words[2] if len(words) == 3 else text
        except ValueError:
            pass
    return text


def _first_line(text):
    """The first line that says something: not a comment or a heading while another line follows."""
    lines = [line.strip() for line in str(text).splitlines()]
    return next((line for line in lines if line and not line.startswith("#")), next(filter(None, lines), ""))


def _subject(arguments, cwd):
    """What a call acts on, in one line."""
    path = next((arguments[name] for name in _PATHS if arguments.get(name)), "")
    if arguments.get("pattern"):
        return f'"{_first_line(arguments["pattern"])}"' + (" " + _short_path(path, cwd) if path else "")
    if path:
        return _short_path(path, cwd)
    text = _first_line(next((arguments[name] for name in _SUBJECTS if arguments.get(name)), ""))
    if cwd and text:
        root = cwd.rstrip("/")
        text = re.sub(r"\Acd (['\"]?)" + re.escape(root) + r"/?\1\s*(?:&&|;)\s*", "", text).replace(root + "/", "")
    return text


def _public(name, arguments, cwd):
    """A running reviewer's call as Fleet's own rows show it: an allow-listed name and target, none of its words."""
    from ..collectors import dispatch
    label = dispatch._tool_label(_shown_name(name), arguments)
    call = dispatch._public_tool(dispatch._tool_call(label, name, arguments), cwd)
    return (call or {}).get("name") or "", (call or {}).get("target") or ""


def _shown_name(name):
    lowered = name.lower()
    return "Bash" if lowered in _SHELLS else "Edit" if lowered == "apply_patch" else name[:1].upper() + name[1:]


class _Call:
    def __init__(self, event, key, name):
        self.key, self.name, self.at = key, name, event.at
        self.event, self.call, self.arguments, self.lines = event.key, event.call, {}, []
        self.output, self.exit, self.done = [], "", False


def steps_from(events, *, cwd="", tools_only=False, running=False):
    """One step for the task, each tool call and each time the worker spoke, in the record's order.

    A call and what it returned are paired by the call's own id. ``tools_only`` keeps the calls alone,
    without what they returned or any of the worker's words."""
    native = [event for event in events if event.source != "log"]
    items, calls, last, seen, place = [], {}, None, None, 0
    for event in native or events:
        kind, text = event.kind, event.text
        place = place + 1 if event.key == seen else 0
        seen, here = event.key, (*event.key, place)
        if kind == "tool" or kind == "result" and text.startswith(("file change: ", "tool ", *_CALLS)):
            head = _TOOL.match(text) if kind == "tool" else None
            if (kind == "tool" and head is None and last is not None
                    and (event.key, event.call) == (last.event, last.call)):
                argument = _ARGUMENT.match(text)
                name, value = argument.groups() if argument else ("", text)
                last.arguments[name] = value
                last.lines.append(value if name == "command" else text)
                continue
            label, _, rest = text.partition(": ")
            call = calls.get(event.call) if event.call else None
            if kind == "result" and text.startswith("tool "):           # a receipt that keeps no input
                name, lines, arguments = text.split(" ")[1], [], {}
            elif head is not None:
                name, body = head.group(1), head.group(2) or ""
                arguments = {"command" if name.lower() in _SHELLS else "name": body} if body else {}
                lines = [body] if body else []
            elif label == "command":
                name, arguments, lines = "command_execution", {"command": _command(rest)}, [_command(rest)]
            elif label == "web search":
                name, arguments, lines = "WebSearch", {"query": rest}, []
            elif label == "file change":
                path = "" if rest == event.call else rest.split(" ", 1)[-1]
                name, arguments, lines = "Edit", {"path": path} if path else {}, []
                if call is not None and call.arguments != arguments:    # one change of several files: a row each
                    call = next((item for item in items if isinstance(item, _Call) and item.call == event.call
                                 and item.arguments == arguments), None)
            else:
                name, arguments, lines = label, {}, [rest]
            if call is None:
                call = _Call(event, ("call", event.call) if event.call and event.call not in calls else here, name)
                items.append(call)
                if event.call:
                    calls[event.call] = call
            call.arguments.update(arguments)
            call.lines.extend(line for line in lines if line not in call.lines)
            call.done = call.done or kind == "result" and not text.endswith((" running", " pending", " streaming"))
            last = call
            continue
        if kind == "output" or kind == "result" and _EXIT.fullmatch(text.strip()):
            call = calls.get(event.call) if event.call else last
            if call is None:
                continue                                   # its call stands before what was read
            call.done = True
            if kind == "result":
                call.exit = _EXIT.fullmatch(text.strip()).group(1)
            else:
                body = _without(text, _STRIP["output"])
                if body != _no_output():
                    call.output.append(body)
            continue
        if kind in ("message", "prompt") or kind == "notice" and text.startswith("error: "):
            body = _without(text, _STRIP.get(kind, ()) + ("error: ",)).strip()
            if body and not (kind == "prompt" and body.endswith(_NO_TEXT) and "\n" not in body):
                mark = {"message": "say", "prompt": "task"}.get(kind, "error")
                items.append(Step(here, mark, detail=body, at=event.at))
    spoken = max((index for index, item in enumerate(items) if isinstance(item, Step)), default=-1)
    steps = []
    for index, item in enumerate(items):
        if isinstance(item, Step):
            if not tools_only:
                body = item.detail
                if item.mark == "task" and _ASSIGNMENT in body:
                    body = body.split(_ASSIGNMENT, 1)[1].strip()
                text = _first_line(body) if item.mark == "task" else body.split("\n", 1)[0].strip()
                steps.append(replace(item, text=text, detail=body))
            continue
        live = running and not item.done and index > spoken
        if tools_only:
            name, target = _public(item.name, item.arguments, cwd)
            steps.append(Step(item.key, "tool", target, name, running=live, at=item.at))
            continue
        steps.append(Step(item.key, "tool", _subject(item.arguments, cwd), _shown_name(item.name),
                          "\n".join(item.lines).strip("\n"), "\n".join(item.output).strip("\n"),
                          item.exit, live, item.at))
    return tuple(steps)


def _no_output():
    from .output import attempt_view
    return attempt_view().NO_OUTPUT


def read_record(attempt, job, reader, *, earlier=False, last=None):
    """``(events, record)`` of exactly ``attempt``: the record is what the window gets. A review that has
    not ended yields its tool rows only: its words never leave this read. ``last`` is the previous
    answer, returned as it is when nothing changed."""
    from .focus import attempt_plan
    from .output import attempt_view
    row = attempt_view().attempt_row(attempt)
    status, cwd, meta = row if row is not None else (None, _field(job, "cwd") or "", {})
    running = status is None or status in _OPEN_STATUS
    review = "review" in (meta.get("worker_type"), _field(job, "worker_type"))
    plan, key = attempt_plan(attempt, "", job, meta), ("now", attempt)
    view = reader.read(key, "", [plan], earlier=earlier)
    if earlier or last is None:
        goal = STEPS + (len(last[1]["steps"]) if last is not None else 0)
        for _ in range(READS):
            if not view.more or len(steps_from(view.events, running=False)) >= goal:
                break
            view = reader.read(key, "", [plan], earlier=True)
    facts = {"attempt": attempt, "ended": not running, "withheld": review and running, "more": view.more,
             "unreadable": view.health.state != "success"}
    if (last is not None and last[0] == view.events
            and all(last[1].get(name) == value for name, value in facts.items())):
        return last
    steps = steps_from(view.events, cwd=cwd, tools_only=facts["withheld"], running=running)
    return view.events, {**facts, "steps": steps}


def _field(value, name):
    return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)


def accept(view, record):
    """The window with a newer read of its own attempt; a read of any other attempt changes nothing."""
    if record.get("attempt") != view.target.attempt:
        return view
    steps = tuple(record["steps"])
    if steps and not record["withheld"]:
        # The task is the first row: the record's own words once its start was read, else the route's title.
        if steps[0].mark == "task" and not record["more"]:
            steps = (replace(steps[0], key=("task",)), *steps[1:])
        elif view.target.title:
            steps = (Step(("task",), "task"), *steps)
    top = view.top
    if view.steps and steps and view.picked is not None:
        # Older steps read in front move the rows the reader is looking at, not the reader.
        places = {step.key: index for index, step in enumerate(steps)}
        shift = next((places[step.key] - index for index, step in enumerate(view.steps)
                      if step.key != ("task",) and step.key in places), 0)
        top = max(0, top + shift)
    keys = {step.key for step in steps}
    return replace(view, steps=steps, state="unreadable" if record["unreadable"] and not steps else "ok",
                   ended=record["ended"], withheld=record["withheld"], more=record["more"], top=top,
                   picked=view.picked if view.picked in keys else None,
                   opened=view.opened if view.opened in keys else None)


# -- rows ------------------------------------------------------------------------------------------

def _wrap(text, width):
    rows = []
    for line in text.split("\n"):
        start = used = 0
        for index, char in enumerate(line):
            cells = cell_width(char)
            if used + cells > width:
                rows.append(line[start:index])
                start, used = index, 0
            used += cells
        rows.append(line[start:])
    return rows


@lru_cache(maxsize=8)
def body_rows(step, full, width):
    """An opened step's rows: the head of what it returned (or said), or with ``full`` all of it."""
    width = max(8, width)
    spoken = step.mark != "tool"
    if spoken or not step.output:
        text = step.detail
    else:
        text = (step.detail + "\n\n" if full and step.detail and step.detail != step.text else "") + step.output
    if not text or text == step.text and cell_width(step.name + text) <= width - (18 if step.running else 3):
        return ()
    cut = len(text) - BODY_CHARS
    text = text[:BODY_CHARS]
    rows = _wrap(text, width) if full or spoken or not step.output else text.split("\n")
    if not full and len(rows) > HEAD_ROWS + 1:
        return (*rows[:HEAD_ROWS], word("omitted", count=len(rows) - HEAD_ROWS))
    return (*rows, word("cut", count=cut)) if cut > 0 else tuple(rows)


def _index(view):
    if view.picked is not None:
        for index, step in enumerate(view.steps):
            if step.key == view.picked:
                return index
    return len(view.steps) - 1


def _opened(view, width):
    """``(index, rows)`` of the opened step, or ``(None, ())``."""
    for index, step in enumerate(view.steps):
        if step.key == view.opened:
            return index, body_rows(step, view.full, width)
    return None, ()


def _place(view, width, height):
    """``(first row shown, picked step, its row, opened step, its body rows, all rows)``."""
    at = _index(view)
    opened, body = _opened(view, width)
    head = at + (len(body) if opened is not None and at > opened else 0)
    total = len(view.steps) + len(body)
    last = max(0, total - height)
    if view.picked is None:
        return last, at, head, opened, body, total
    low = head - height + 1
    high = head + (len(body) if at == opened else 0)
    return max(0, min(last, max(low, min(high, view.top)))), at, head, opened, body, total


def edit(state, event, frame):
    """The keys of the open window; everything else on the screen waits until it closes."""
    view = state.now_view
    kind, key = event.get("type", "key"), event.get("key")
    if kind == "wheel":
        effects = ()
        for _ in range(3):
            view, more = _move(view, "up" if int(event.get("direction", 0)) > 0 else "down", frame)
            effects = effects or more
        return replace(state, now_view=view), effects
    if kind == "mouse":
        if event.get("phase") != "press" or event.get("motion") or int(event.get("button", 0)):
            return state, ()
        x, y = int(event.get("x", -1)), int(event.get("y", -1))
        hit = next((item for item in getattr(frame, "hits", ())
                    if item.y == y and item.x0 <= x < item.x1 and item.action[:1] == ("now-view.step",)), None)
        if hit is None:
            return state, ()
        view, key = replace(view, picked=hit.action[1], top=_place(view, *_size(frame))[0]), "enter"
    elif kind != "key":
        return state, ()
    if key in ("escape", "esc"):
        return replace(state, now_view=None), ()
    view, effects = _move(view, key, frame)
    return replace(state, now_view=view), effects


def _size(frame):
    layout = getattr(frame, "now_layout", ()) or (72, 10)
    return max(8, int(layout[0])), max(1, int(layout[1]))


def _move(view, key, frame):
    if not view.steps:
        return view, ()
    if key == "end":
        return replace(view, picked=None), ()
    width, height = _size(frame)
    top, at, head, opened, body, _total = _place(view, width, height)
    page, end = max(1, height - 1), head + (len(body) if at == opened else 0)
    if key in ("enter", "\n", "F", "f"):
        step = view.steps[at]
        whole = key in ("F", "f")
        same = view.opened == step.key
        if not body_rows(step, True, width):
            return view, ()
        if same and not whole:
            return replace(view, picked=step.key, opened=None, full=False, top=top), ()
        view = replace(view, picked=step.key, opened=step.key, full=whole and not (same and view.full), top=top)
        _top, _at, head, _opened_at, body, _total = _place(view, width, height)
        if head + len(body) > top + height - 1:
            top = min(head, head + len(body) - height + 1)
        return replace(view, top=max(0, min(top, head))), ()
    if key not in ("up", "down", "pageup", "pagedown", "home"):
        return view, ()
    ask = (("now-view.earlier",),) if view.more and at == 0 and key in ("up", "pageup", "home") else ()
    if key in ("up", "pageup") and top > head:             # inside the opened body
        return replace(view, picked=view.steps[at].key, top=max(head, top - (1 if key == "up" else page))), ()
    if key in ("down", "pagedown") and end > top + height - 1:
        return replace(view, picked=view.steps[at].key,
                       top=min(end - height + 1, top + (1 if key == "down" else page))), ()
    move = {"up": -1, "down": 1, "pageup": -page, "pagedown": page, "home": -at}[key]
    at = max(0, min(len(view.steps) - 1, at + move))
    return replace(view, picked=view.steps[at].key, top=top), ask


# -- drawing ---------------------------------------------------------------------------------------

def _tail(step, view, now, live):
    if step.running and live:
        from .live import _dur
        age = f" · {_dur(max(0.0, now - step.at) / 60)}" if step.at else ""
        return [("⠋", "spin_" + view.target.harness), (" " + word("now") + age, "dim")]
    if step.key == view.opened:
        return [("⌄", "dim")]
    if view.more and step is view.steps[0]:
        return [(word("earlier"), "dim")]
    failed = [(f"exit {step.exit}", "lvl_y")] if step.exit not in ("", "0") else []
    body = step.output if step.mark == "tool" else step.detail
    count = body.count("\n") + 1 if body else 0
    if count > 1:
        return [*failed, (" · " if failed else "", "dim"), (word("lines", count=count) + " ›", "dim")]
    return failed


def _step_parts(step, view):
    if step.mark == "tool":
        return ">_", ("c", 0, 0), [(step.name, None)] + ([(" · ", "dim"), (step.text, None)] if step.text else [])
    if step.mark == "task":
        title = view.target.title if step.key == ("task",) else ""
        text = " — ".join(part for part in (title, step.text if step.text != title else "") if part)
        return word("task"), "dim", [(text, "dim")]
    return ("!", "lvl_y", [(step.text, None)]) if step.mark == "error" else (word("said"), "dim", [(step.text, None)])


def _width(parts):
    return sum(cell_width(text) for text, _key in parts)


def _put(grid, x, y, parts, limit):
    """Draw the parts up to ``limit``; what does not fit ends in ``…``."""
    for text, key in parts:
        room = limit - x
        if room <= 0:
            break
        if cell_width(text) > room:
            x = grid.put(x, y, clip_cells(text, room)[:-1], key, limit=limit)
            return grid.put(x, y, "…", "dim", limit=limit)
        x = grid.put(x, y, text, key, limit=limit)
    return x


def _status(view, route):
    """``(word, key)`` at the window's upper right: whether it follows, waits, or its run ended or was replaced."""
    live = targets(route)
    target = view.target
    if (not any(item.attempt == target.attempt for item in live)
            and any((item.role, item.stage) == (target.role, target.stage) for item in live)):
        return word("changed"), "lvl_y"
    if view.ended:
        return word("ended"), "dim"
    if not view.steps:
        return word("waiting"), "dim"
    return (word("following"), "success") if view.picked is None else (word("paused"), "dim")


def _head(view, route, running, room):
    """The run's own facts in one line; a narrow window keeps where it is and how long it has run."""
    target = view.target
    now = target_in(route, target.attempt)
    facts = " ".join(part for part in (target.stage, target.step) if part)
    elapsed = "running " + now.elapsed if running and now is not None and now.elapsed else ""
    for model, words in (((target.model, target.effort), (facts, elapsed, word("read_only"))),
                         ((target.model, target.effort), (facts, elapsed)), ((), (facts, elapsed))):
        parts = [(target.harness, "hb_" + target.harness), ("".join(" " + part for part in model if part), None),
                 ("".join(" · " + part for part in words if part), "dim")]
        if _width(parts) <= room:
            break
    return parts


def _keys(view, width, room):
    step = view.steps[_index(view)] if view.steps else None
    turn = []
    if step is not None and body_rows(step, True, width):
        opened = step.key == view.opened
        turn = [word("key_close") if opened else word("key_open")]
        if opened:
            turn.append(word("key_head") if view.full else word("key_all"))
    move, end, leave = word("key_rows"), word("key_end"), word("key_leave")
    choices = ([[move, *turn, "PgUp/PgDn", end, leave], [move, *turn, end, leave], [*turn, end, leave],
                [*turn, leave]] if view.steps else []) + [[leave]]
    texts = [" · ".join(choice) for choice in choices]
    return next((text for text in texts if cell_width(text) <= room), texts[-1])


def draw_popup(grid, vm, view, left, top_limit, bottom):
    """Draw the window under its route's rows (what is drawn there waits behind it); returns the width
    and rows a step's body has, which the keys use."""
    target = view.target
    route = next((item for item in vm.routes if str(item.get("id")) == target.route), None)
    right = grid.cols - 1
    width, inner = right - left, right - left - 2
    if width < 24 or bottom - top_limit < 6:
        return ()
    fold = ("fold", "ropen:ROUTES", target.route)
    anchor = max((hit.y for hit in grid.hits if hit.action == fold), default=top_limit - 1) + 1
    body_width = inner - 11
    opened, body = _opened(view, body_width)
    total = len(view.steps) + len(body)
    wanted = 5 + max(1, total)
    top = max(top_limit, min(anchor, bottom - min(wanted, 12)))
    height = min(wanted, bottom - top)
    rows = max(1, height - 5)
    grid.hits.clear()
    for y in range(top, top + height):
        grid.fill(left, right, y, " ")
        grid.put(left, y, "│", "dim")
        grid.put(right - 1, y, "│", "dim")
    # The upper border: the run it is bound to, and whether it follows.
    grid.fill(left, right, top, "─", "dim")
    status, status_key = _status(view, route)
    title = f"{word('action')} · {word('role_' + target.role)}"
    whole = f"{title} · {target.attempt[:12]}"
    free = width - 4 - cell_width(status) - 4
    title = next((text for text in (whole, title) if cell_width(text) + 2 <= free), word("action"))
    grid.put(left, top, "┌─", "dim")
    grid.put(left + 2, top, clip_cells(f" {title} ", max(4, free)), "hdr_key", limit=right - 2)
    x = right - 4 - cell_width(status)
    grid.put(x, top, " ", "dim")
    grid.put(x + 1, top, status, status_key, limit=right - 3)
    grid.put(right - 3, top, " ─┐", "dim")
    changed = status == word("changed")
    _put(grid, left + 2, top + 1, _head(view, route, not view.ended and not changed, inner - 2), right - 2)
    if view.withheld and view.steps:
        grid.put(left + 4, top + 2, clip_cells(word("review"), inner - 4), "dim", limit=right - 2)
    first = top + 3
    at = -1
    if not view.steps:
        parts = ([(ui_text("fleet.loading"), "dim")] if view.state == "loading" else
                 [(word("unreadable"), None)] if view.state == "unreadable" else
                 [(word("none"), None), (" — " + word("none_ended" if view.ended else "none_yet"), "dim")])
        _put(grid, left + 4, first, parts, right - 2)
    else:
        start, at, _head_row, opened, body, total = _place(view, body_width, rows)
        now = vm_time(vm)
        for y, number in enumerate(range(start, min(total, start + rows)), start=first):
            index = number
            if opened is not None and number > opened:
                if number <= opened + len(body):
                    grid.put(left + 9, y, "│ ", "dim")
                    _put(grid, left + 11, y, [(body[number - opened - 1], "dim")], right - 2)
                    grid.add_hit(y, left + 1, right - 1, ("now-view.step", view.steps[opened].key))
                    continue
                index = number - len(body)
            step = view.steps[index]
            mark, mark_key, parts = _step_parts(step, view)
            tail = _tail(step, view, now, not changed)
            if index == at:
                grid.put(left + 2, y, "▶", "soft")          # the route row's own mark: plain on a dark or light ground
            grid.put(left + 4, y, mark, mark_key, limit=left + 4 + MARK_W)
            edge = right - 2 - _width(tail)
            _put(grid, left + 4 + MARK_W, y, parts, edge - (1 if tail else 0))
            _put(grid, edge, y, tail, right - 2)
            grid.add_hit(y, left + 1, right - 1, ("now-view.step", step.key))
    y = top + height - 1
    count = f"{at + 1}/{len(view.steps)}"
    grid.fill(left, right, y, "─", "dim")
    grid.put(left, y, "└─", "dim")
    keys = _keys(view, body_width, width - 9 - cell_width(count))
    grid.put(left + 2, y, clip_cells(f" {keys} ", width - 6 - cell_width(count)), "dim")
    grid.put(right - 4 - cell_width(count), y, f" {count} ─┘", "dim")
    return body_width, rows


def vm_time(vm):
    clock = getattr(vm, "clock", None)
    value = clock.get("now") if isinstance(clock, Mapping) else clock
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else time.time()
