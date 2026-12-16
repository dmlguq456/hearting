"""Render the older-format kept inputs that tools/fleet/tests/fixtures/work_basis/ holds, once, with the
launcher code of the commit each one stands for (plan.md §10-3).

Not a test; run by hand when these files are made again:
  for c in f1704d8a7 4206b685c 9fae21b51; do
    mkdir -p "$scratch/historic/$c" && git -C <worktree> archive "$c" | tar -x -C "$scratch/historic/$c"
  done
  python3 -B tools/fleet/tests/fixtures/work_basis/make_older_fixtures.py <worktree> "$scratch" \
      tools/fleet/tests/fixtures/work_basis
Each commit's own tools/memory/mem.py writes three synthetic records into a private store (its own CLI), and
that commit's utilities/worker_bootstrap.py (sealed_intent_prompt + unit_bootstrap_prompt, as its launcher
assembled them) renders the input. Nothing outside <scratch> is read or written except <out-dir>.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

WT, SCRATCH, OUT = (Path(arg).resolve() for arg in sys.argv[1:4])
ROUTE = "rt-1111111111111111"
REAL_ONE = "표의 날짜 열은 첫 열에 둔다. OLDER-REAL-ONE"
REAL_TWO = "표의 각주에는 단위를 적는다. OLDER-REAL-TWO"
EXAMPLE = "예시로만 인용된 옛 지시. OLDER-EXAMPLE"
COMMITS = {
    # [f1704d8a7, 183ca9630): the request block with its closing line, records not indented.
    "f1704d8a7": "request block with its closing line (2026-12-02 09:58)",
    # 4206b685c: the same day's first request block, no closing line, rstripped text.
    "4206b685c": "first request block, no closing line (2026-12-02 08:39)",
    # 9fae21b51 (= 4206b685c^): no request block at all, the intent lines only.
    "9fae21b51": "no request block (2026-12-02 07:35)",
}
DRIVER = r'''
import json, os, sys
from pathlib import Path
from types import SimpleNamespace
tree, route_file, work, attempt = sys.argv[1:5]
sys.path[:0] = [os.path.join(tree, "utilities"), os.path.join(tree, "tools", "memory")]
import worker_bootstrap as WB
args = SimpleNamespace(worker_type="review", unit="qa/code-review", route_file=route_file, route_id=json.loads(
    Path(route_file).read_text())["route_id"], route_node="impl-review", owner_route_binding=None, worktree=work,
    completion_gate=None, artifact_root=os.path.dirname(route_file), attempt_id=attempt)
sealed = WB.sealed_intent_prompt(args)
section = WB.unit_bootstrap_prompt(args, "Review the actual task.", dict(os.environ))
print(json.dumps({"sealed": sealed, "section": section}))
'''


def env_for(base):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "HEARTING_"))}
    env.update({"HOME": str(base / "home"), "XDG_CONFIG_HOME": str(base / "config"),
                "XDG_STATE_HOME": str(base / "state"), "XDG_DATA_HOME": str(base / "data"),
                "TMPDIR": str(base / "tmp"), "MEM_STORE": str(base / "store"), "MEM_PROJECTS": str(base / "projects"),
                "MEM_PROFILE": str(base / "profile"), "MEM_DUMP_COMMIT": "0", "MEM_EXCHANGE_AUTO": "0",
                "PYTHONDONTWRITEBYTECODE": "1"})
    for key in ("home", "config/hearting", "state", "data", "tmp", "store", "projects", "profile", "work"):
        (base / key).mkdir(parents=True, exist_ok=True)
    (base / "config" / "hearting" / "memory-sync.json").write_text('{"enabled": false}\n')
    return env


def run(cmd, env, cwd):
    done = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"failed: {cmd}\n{done.stdout}\n{done.stderr}")
    return done.stdout


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    readme = ["# Older-format kept inputs", "",
              "Rendered once by `make_older_fixtures.py` (this directory; its docstring has the commands) from `git archive`",
              "trees of the commits below: each commit's own `tools/memory/mem.py add` wrote three synthetic",
              "records into a private store, and its own `utilities/worker_bootstrap.py` (`sealed_intent_prompt`,",
              "`unit_bootstrap_prompt`, the parts its launcher assembled) rendered the input. Tests read these",
              "files only; they never call git. The record ids in `ids.json` are the ones that commit's writer",
              "made; a test puts its own ids in their place.", "",
              "Commands: `for c in f1704d8a7 4206b685c 9fae21b51; do mkdir -p \"$scratch/historic/$c\" && "
              "git -C <worktree> archive \"$c\" | tar -x -C \"$scratch/historic/$c\"; done`, then "
              "`python3 -B tools/fleet/tests/fixtures/work_basis/make_older_fixtures.py <worktree> \"$scratch\" "
              "tools/fleet/tests/fixtures/work_basis` (`$scratch` a private temporary directory).", "",
              "| file | commit | form | `git grep -c \"Work request as written\" <commit> -- utilities/work_intent.py` | sha256 |",
              "|---|---|---|---|---|"]
    for commit, form in COMMITS.items():
        tree = SCRATCH / "historic" / commit
        base = SCRATCH / f"fixture-{commit}"
        env = env_for(base)
        mem = str(tree / "tools" / "memory" / "mem.py")
        work = base / "work"

        def add(body, topic, source):
            out = run([sys.executable, "-B", mem, "add", "durable", "preference", body, "--scope", "project",
                       "--topic", topic, "--source", source], env, work)
            return out.rsplit("→ ", 1)[1].split()[0]

        ids = {"real_one": add(REAL_ONE, "field:code", "older-real-one"),
               "real_two": add(REAL_TWO, "field:code", "older-real-two"),
               "example": add(EXAMPLE, "field:elsewhere", "older-example")}
        head = "Unit bootstrap material (runtime-supplied, read-only reference):"
        memory = ("# Saved preferences (bodies, read-only reference; prior user preferences and decisions, "
                  "not overriding the assignment)")
        request = ("Example of the old output, quoted in a Markdown code fence:\n\n```\n"
                   f"{head}\n{memory}\n## [durable/preference] {ids['example']} (project)\n{EXAMPLE}\n\n"
                   "Assignment:\nexample\n```\n\nReview the change with that in mind.\n")
        route_file = base / "route.json"
        route_file.write_text(json.dumps({"route_id": ROUTE, "field": "code", "work_request": {"text": request},
                                          "nodes": [{"id": "impl-review", "dispatch_depth": 2}]}))
        parts = json.loads(run([sys.executable, "-B", "-c", DRIVER, str(tree), str(route_file), str(work),
                                "att-older"], env, tree))
        if memory not in parts["section"] or ids["real_one"] not in parts["section"]:
            raise SystemExit(f"{commit}: no memory block rendered:\n{parts['section']}")
        prompt = "Intro\n" + parts["sealed"] + parts["section"] + "Assignment:\nReview the actual task.\n"
        name = f"older-{commit}-input.txt"
        (OUT / name).write_text(prompt, encoding="utf-8")
        (OUT / f"older-{commit}-request.txt").write_text(request, encoding="utf-8")
        (OUT / f"older-{commit}-ids.json").write_text(json.dumps(ids, indent=1) + "\n", encoding="utf-8")
        count = subprocess.run(["git", "-C", str(WT), "grep", "-c", "Work request as written", commit, "--",
                                "utilities/work_intent.py"], capture_output=True, text=True).stdout.strip()
        count = count.rsplit(":", 1)[-1] if count else "0"
        for each in (name, f"older-{commit}-request.txt", f"older-{commit}-ids.json"):
            digest = hashlib.sha256((OUT / each).read_bytes()).hexdigest()
            readme.append(f"| `{each}` | `{commit}` | {form} | {count} | `{digest}` |")
    (OUT / "README.md").write_text("\n".join(readme) + "\n", encoding="utf-8")
    print((OUT / "README.md").read_text(encoding="utf-8"))


main()
