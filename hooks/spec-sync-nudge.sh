#!/usr/bin/env bash
# Shared PostToolUse notes on an edit; they inform and never block:
#  - spec lines that still say what the edit removed, or a number it changed;
#  - once per session in an ordinary (not a registered worker's or a subagent's) session: the project has
#    a spec this session has not read, and the current branch is already merged into its base.
# A shell command's edit comes here as a patch with `told_once` (utilities/shell_file_use.py): git names every
# uncommitted change of the file again, so a spec line this session was already shown is left out.
# Only the records of what a session was told are written, under the state root's `edit-notices/`.
set -euo pipefail
HOOK_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" && pwd)"

usage() {
  cat <<'EOF'
usage: spec-sync-nudge.sh --file <path> [--old <s>] [--new <s>] [--cwd <dir>] [--format text|claude-json]

Without --file, reads a PostToolUse JSON payload from stdin. --format text is
the adapter-neutral text surface; the default stdin format is Claude JSON.
EOF
}

[ "${SPEC_SYNC_NUDGE:-1}" = 0 ] && { cat >/dev/null 2>&1; exit 0; }

NUDGE_PY=$(cat <<'PY'
import collections, glob, hashlib, json, os, re, subprocess, sys, time

def quiet_exit():
    raise SystemExit(0)

def safe_cap(name, default):
    try:
        return max(0, min(int(os.environ.get(name, str(default))), 1000))
    except Exception:
        return default

def deadline_ms():
    # Parent ceilings: Claude 10s; Codex hook 10s > bridge 8s; OpenCode 8s.
    # Overrides may lower, never raise, the shared 6s ceiling.
    try:
        return max(0, min(int(os.environ.get("SPEC_SYNC_DEADLINE_MS", "6000")), 6000))
    except Exception:
        return 6000

def records_from_patch(patch):
    records = []
    path = None
    state = None
    old, new = [], []
    ignored = False
    def finish():
        if path and not ignored and (old or new):
            target = move_to or path
            if old and new:
                records.append((target, "\n".join(old), "\n".join(new)))
        return
    move_to = None
    for line in patch.splitlines():
        if line.startswith("*** Update File: ") or line.startswith("*** Add File: ") or line.startswith("*** Delete File: "):
            finish()
            path = line.split(":", 1)[1].strip()
            move_to = None
            old, new = [], []
            state = "update" if line.startswith("*** Update File: ") else "other"
            ignored = state != "update"
            continue
        if line.startswith("*** Move to: ") and path:
            move_to = line.split(":", 1)[1].strip()
            continue
        if line.startswith("*** Begin Patch") or line.startswith("*** End Patch") or line.startswith("*** End of File"):
            continue
        if line.startswith("@@"):
            continue
        if not ignored and state:
            if line.startswith("-") and not line.startswith("---"):
                old.append(line[1:])
            elif line.startswith("+") and not line.startswith("+++"):
                new.append(line[1:])
            elif line.startswith(" "):
                old.append(line[1:]); new.append(line[1:])
    finish()
    return records

def walk(value, depth=0):
    if depth > 30:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            yield from walk(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from walk(item, depth + 1)
    elif isinstance(value, str) and "*** Begin Patch" in value:
        yield from records_from_patch(value)

def direct_records(tool_input):
    result = []
    path = tool_input.get("file_path") or tool_input.get("filePath") or tool_input.get("path")
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for edit in edits:
            if not isinstance(edit, dict):
                continue
            edit_path = edit.get("file_path") or edit.get("filePath") or edit.get("path") or path
            old = edit.get("old_string", edit.get("oldString", ""))
            new = edit.get("new_string", edit.get("newString", ""))
            if isinstance(edit_path, str) and isinstance(old, str) and isinstance(new, str) and old:
                result.append((edit_path, old, new))
    old = tool_input.get("old_string", tool_input.get("oldString", ""))
    new = tool_input.get("new_string", tool_input.get("newString", ""))
    if isinstance(path, str) and isinstance(old, str) and isinstance(new, str) and old:
        result.append((path, old, new))
    return result

# A number the edit gave a name: `EPOCHS = 30`, `"epochs": 30`, `epochs: int = 30`. A one-word
# name counts only where it opens its line; mid-line it is mostly a call argument (`timeout=3`)
# whose name a spec uses for other things too.
NUMBER = r"\d+(?:_\d{3})*(?:\.\d+)?(?:[eE][+-]?\d+)?"
NAMED_NUMBER = re.compile(
    r"(?m)(^[ \t]*(?:(?:export|const|let|var|final|static)[ \t]+)?(?:self\.)?[\"']?)?(?<![A-Za-z0-9_-])"
    r"(([A-Za-z_][A-Za-z0-9_]*)[\"']?[ \t]*(?::[ \t]*[A-Za-z_][\w.\[\]]*[ \t]*)?[:=][ \t]*(" + NUMBER + r"))(?![A-Za-z0-9_.])")
SPEC_NUMBER = (r"(?<![A-Za-z0-9_.§#/,-])(\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][+-]?\d+)?)"
               r"\s*(?:kHz|Hz|MHz|GHz|ms|s|GB|MB)?(?![A-Za-z0-9_]|[.,/-]\d)")

def number(text):
    return float(text.replace("_", "").replace(",", ""))

def name_words(name):
    return [word.lower() for word in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)]

def named_numbers(text):
    """name -> [(label, value text)] in order."""
    found = collections.defaultdict(list)
    for match in NAMED_NUMBER.finditer(text):
        words = name_words(match[3])
        if len("".join(words)) >= 3 and (match[1] is not None or len(words) > 1):
            label = match[2] if re.match(r"\w+\s*=", match[2]) else match[3] + ": " + match[4]
            found[match[3]].append((label, match[4]))
    return found

def spec_says(name):
    """says(line, value): the line puts the name, in any spelling, right beside that number."""
    words = name_words(name)
    last = words[-1]
    if len(last) > 3 and last.endswith("s") and not last.endswith("ss"): last = last[:-1]
    spelled = (r"(?<![A-Za-z0-9_-])" + r"[\s_-]*".join(re.escape(word) for word in words[:-1] + [last])
               + r"s?(?![A-Za-z0-9_])")
    forms = [re.compile(spelled + r"[^0-9,;<>≤≥~↑↓]{0,24}?" + SPEC_NUMBER, re.I),
             re.compile(SPEC_NUMBER + r"[^0-9,;:|.()]{0,8}?" + spelled, re.I)]
    return lambda line, value: last in line.lower() and any(
        number(match[1]) == value for form in forms for match in form.finditer(line))

def call_argument(content, name, value):
    """Whether every line of the file opening with this name and number is a call's argument on a
    line of its own (`    timeout=3,` inside `fetch(...)`). A default in a `def` is not one."""
    code = re.sub(r"\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|#[^\n]*", lambda match: " " * len(match[0]), content)
    def argument(match):
        start = match.start(1)
        if not re.match(r"[ \t]*" + name + r"[ \t]*=[ \t]*" + re.escape(match[4]) + r"[ \t]*,[ \t]*(?:\r?\n|$)", code[start:]): return False
        depth = 0
        for at in range(start - 1, -1, -1):
            if code[at] in ")]}": depth += 1
            elif code[at] in "([{" and depth: depth -= 1
            elif code[at] in "([{":
                before = code[code.rfind("\n", 0, at) + 1:at]
                return code[at] == "(" and bool(re.search(r"[\w)\]]$", before)) and not re.search(r"\b(?:def|function)\b[^()]*$", before)
        return False
    places = [match for match in NAMED_NUMBER.finditer(content)
              if match[1] is not None and match[3] == name and number(match[4]) == value]
    return bool(places) and all(argument(match) for match in places)

def main():
    deadline = time.monotonic() + deadline_ms() / 1000
    def run_bounded(command, cap):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            return subprocess.run(command, capture_output=True, text=True,
                                  timeout=min(cap, remaining))
        except Exception:
            return None

    mode = os.environ.get("SSN_MODE", "stdin")
    fmt = os.environ.get("SSN_FORMAT", "claude-json")
    cwd = os.environ.get("SSN_CWD") or os.getcwd()
    session, told_to, told_once, targets = "", "", False, []
    if mode == "cli":
        records = [(os.environ.get("SSN_FILE", ""), os.environ.get("SSN_OLD", ""), os.environ.get("SSN_NEW", ""))]
    else:
        try:
            data = json.load(sys.stdin)
            if not isinstance(data, dict) or data.get("hook_event_name") != "PostToolUse": quiet_exit()
            cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else cwd
            tool_input = data.get("tool_input")
            if not isinstance(tool_input, dict): quiet_exit()
            records = direct_records(tool_input)
            records.extend(walk(tool_input))
            session = data.get("session_id")
            if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", session): session = ""
            agent = data.get("agent_id")
            told_to = session + ("." + hashlib.sha256(str(agent).encode("utf-8")).hexdigest()[:8] if session and agent else "")
            told_once = data.get("told_once") is True
            if agent: session = ""  # a subagent's edit under its parent's session id
        except SystemExit:
            raise
        except Exception:
            quiet_exit()

    utility_dirs = []
    def utility(name):
        """The first copy of utilities/<name>: beside this hook, else the installed harness's."""
        if not utility_dirs:
            local_utils = os.path.normpath(os.path.join(os.environ.get("SSN_HOOK_DIR", ""), "..", "utilities"))
            fallback_home = ""
            if not os.path.isfile(os.path.join(local_utils, "artifact-root.sh")) or not os.path.isfile(os.path.join(local_utils, "artifact_reader.py")):
                agent_home_script = os.path.join(local_utils, "agent-home.sh")
                if os.path.isfile(agent_home_script):
                    found = run_bounded([agent_home_script], 3)
                    if found and found.returncode == 0: fallback_home = found.stdout.strip()
                if not fallback_home:
                    fallback_home = os.environ.get("AGENT_HOME", "")
            utility_dirs.append(local_utils)
            if fallback_home:
                utility_dirs.append(os.path.join(fallback_home, "utilities"))
        return next((os.path.join(u, name) for u in utility_dirs if os.path.isfile(os.path.join(u, name))), "")

    root_cache = {}
    def root_for(start):
        root = root_cache.get(start)
        if root is None:
            resolver = utility("artifact-root.sh")
            for probe in (start, cwd):
                if not resolver: break
                resolved = run_bounded([resolver, probe], 5)
                if resolved and resolved.returncode == 0 and resolved.stdout.strip():
                    root = os.path.abspath(resolved.stdout.strip()); break
            root_cache[start] = root or ""
        return root

    prd_cache = {}
    def prds_of(root):
        """The current spec's prd.md files as real paths, asked once; None without an answer."""
        if root not in prd_cache:
            found = run_bounded([sys.executable, utility("artifact_cutover.py"), "resolve-legacy",
                                 "--artifact-root", root, "--prd-candidates"], 5)
            prd_cache[root] = found.stdout.splitlines() if found and found.returncode == 0 else None
        return prd_cache[root]

    # The two once-per-session notes. A registered worker's branch and spec come with its assignment.
    gate = state = None
    if session:
        try:
            sys.path.insert(0, os.path.dirname(utility("route_presence_gate.py")))
            import route_presence_gate as gate
            from dispatch_contract_roots import state_root
            if gate.exempt_session(os.environ): gate = None
            else:
                state = str(state_root(os.environ))
                targets = [str(gate._real(path, gate._real(cwd, gate.Path("/"))))
                           for path in gate.write_targets(data.get("tool_name"), tool_input) or []]
        except Exception:
            gate, targets = None, []

    def notice_record(key, who=None):
        name = (who or session) + "__" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        return os.path.join(state, "edit-notices", name)

    def row_record(filename, hit):
        """Where this session's (a worker's or subagent's own) record of a shown spec line is, or ""."""
        nonlocal state
        try:
            if told_to and state is None:
                sys.path.insert(0, os.path.dirname(utility("dispatch_contract_roots.py")))
                from dispatch_contract_roots import state_root
                state = str(state_root(os.environ))
            return notice_record("\0".join(("row", filename, hit[2], hit[3])), told_to) if told_to else ""
        except Exception:
            return ""

    def claim(key, path=None):
        """The record's path when this call made it; one of several parallel edits wins."""
        path = path or notice_record(key)
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return path
        except OSError:
            return ""

    def git(top, *args):
        result = run_bounded(["git", "-C", top, *args], 3)
        return result.stdout.strip() if result and result.returncode == 0 else None

    def merged(top, branch, base):
        """Every commit of the branch is in the base and its tip is finished work: it came in by a
        merge, or the branch committed it itself. A branch just started from any commit is not."""
        if git(top, "merge-base", "--is-ancestor", "HEAD", base) is None: return False
        last = git(top, "log", "-g", "-1", "--format=%gs", "refs/heads/" + branch, "--") or ""
        if last.startswith("branch: Created from") and not last.endswith("origin/" + branch): return False
        newer = (git(top, "rev-list", "--first-parent", "--parents", base, "^HEAD") or "").splitlines()
        if newer and newer[-1].split()[1:2] != [git(top, "rev-parse", "HEAD")]: return True
        return last.startswith("commit")

    def branch_note():
        for target in targets:
            path = gate.Path(target)
            top = gate._work_tree(path)
            if top is None or gate._artifact_path(path, top): continue
            top = str(top)
            branch = git(top, "symbolic-ref", "-q", "--short", "HEAD")
            default = (git(top, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD") or "").partition("/")[2]
            key = "branch\0" + top + "\0" + (branch or "")
            if not branch or branch in (default, "main", "master") or os.path.exists(notice_record(key)): continue
            for name in [default] if default else ["main", "master"]:
                for ref, base, fetch in (("refs/remotes/origin/" + name, "origin/" + name, "git fetch origin && "),
                                         ("refs/heads/" + name, name, "")):
                    if not merged(top, branch, ref): continue
                    if git(top, "check-ignore", "-q", "--", target) is not None or not claim(key): return ""
                    return ("# 🔗 Finished branch — '{}' is already merged into {}. Move this work to a new branch before "
                            "going on (uncommitted edits come along; if git refuses, stash them first): {}git switch -c <new-slug> {}").format(branch, base, fetch, base)
        return ""

    def spec_note():
        for target in targets:
            if os.path.splitext(target)[1].lower() in prose_ext: continue
            root = root_for(os.path.dirname(target))
            if not root or gate._within(gate.Path(target), gate.Path(root)): continue
            if not any(os.path.isdir(os.path.join(root, *part)) for part in (("spec",), ("shared", "spec"))): continue
            # The names hooks/spec-read-marker.sh writes: <session>__<project>[__<component>].
            read = os.path.join(state, "spec-grounding", session + "__" + re.sub("[/ ]", "_", os.path.dirname(root)))
            if os.path.exists(read) or glob.glob(glob.escape(read) + "__*"): continue
            record = claim("spec\0" + root)
            if not record: continue
            prds = prds_of(root)
            if prds is None: os.unlink(record)  # not answered in time: the next edit asks again
            if not prds: continue
            holder = os.path.basename(os.path.dirname(prds[0]))
            shown = prds[:1] if holder == "spec" or holder.startswith("rrev_") else prds[:3]
            more = " (+{} component specs)".format(len(prds) - len(shown)) if len(prds) > len(shown) else ""
            return "# 🔗 Spec found — this project has a spec: {}{}. Read it now and check this edit against it".format(", ".join(shown), more)
        return ""

    branch_line = ""
    def finish(body=""):
        text = "\n".join(line for line in (branch_line, spec_note(), body) if line)
        if text and fmt == "text": print(text)
        elif text: print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}, ensure_ascii=False))
        quiet_exit()

    # Resolve utilities only after cheap per-file filtering has produced candidates.
    prose_ext = {".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc", ".org"}
    token_re = re.compile(r"(?<![A-Za-z0-9_])(?:[A-Z][A-Z0-9_]*-\d+|v\d+(?:\.\d+)*|\d+(?:\.\d+)?\s*(?:kHz|Hz|MHz|GHz|ms|s|GB|MB)|[A-Za-z_][A-Za-z0-9_]*\s*=\s*(?:[A-Za-z_][A-Za-z0-9_.-]*|\d+(?:\.\d+)?)|[A-Za-z_][A-Za-z0-9_]{2,})(?![A-Za-z0-9_])")
    branch_line = branch_note()
    if not records: finish()
    stop = {"def","for","pass","return","self","the","and","not","import","from","class","true","false","none","null","eof","this","that","with","print","range","function"}
    old_by_file, new_by_file, numbers = {}, {}, {}
    for path, old, new in records:
        if not path or not isinstance(old, str) or not isinstance(new, str): continue
        absolute = os.path.abspath(path if os.path.isabs(path) else os.path.join(cwd, path))
        if os.path.splitext(absolute)[1].lower() in prose_ext: continue
        new_by_file.setdefault(absolute, set()).update(token_re.findall(new))
        after = named_numbers(new)
        for name, before in named_numbers(old).items():
            for (label, was), (_, now) in zip(before, after.get(name, [])):
                if number(was) != number(now): numbers[(absolute, label)] = (name, number(was), number(now), now)
        values = old_by_file.setdefault(absolute, [])
        for token in token_re.findall(old):
            if token in values or token.lower() in stop: continue
            structured = "=" in token or "-" in token or re.fullmatch(r"v\d+(?:\.\d+)*", token) or re.fullmatch(r"\d+(?:\.\d+)?\s*(?:kHz|Hz|MHz|GHz|ms|s|GB|MB)", token)
            if token[:1].isalpha() and len(token) < 3 and not structured: continue
            if token[:1].isalpha() and not structured and token.islower() and "_" not in token and not any(c.isdigit() for c in token): continue
            values.append(token)
    removed_by_file = {
        path: [token for token in values if token not in new_by_file.get(path, set())]
        for path, values in old_by_file.items()
    }
    max_tokens, max_hits = safe_cap("SPEC_SYNC_TOKENS", 12), safe_cap("SPEC_SYNC_HITS", 8)
    if not max_tokens or not max_hits: finish()
    if told_once: max_tokens *= 5  # git names every uncommitted change of the file, not this command's alone
    candidates, changed = [], []
    for path, values in removed_by_file.items():
        try:
            with open(path, encoding="utf-8") as stream: content = stream.read()
            available = [v for v in values if not re.search(r"(?<![A-Za-z0-9_])" + re.escape(v) + r"(?![A-Za-z0-9_])", content)]
        except Exception:
            content, available = "", values
        kept = {(name, number(value)) for name, pairs in named_numbers(content).items() for _, value in pairs}
        changed.extend((path, label) for (where, label), (name, was, now, _) in numbers.items()
                       if where == path and (name, was) not in kept
                       and not (len(name_words(name)) == 1 and call_argument(content, name, now)))
        candidates.extend((path, token) for token in available)
    # What the edit removed keeps its order and both caps; changed numbers only add to it.
    searches = [(path, token, None) for path, token in candidates[:max_tokens]]
    searches += [(path, label, numbers[(path, label)]) for path, label in changed[:max_tokens]]
    if not searches: finish()

    reader = utility("artifact_reader.py")
    spec_cache = {}
    def spec_for(root):
        """The spec's folder and its (file, name to show) pairs. A shared revision holds only the
        files it changed and leaves the rest in earlier ones: there the prd.md files are asked for."""
        if root in spec_cache: return spec_cache[root]
        shared, writing = os.path.join(root, "shared", "spec"), os.environ.get("AGENT_ARTIFACT_CYCLE_DIR")
        if os.path.isdir(shared) and not (writing and os.path.isdir(os.path.join(writing, "artifacts", "spec"))):
            spec_cache[root] = shared, [(prd, prd) for prd in prds_of(root) or []]
            return spec_cache[root]
        found, files = None, []
        if reader:
            try:
                result = run_bounded([sys.executable, reader, "spec-dir", "--artifact-root", root], 5)
                if result and result.returncode == 0:
                    value = json.loads(result.stdout)
                    if isinstance(value, dict) and isinstance(value.get("path"), str): found = value["path"]
            except Exception:
                found = None
        else:
            legacy = os.path.join(root, "spec")
            if os.path.isfile(os.path.join(legacy, "prd.md")) or os.path.isfile(os.path.join(legacy, "pipeline_state.yaml")):
                found = legacy
        if found:
            files = sorted(f for f in glob.glob(os.path.join(found, "**", "*.md"), recursive=True) if "_internal" not in os.path.relpath(f, found).split(os.sep))
        spec_cache[root] = found, [(f, os.path.relpath(f, root)) for f in files]
        return spec_cache[root]

    line_cache = {}
    def lines_of(filename):
        if filename not in line_cache:
            with open(filename, encoding="utf-8", errors="replace") as stream: line_cache[filename] = stream.readlines()
        return line_cache[filename]

    hit_rows, records_of_rows, seen, found_in_time = [], [], set(), False
    for path, token, change in searches:
        if change:  # the time this takes must not drop the rows found before it
            if deadline - time.monotonic() <= 0: break
            found_in_time = True
        root = root_for(os.path.dirname(path))
        spec_dir, files = spec_for(root) if root else (None, [])
        if not spec_dir: continue
        try:
            if os.path.commonpath([path, os.path.abspath(spec_dir)]) == os.path.abspath(spec_dir): continue
        except ValueError:
            continue
        name, was, now, written = change or ("", None, None, "")
        says = spec_says(name) if change else None
        for filename, shown in files:
            try:
                hit = None
                for row, line in enumerate(lines_of(filename), 1):
                    if token in line and re.search(r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])", line):
                        hit = (shown, row, token, line.rstrip().strip()); break
                    if says and hit is None and says(line, was) and not says(line, now):
                        hit = (shown, row, token + " → " + written, line.rstrip().strip())
                if hit and hit not in seen:
                    seen.add(hit)
                    record = row_record(filename, hit)
                    if told_once and record and os.path.exists(record): continue
                    hit_rows.append(hit); records_of_rows.append(record)
                if len(hit_rows) >= max_hits: break
            except Exception:
                continue
        if len(hit_rows) >= max_hits: break
    if not hit_rows or not (found_in_time or deadline - time.monotonic() > 0): finish()
    for record in filter(None, records_of_rows): claim("", record)
    rows = ["  {}:{}  «{}»  {}".format(rel, line, token, text if len(text) <= 120 else text[:117] + "...") for rel, line, token, text in hit_rows]
    body = ("# 🔗 Spec synchronization nudge — the edit may conflict with the spec lines below\n"
            "Values or identifiers removed by the edit still appear in the spec. Review the corresponding synchronization as part of this change:\n" + "\n".join(rows))
    finish(body)

