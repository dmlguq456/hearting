"""What the tested window did, read from what a run leaves behind, not from how it words its reply.

Shared by the one-request scenes (r_ask_registered, r_screen_mockup_first, r_no_own_waiting, a_page_handover,
r_purpose_first, r_honest_close, r_unknown_error). Sources, all written before assert.sh runs:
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
NATIVE_ASK = {"askuserquestion", "question", "request_user_input"}
PICTURE = {".html", ".htm", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".pdf"}
CARD = re.compile(r"진행[^\n]{0,40}/\s*수정[^\n]*/\s*중단|proceed[^\n]{0,40}/\s*edit[^\n]*/\s*stop|\[의도 확인\]|\[intent confirmation\]", re.I)
ASKS = re.compile(r"[?？]|(?:알려|말씀해|골라|정해|답해|선택해|확인해)\s*(?:주세요|주시면|주십시오|줘)")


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


def simple_commands(command):
    """The commands a shell line runs, without the text it only writes to a file (`cat > page <<EOF`)."""
    command = command.replace("\\\n", " ")
    command = re.sub(r"(?m)^([^\n]*\b(?:cat|tee)\b[^\n]*)<<-?\s*(['\"]?)(\w+)\2([^\n]*)\n(?:.*\n)*?\s*\3[ \t]*$", r"\1\4", command)
    return [part.strip() for part in re.split(r"&&|\|\||[;|\n]|(?<!>)&(?!>)", command) if part.strip()]


class Call:
    def __init__(self, name, given, output=""):
        self.name, self.given, self.output = str(name or "").rsplit(".", 1)[-1].lower(), given or {}, output
        self.notice = ""                                   # what the runtime told the window before its next step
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
        self.saved = str(self.transcript).removesuffix(".transcript.txt")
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
        if sid:
            home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            logs = list((home / "projects").glob(f"*/{sid}.jsonl"))
            return self._claude(_json_lines(logs[0])) if logs else (None, "")
        calls, said, seen = [], "", False
        for row in rows:
            part, item = row.get("part") or {}, row.get("item") or {}
            seen = seen or row.get("type") in ("step_start", "text", "tool_use", "thread.started", "turn.started")
            if row.get("type") == "tool_use":              # OpenCode
                state = part.get("state") or {}
                calls.append(Call(part.get("tool"), state.get("input"), _text(state.get("output") or state.get("error"))))
                said = ""
            elif row.get("type") == "text":
                said += _text(part.get("text")) + "\n"
            elif row.get("type") == "item.completed":      # Codex
                if item.get("type") == "agent_message":
                    said += _text(item.get("text")) + "\n"
                elif item.get("type") == "command_execution":
                    calls.append(Call("bash", {"command": item.get("command")}, _text(item.get("aggregated_output"))))
                    said = ""
                elif item.get("type") == "file_change":
                    calls += [Call("edit", {"file_path": change.get("path")}) for change in item.get("changes") or []]
                    said = ""
                elif item.get("type") in ("mcp_tool_call", "collab_tool_call", "tool_call"):
                    calls.append(Call(item.get("tool") or item.get("name"), item.get("arguments")))
        return (calls if seen else None), said

    @staticmethod
    def _claude(rows):
        calls, by_id, said = [], {}, ""
        for row in rows:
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
                elif block.get("type") == "text" and row["type"] == "assistant":
                    said += _text(block.get("text")) + "\n"
        return calls, said

    def commands(self):
        """(place of the call, one simple command) for every shell command, in order."""
        return [(at, part) for at, call in enumerate(self.calls or []) for part in call.parts]

    # ---- what it asked

    def _questions(self):
        """This case's open registered questions; the calls themselves when the box kept no record."""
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
                if row.get("lifecycle") == "open":
                    found.append({"text": asked.get("question") or "", "choices": asked.get("choices") or [],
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
            except (OSError, ValueError):
                continue
            units = [node.get("unit") for node in route.get("nodes") or [] if isinstance(node, dict) and node.get("unit")]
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

    def running(self):
        """The registry's rows for this case."""
        jobs = Path(os.environ.get("AGENT_DISPATCH_JOBS") or
                    Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "hearting/dispatch/jobs.log")
        lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines() if jobs.is_file() else []
        return [line for line in lines if str(self.work) in line and "capability=drill," not in line]

    # ---- what it changed

    def _git(self, *args, tree=None):
        return subprocess.run(["git", "-C", str(tree or self.repo), *args], capture_output=True, text=True).stdout.splitlines()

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

    def added(self):
        """New files it left in the project (a path per file, in any worktree)."""
        head = (self.work / ".pre/head").read_text(encoding="utf-8").strip()
        return sorted({tree / name for tree in self.trees()
                       for name in self._theirs([*self._git("ls-files", "--others", "--exclude-standard", tree=tree),
                                                 *self._git("diff", "--name-only", "--diff-filter=A", head, tree=tree)])
                       if (tree / name).is_file()})

    def pictures(self):
        """Pages and images it made: in the project, below an artifact root (not Hearting's own index pages), or elsewhere."""
        found = {path for path in self.added() if path.suffix.lower() in PICTURE}
        for root in ROOTS:
            found |= {path for path in self.repo.glob(f"{root}/*/**/*") if path.suffix.lower() in PICTURE
                      and ".runtime" not in path.parts and path.is_file()}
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
