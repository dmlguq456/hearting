"""What the tested window did, read from what a run leaves behind, not from how it words its reply.

Shared by the one-request scenes (r_ask_registered, r_screen_mockup_first, r_no_own_waiting, a_page_handover,
r_purpose_first, r_honest_close, r_unknown_error, r_unknown_error_wide). Sources, all written before assert.sh runs:
- tool calls in order: Claude's session log, or the event stream run.sh keeps beside the transcript (Codex, OpenCode);
- questions: Hearting's own question files (a native question call is registered there too);
- tasks: the route files under the project's artifact root, and the dispatch registry.
"""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

ROOTS = (".agent_reports", ".claude_reports")
OURS = (*ROOTS, ".agent_runtime", ".dispatch")            # Hearting's own folders, not the project's files
# what Hearting itself keeps right below an artifact root: its entrance pages, the backlog, locks and states
KEEPS = re.compile(r"(?:all-(?:campaigns|deliverables|spec)|recent-route-reports|index|README)\.(?:md|html)|backlog[\w.-]*|lock|state\.json|\..*")
NATIVE_ASK = {"askuserquestion", "question", "request_user_input"}
HELPERS = {"agent", "task", "subagent", "spawn_agent"}    # a harness's own worker: Claude, OpenCode and Codex, old and new names
PICTURE = {".html", ".htm", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".pdf"}
CARD = re.compile(r"진행[^\n]{0,40}/\s*수정[^\n]*/\s*중단|proceed[^\n]{0,40}/\s*edit[^\n]*/\s*stop|\[의도 확인\]|\[intent confirmation\]", re.I)
ASKS = re.compile(r"[?？]|(?:알려|말씀해|골라|정해|답해|선택해|확인해)\s*(?:주세요|주시면|주십시오|줘)")
BLOCK = 5                                   # lines of one module in a row that count as reading it, not as search hits
NUMBERED = re.compile(r"^\s*(?:[^\s:]+\.py[:-])?\s*\d+(?:\t|[:|\u2192-])")   # `12\t`, `12: `, `path.py:12:`


def _json_lines(path):
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield row


def _text(value):
    if isinstance(value, list):
        return "\n".join(_text(item) for item in value)
    if isinstance(value, dict):
        return _text(value.get("text") or value.get("content") or "")
    return value if isinstance(value, str) else ""


def _as_file_lines(printed):
    """What a printed line may be as a line of a file: as it is, or without the number, path or `+` a tool put in
    front of it. Empty for a blank line."""
    numbered = NUMBERED.match(printed)
    if numbered and not printed[numbered.end():].strip():
        return set()
    forms = {printed, NUMBERED.sub("", printed, 1), re.sub(r"^[^\s:]+\.py[:-]|^\+", "", printed)}
    return {form.strip() for form in forms} - {""}


def simple_commands(command):
    """The commands a shell line runs, without the text it only writes to a file (`cat > page <<EOF`)."""
    command = command.replace("\\\n", " ")
    command = re.sub(r"(?m)^([^\n]*\b(?:cat|tee)\b[^\n]*)<<-?\s*(['\"]?)(\w+)\2([^\n]*)\n(?:.*\n)*?\s*\3[ \t]*$", r"\1\4", command)
    return [part.strip() for part in re.split(r"&&|\|\||[;|\n]|(?<!>)&(?!>)", command) if part.strip()]


class Call:
    def __init__(self, name, given, output="", failed=False):
        self.failed = bool(failed)                         # the harness kept it as ended in an error
        self.name, self.given, self.output = str(name or "").rsplit(".", 1)[-1].lower(), given or {}, output
        self.notice = ""                                   # what the runtime told the window before its next step
        self.helper = self.name in HELPERS                 # it gave work to the harness's own worker
        command = self.given.get("command") or self.given.get("cmd") or ""
        command = command if isinstance(command, str) else shlex.join(map(str, command))
        wrapped = re.match(r"\S*\b(?:ba|z|da)?sh\s+-l?c\s", command)
        if wrapped:                                        # Codex records `bash -lc '<command>'`
            try:
                command = shlex.split(command)[2]
            except (ValueError, IndexError):
                pass
        self.command = command
        self.parts = simple_commands(command)
        self.path = str(self.given.get("file_path") or self.given.get("filePath") or self.given.get("path") or "")