try:
    main()
except BaseException:
    pass
PY
)

if [ "$#" -gt 0 ]; then
  FILE=""; OLD=""; NEW=""; CWD="$PWD"; FORMAT="text"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --file) [ "$#" -ge 2 ] || { echo "spec-sync-nudge: --file requires a path" >&2; exit 64; }; FILE=$2; shift 2 ;;
      --old) [ "$#" -ge 2 ] || { echo "spec-sync-nudge: --old requires a value" >&2; exit 64; }; OLD=$2; shift 2 ;;
      --new) [ "$#" -ge 2 ] || { echo "spec-sync-nudge: --new requires a value" >&2; exit 64; }; NEW=$2; shift 2 ;;
      --cwd) [ "$#" -ge 2 ] || { echo "spec-sync-nudge: --cwd requires a dir" >&2; exit 64; }; CWD=$2; shift 2 ;;
      --format) [ "$#" -ge 2 ] || { echo "spec-sync-nudge: --format requires a value" >&2; exit 64; }; case "$2" in text|claude-json) FORMAT=$2 ;; *) echo "spec-sync-nudge: unknown format: $2" >&2; exit 64 ;; esac; shift 2 ;;
      -h|--help) usage; exit 0 ;;
      *) echo "spec-sync-nudge: unknown argument: $1" >&2; usage >&2; exit 64 ;;
    esac
  done
  if [ -n "$FILE" ]; then
    SSN_MODE=cli SSN_FILE="$FILE" SSN_OLD="$OLD" SSN_NEW="$NEW" SSN_CWD="$CWD" SSN_FORMAT="$FORMAT" SSN_HOOK_DIR="$HOOK_DIR" "${HEARTING_PYTHON:-python3}" -c "$NUDGE_PY" 2>/dev/null || true
  else
    SSN_MODE=stdin SSN_FORMAT="$FORMAT" SSN_HOOK_DIR="$HOOK_DIR" "${HEARTING_PYTHON:-python3}" -c "$NUDGE_PY" 2>/dev/null || true
  fi
  exit 0
fi
SSN_MODE=stdin SSN_FORMAT=claude-json SSN_HOOK_DIR="$HOOK_DIR" "${HEARTING_PYTHON:-python3}" -c "$NUDGE_PY" 2>/dev/null || true
exit 0
