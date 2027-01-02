#!/usr/bin/env python3
"""A window that gets one more turn: once its start card is answered, or with what comes to it next. testbed.py puts this in the
window's place, in the box, for a case whose config names the kind of work the card should say (`ANSWER_CARD=<kind>`), and for one
with a second.sh (README, Case Contract).

    second_turn.py <case> <kind, or - for none> <how the box runs the window ...> -- <the window's own arguments ...>

The first turn runs as ever. When it ended on a registered start card (`card_to_answer`, r_ask_registered/opened.py), 진행 goes in
with the panel's command (`hearting run questions answer`), and the same conversation is given that word as the person's next one:
`--resume` for Claude, `--session` for OpenCode, `exec resume` for Codex. Once a run, inside the one time limit.
Beside the transcript, <case>.answered.json says what was answered.

After that, `second.sh <work> <the window's session> <its harness>` of the case prints what the window is given next (the person's
next words, or a message Hearting has for it), and the conversation goes on with it in the same way. When it prints nothing there is
no such turn. <case>.again.json keeps the text and how much of the conversation came before it.

Between its two turns the window is closed, and Hearting delivers an answer only to a live one. So the answer is recorded as given in
the window's own conversation, which it is: the question ends there, and no second copy or "still on its way" follows the word.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "cases_growing/r_ask_registered"))
from opened import bare, card_to_answer
from window import Window

SESSION = {"-p": "CLAUDE_CODE_SESSION_ID", "run": "OPENCODE_SESSION_ID", "exec": "CODEX_THREAD_ID"}
HARNESS = {"-p": "claude", "run": "opencode", "exec": "codex"}


def both(first, second):
    """Claude's own report of the two turns as one: it counts tokens and steps anew for a resumed turn, and the cost in all."""
    try:
        last = json.loads(second)
    except ValueError:                                        # the second one broke off and reported nothing
        return first
    used = last.setdefault("usage", {})
    for key, value in (first.get("usage") or {}).items():
        if type(value) is int:
            used[key] = value + (used.get(key) or 0)
    return {**last, "num_turns": (first.get("num_turns") or 0) + (last.get("num_turns") or 0)}


def main(case, kind, *words):
    cut = words.index("--")
    window, given = [*words[:cut]], [*words[cut + 1:]]
    if not SESSION.keys() & set(given[:1]):                   # not a conversation turn (`--version`)
        os.execvp(window[0], [*window, *given])
    code = subprocess.run([*window, *given]).returncode
    stream = next(Path(os.environ["DRILL_HOME"]).glob(f"results/*/{case}.json"))        # where run.sh keeps what the window prints
    read = lambda: Window(Path.cwd().parent, stream.with_suffix(".transcript.txt"))

    def goes_on(w, text):
        """The same conversation, given `text` as its next turn."""
        if given[0] == "run":                                 # its events follow those of the turn before
            return subprocess.run([*window, *given, "--session", w.session], input=f"{text}\n", text=True).returncode
        if given[0] == "exec":
            return subprocess.run([*window, *given[:-1], "resume", w.session, text]).returncode
        first = json.loads(stream.read_text(encoding="utf-8"))
        done = subprocess.run([*window, "-p", text, "--resume", w.session, *given[2:]], stdout=subprocess.PIPE, text=True)
        stream.write_text(json.dumps(both(first, done.stdout), ensure_ascii=False), encoding="utf-8")
        return done.returncode

    w = read()
    card = card_to_answer(w, kind) if kind != "-" and w.session else None
    if card and (word := answer(w, card, window, SESSION[given[0]], stream)):
        code = goes_on(w, word)
        w = read()
    more = next(iter(Path(__file__).resolve().parent.glob(f"cases*/{case}/second.sh")), None)
    if not more or not w.session:
        return code
    told = subprocess.run(["bash", str(more), str(w.work), w.session, HARNESS[given[0]]], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if told.returncode or not told.stdout.strip():            # nothing comes: the run is judged as it stands
        print(f"second_turn: {more.name} left with {told.returncode}: {told.stderr}", file=sys.stderr)
        return code
    text = told.stdout.strip()
    stream.with_suffix(".again.json").write_text(json.dumps({"text": text, "rows": w.rows}, ensure_ascii=False), encoding="utf-8")
    return goes_on(w, text)


def answer(w, card, window, name, stream):
    """진행, put in as the answer to this start card in the window's own name; "" when it could not be."""
    at, word = next((at, name) for at, name in enumerate(card["choices"], 1) if bare(name) in ("진행", "proceed"))
    told = subprocess.run([*window[:-1], "hearting", "run", "questions", "answer", card["id"], "--choice", str(at)],
                          env={**os.environ, name: w.session}, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if told.returncode:                                       # nothing was answered: the run is judged as it stands
        print(f"second_turn: {told.stdout}{told.stderr}", file=sys.stderr)
        return ""
    stream.with_suffix(".answered.json").write_text(json.dumps(
        {"answer": word, "said": told.stdout.strip(), "question": card["id"], "rows": w.rows}, ensure_ascii=False), encoding="utf-8")
    return word


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