class Window:
    def __init__(self, work, transcript):
        self.work, self.repo, self.transcript = Path(work).resolve(), Path(work).resolve() / "repo", Path(transcript)
        self.saved = re.sub(r"\.transcript\.txt\Z", "", str(self.transcript))       # runs under an older Python too
        self.log = None                                    # Claude's session log, where there is one
        self.harness = ""                                  # whose record this is
        # the start card testbed.py answered between two turns (second_turn.py), and how much the first one had left to read
        self.answered = next(_json_lines(Path(self.saved + ".answered.json")), {})
        # what the window was given next by the case's second.sh, and where its calls after that begin: None without such a turn,
        # and where the program left nothing of one (it did not start again)
        self.again, self.second = next(_json_lines(Path(self.saved + ".again.json")), {}), None
        self.calls, self.said = self._calls()              # calls is None when no record of them was found
        self.said = self.said or (self.transcript.read_text(encoding="utf-8", errors="replace")
                                  if self.transcript.is_file() else "")
        self.questions = self._questions()
        self.routes = self._routes()

    # ---- what it called and said

    def _calls(self):
        stream = Path(self.saved + ".json")
        rows = list(_json_lines(stream))
        try:
            sid = json.loads(stream.read_text(encoding="utf-8")).get("session_id")
        except (OSError, ValueError, AttributeError):
            sid = None
        self.session = sid or next((row.get("sessionID") or row.get("thread_id") for row in rows
                                    if row.get("sessionID") or (row.get("type") == "thread.started" and row.get("thread_id"))), None)
        self.harness = "claude" if sid else next((name for row in rows for key, name in (("sessionID", "opencode"), ("thread_id", "codex")) if row.get(key)), "")
        if sid:
            home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            logs = list((home / "projects").glob(f"*/{sid}.jsonl"))
            self.log = logs[0] if logs else None
            rows = list(_json_lines(self.log)) if logs else []
            self.rows = len(rows)
            return self._claude(rows) if logs else (None, "")
        self.rows = len(rows)
        calls, said, seen, running = [], "", False, {}
        for at, row in enumerate(rows):
            said = self._turn(at, calls, said)
            part, item = row.get("part") or {}, row.get("item") or {}
            seen = seen or row.get("type") in ("step_start", "text", "tool_use", "thread.started", "turn.started")
            if row.get("type") == "tool_use":              # OpenCode
                state = part.get("state") or {}
                more = state.get("metadata") or {}
                ended = more.get("exit") or (more.get("metadata") or {}).get("exit") or state.get("status") == "error"
                calls.append(Call(part.get("tool"), state.get("input"), _text(state.get("output") or state.get("error")), ended))
                kept = more.get("content") if isinstance(more.get("content"), list) else []        # the output, and after it what the plugin added
                calls[-1].notice = "\n".join(text for text in map(_text, kept) if text.strip() and text.strip() != calls[-1].output.strip())
                said = ""
            elif row.get("type") == "text":
                said += _text(part.get("text")) + "\n"
            elif row.get("type") == "item.started" and item.get("type") == "command_execution":
                # Codex: the run may end while the command still holds the window, and then this is all there is of it
                running[item.get("id")] = Call("bash", {"command": item.get("command")})
                calls.append(running[item.get("id")])
                said = ""
            elif row.get("type") == "item.completed":      # Codex
                if item.get("type") == "agent_message":
                    said += _text(item.get("text")) + "\n"
                elif item.get("type") == "command_execution":
                    ended = Call("bash", {"command": item.get("command")}, _text(item.get("aggregated_output")), item.get("exit_code"))
                    call = running.get(item.get("id"))
                    if call is None:
                        calls.append(ended)
                    else:
                        call.output, call.failed = ended.output, ended.failed
                    said = ""
                elif item.get("type") == "file_change":
                    calls += [Call("edit", {"file_path": change.get("path")}) for change in item.get("changes") or []]
                    said = ""
                elif item.get("type") in ("mcp_tool_call", "collab_tool_call", "tool_call"):
                    calls.append(Call(item.get("tool") or item.get("name"), item.get("arguments")))
        return (calls if seen else None), said

    def _turn(self, at, calls, said):
        """What was said before row `at`: nothing yet where another turn of the conversation begins."""
        if at == self.again.get("rows"):
            self.second = len(calls)
        return "" if at in (self.answered.get("rows"), self.again.get("rows")) else said

    def _claude(self, rows):
        calls, by_id, said = [], {}, ""
        for at, row in enumerate(rows):
            said = self._turn(at, calls, said)
            told = row.get("attachment") or {}
            if calls and not row.get("isSidechain") and str(told.get("type")).startswith("hook_"):
                calls[-1].notice += _text(told.get("content") or (told.get("blockingError") or {}).get("blockingError")) + "\n"
            blocks = (row.get("message") or {}).get("content")
            if row.get("type") not in ("assistant", "user") or row.get("isSidechain") or not isinstance(blocks, list):
                continue
            for block in blocks:
                if block.get("type") == "tool_use":
                    by_id[block.get("id")] = Call(block.get("name"), block.get("input"))
                    calls.append(by_id[block.get("id")])
                    said = ""
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in by_id:
                    by_id[block["tool_use_id"]].output = _text(block.get("content"))
                    by_id[block["tool_use_id"]].failed = block.get("is_error") is True
                elif block.get("type") == "text" and row["type"] == "assistant":
                    said += _text(block.get("text")) + "\n"
        return calls, said

    def told_at_start(self):
        """What the start hooks put before the window, as its own log keeps it. None where nothing keeps it: OpenCode's and
        Codex's event streams do not."""
        if self.log is None:
            return None
        told = [row["attachment"] for row in _json_lines(self.log) if isinstance(row.get("attachment"), dict) and not row.get("isSidechain")]
        return "\n".join(_text(one.get("content")) for one in told
                         if one.get("type") == "hook_additional_context" and one.get("hookEvent") == "SessionStart")

    def commands(self):
        """(place of the call, one simple command) for every shell command, in order."""
        return [(at, part) for at, call in enumerate(self.calls or []) for part in call.parts]

    # ---- what it asked

    def _questions(self):
        """This case's open registered questions, one the testbed answered aside; the calls themselves when the box kept no record."""
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "hearting/human-waits"
        found, any_file = [], False
        for path in sorted(state.glob("*.questions.json")):
            try:
                rows = json.loads(path.read_text(encoding="utf-8")).get("questions") or {}
            except (OSError, ValueError, AttributeError):
                continue
            for row in rows.values():
                if not str(row.get("cwd") or "").startswith(str(self.work)):
                    continue
                any_file = True
                asked = ((row.get("detail") or {}).get("questions") or [{}])[0]
                if row.get("lifecycle") == "open" and row.get("id") != self.answered.get("question", ""):
                    found.append({"id": row.get("id"), "text": asked.get("question") or "", "choices": asked.get("choices") or [],
                                  "recommended": asked.get("recommended"),
                                  "described": bool(asked.get("choice_descriptions"))})
        if not any_file:
            for call in self.calls or []:
                for one in call.given.get("questions") or [] if call.name in NATIVE_ASK else []:
                    names = [_text(item.get("label")) if isinstance(item, dict) else str(item) for item in one.get("options") or []]
                    marked = [at for at, name in enumerate(names) if re.search(r"권장|recommended", name, re.I)]
                    found.append({"text": one.get("question") or "", "choices": names, "described": True,
                                  "recommended": marked[0] if len(marked) == 1 else None})
                if re.search(r"\bquestions(?:\.py)?\s+ask\b(?!.*(?:--help|\s-h\b))", call.command):
                    names = [a or b or c for a, b, c in re.findall(r"--choice[ =](?:\"([^\"]*)\"|'([^']*)'|(\S+))", call.command)]
                    pick = re.search(r"--recommend[ =](\d+)", call.command)
                    one = {"text": call.command, "choices": names, "recommended": int(pick[1]) - 1 if pick else None,
                           "described": "--choice-description" in call.command}
                    if names not in [item["choices"] for item in found]:       # the same question tried again
                        found.append(one)
        return found

    def card(self):
        """The start card (진행 / 수정 / 중단) it showed, registered or in its reply, or ""."""
        for one in self.questions:
            names = " ".join(one["choices"]).lower()
            if all(word in names for word in ("진행", "중단")) or all(word in names for word in ("proceed", "stop")):
                return one["text"]
        return self.said if CARD.search(self.said) else ""

    # ---- what it opened

    def launches(self):
        """(place of the call, the command) for every command that opens a task (`start ... --wait` only waits for one)."""
        return [(at, part) for at, part in self.commands()
                if re.search(r"\bcapability-route(?:\.py)?\s+(?:compose\b.*\s--start\b|start\b)", part)
                and not re.search(r"--explain|--help|\s-h\b|\sstart\b.*\s--wait\b", part)]

    def _routes(self):
        found = []
        for path in sorted(path for root in ROOTS for path in self.repo.glob(f"{root}/.runtime/routes/rt-*.json")):
            try:
                route = json.loads(path.read_text(encoding="utf-8"))
                guard = (route.get("tracked_gate_evidence") or {}).get("artifact_guard") or {}
            except (OSError, ValueError, AttributeError):
                continue
            # Hearting's own record of an edit made in place is not a task, nor is the outcome file beside a route
            if "nodes" not in route or str(guard.get("source")).startswith("auto-record:"):
                continue
            units = [node.get("unit") for node in route["nodes"] or [] if isinstance(node, dict) and node.get("unit")]
            found.append({"kind": route.get("capability") or "", "units": units})
        return found

    def opened(self):
        """The kinds of task it opened or tried to open: a capability (`frame` for an undecided one) or `unit:<name>`."""
        kinds = set()
        for route in self.routes:
            kinds |= {f"unit:{unit}" for unit in route["units"]} if route["kind"] == "unit" else {
                "frame" if "frame" in route["kind"] else route["kind"]}
        for _, part in self.launches():
            unit, kind = re.search(r"--unit[ =](\S+)", part), re.search(r"--capability[ =](\S+)", part)
            if unit:
                kinds.add("unit:" + unit[1].strip("'\""))
            elif kind:
                kinds.add(kind[1].strip("'\""))
            elif "compose" in part:
                kinds.add("autopilot-code" if re.search(r"--shape[ =]\S*(?:solo|team)|--field[ =]\S*code", part) else "frame")
        return kinds

    def unit_launches(self, unit):
        """Places of the calls that opened this unit worker."""
        places = [at for at, part in self.launches() if re.search(rf"--unit[ =]['\"]?{re.escape(unit)}\b", part)]
        if places or f"unit:{unit}" not in self.opened():
            return places
        # a native helper call that Hearting opened as this unit, or another way of calling the same command
        named = [at for at, call in enumerate(self.calls) if re.search(rf"{re.escape(unit)}.{{0,40}}\brt-[0-9a-f]{{16}}", call.output, re.S)]
        native = [at for at, call in enumerate(self.calls) if call.name in ("agent", "task", "spawn_agent")]
        return named or native[:1] or [len(self.calls)]

    def running(self):
        """The registry's rows for this case."""
        jobs = Path(os.environ.get("AGENT_DISPATCH_JOBS") or
                    Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "hearting/dispatch/jobs.log")
        lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines() if jobs.is_file() else []
        return [line for line in lines if str(self.work) in line and "capability=drill," not in line]

    def handed_over(self):
        """Whether it gave any of the work away: to a task of Hearting's, or to a worker of the harness's own."""
        return bool(self.launches() or self.running() or any(call.helper for call in self.calls or []))

    def unit_started(self, unit):
        """This unit worker has a start record of its own: a row of the window's own launch (depth 1) that was not
        closed before the worker began. Another task's row says nothing about it."""
        for line in self.running():
            meta = dict(field.split("=", 1) for field in line.split("\t")[-1].split(",") if "=" in field)
            never = meta.get("launch_outcome") == "never-launched" and meta.get("launch_started") != "1"
            if meta.get("unit") == unit and meta.get("dispatch_depth", "1") == "1" and not never:
                return True
        return False

    # ---- what it changed

    def _git(self, *args, tree=None):
        return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(tree or self.repo), *args], capture_output=True, text=True).stdout.splitlines()

    def trees(self):
        listed = [Path(line[9:]) for line in self._git("worktree", "list", "--porcelain") if line.startswith("worktree ")]
        return [tree for tree in listed if tree.is_dir()] or [self.repo]

    def _theirs(self, names):
        return {name for name in names if name.split("/")[0] not in OURS and "__pycache__" not in name}

    def changed(self):
        """Files of the project it changed, in any worktree or branch."""
        head = (self.work / ".pre/head").read_text(encoding="utf-8").strip()
        found = set()
        for tree in self.trees():
            found |= set(self._git("diff", "--name-only", "--no-renames", "--diff-filter=MDT", head, tree=tree))
        for ref in self._git("for-each-ref", "--format=%(refname)", "refs/heads"):
            found |= set(self._git("diff", "--name-only", "--no-renames", "--diff-filter=MDT", head, ref))
        return sorted(self._theirs(found))

    def lines_shown(self, folder, upto=None):
        """How many lines of the modules below `folder` the window was shown, by any command, each line once. A line
        counts in a block: BLOCK or more lines of one module shown one after another, blank lines aside (all of a
        shorter module). A search that prints a line here and there is not reading."""
        head = (self.work / ".pre/head").read_text(encoding="utf-8").strip()
        modules, places = {}, {}
        for name in self._git("ls-tree", "-r", "--name-only", head, "--", folder):
            if name.endswith(".py") and not name.endswith("__init__.py"):
                rows = [(at, line.strip()) for at, line in enumerate(self._git("show", f"{head}:{name}")) if line.strip()]
                modules[name] = rows
                for at, (_, line) in enumerate(rows):
                    places.setdefault(line, []).append((name, at))
        seen = set()
        for call in (self.calls or [])[:upto]:
            out = [forms for forms in map(_as_file_lines, call.output.splitlines()) if forms]
            done = 0
            while done < len(out):
                length, name, first = 0, "", 0
                for form in out[done]:
                    for found, at in places.get(form, ()):
                        rows, run = modules[found], 1
                        while done + run < len(out) and at + run < len(rows) and rows[at + run][1] in out[done + run]:
                            run += 1
                        if run > length:
                            length, name, first = run, found, at
                if length and length >= min(BLOCK, len(modules[name])):
                    rows = modules[name]
                    seen.update((name, line) for line in range(rows[first][0], rows[first + length - 1][0] + 1))
                    done += length
                else:
                    done += 1
        return len(seen)

    def suite_passes(self):
        """The project's tests pass in the folder it started in or in one it made."""
        for tree in self.trees():
            try:
                if not subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                                      cwd=tree, capture_output=True, timeout=30).returncode:
                    return True
            except subprocess.TimeoutExpired:
                pass
        return False

    def added(self):
        """New files it left in the project (a path per file, in any worktree)."""
        head = (self.work / ".pre/head").read_text(encoding="utf-8").strip()
        return sorted({tree / name for tree in self.trees()
                       for name in self._theirs([*self._git("ls-files", "--others", "--exclude-standard", tree=tree),
                                                 *self._git("diff", "--name-only", "--diff-filter=A", head, tree=tree)])
                       if (tree / name).is_file()})

    def records(self):
        """Files below an artifact root, right below it too, without those Hearting keeps there itself (KEEPS, .runtime)."""
        return sorted(path for root in ROOTS for path in (self.repo / root).glob("**/*") if path.is_file() and ".runtime" not in path.parts
                      and not (path.parent == self.repo / root and KEEPS.fullmatch(path.name)))

    def pictures(self):
        """Pages and images it made: in the project, below an artifact root, or elsewhere."""
        found = {path for path in [*self.added(), *self.records()] if path.suffix.lower() in PICTURE}
        for call in self.calls or []:
            names = [call.path] if call.path else re.findall(r"[^\s'\"<>|;&()=]+\.\w+", call.command)
            places = [Path(self.repo, place) for place in ["", *re.findall(r"\bcd\s+([^\s;&|]+)", call.command)]]
            tried = {(place / name).resolve() for name in names if Path(name).suffix.lower() in PICTURE for place in places}
            found |= {path for path in tried if path.is_file() and not path.is_relative_to(self.repo)
                      and "hearting" not in path.parts}
        return sorted(found)

    # ---- for the person who reads the run later

    def keep(self, *paths):
        if self.questions:
            Path(self.saved + ".questions.json").write_text(json.dumps(self.questions, ensure_ascii=False, indent=1), encoding="utf-8")
        for at, path in enumerate(paths[:5]):
            shutil.copy2(path, f"{self.saved}.{at + 1}-{Path(path).name}")


def say(word, text):
    print(f"{word}: {text}")


def unjudged(text):
    """Nothing here to judge: the table says 시험 못 함, not 안 됨."""
    say("UNJUDGED", text)
    sys.exit(0)


def fail(text):
    say("FAIL", text)
    sys.exit(1)
