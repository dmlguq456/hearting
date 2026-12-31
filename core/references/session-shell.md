# Optional session shell

**Optional session shell.** Hearting may wrap an interactive native terminal
with a shared status line and an expanded session block. New global installations enable
this feature by default for Claude, Codex and OpenCode. Updates preserve existing
choices, including an absent policy on older installations. Use `hearting session
shell disable` to restore native launch behavior, or `hearting session shell
enable` to enable it again. Noninteractive commands
and an unavailable shell runtime execute the original CLI without starting a
second native session. Herdr, cmux and tmux remain optional attachments.

**Left stays in the conversation.** In a wrapped Codex chat the shell ignores
plain Left on an empty prompt and hides the corresponding agents hint. Use
`/agents` to switch deliberately. Draft editing, modified arrows, pastes and
menus keep their keys. When editing may still be in flight the shell sends
one Left repeat (CSI 1;1:2 D). Codex moves its own caret for that event but
opens the agents overview only on a press. This leaves the draft decision
with Codex even when typing and erasing were painted in one frame.
The shell allows up to 100 ms between fragments of a possible Left key in
an empty Codex prompt. A lone Escape then passes through once. The shell
reads the native composer without changing Codex's keymap, shared server
or update settings. The Claude Code installer
already defaults `leftArrowOpensAgents` to false when unset. OpenCode
keeps its own bindings.

A wrapped pane is its native session's seat. The one attachment whose PTY owner
(with its exact birth) leads the pane's foreground names the native process and
session; retire, session tidy and agent discovery use that join once instead of
re-proving it per step. Draft, form and footer judgments read the native screen
the host parses, not the framed pane, and the host's lifecycle state stands in
where a runtime keeps no turn record of its own. The seat is exiting, not gone,
until its PTY owner leaves the pane. A native that starts with no session (OpenCode
on its home route, a new Codex before its first message, Claude until its start
hook) is published at once as session `-`, which no session lookup can match; the
start hook replaces it, and when OpenCode returns to its home route the seat is `-`
again. A Codex or Claude `-` seat claims no session: the native's own record still
names one, window readers (handoff, watch, retire) read it as with no seat, only a
footer that names a thread decides for it, and a new Codex's first input joins this
seat (its native must be the thread's owner, its own screen is read).
Protections stay: an empty composer and idle turn before any input, Codex input
only to the thread the TUI currently selects, Claude's own record naming the
attachment's session, and no seat for a service or registered worker.

The delivery address is the exact `(harness, native session ID)`, never a pane
or a display tag. A Fleet tag selects that identity once; subsequent tag or
attachment changes cannot retarget a retained message. The shell publishes its
current native selection and process birth through the existing session record.
An idle wake requires the same live identity, an empty composer, no open form,
and an unchanged input generation. Human drafts and concurrent typing survive
the operation. A judged key typed into a shell seat's pane (a tidy `/compact`,
a continue) goes in only while the host's screen answer says the outer keys
reach native; with settings, the Fleet explorer or the question popup open,
or no answer, there is no screen to type into. Only a raw relay reads the pane
itself. Reading that screen and typing into it ask the same `focused` answer;
reading a trust reason only reads it and its ingress, and never picks a trust
answer. A window started on v4.18.5–v4.18.8 runs a host whose `focused` stays
false with the Fleet explorer open, so there a tidy or continue key can go in
while the explorer is open; restarting the window brings a host that refuses
it. A host without the `screen` answer gets no typed key, the same skip, card
kept, as before. A manual tidy's `/compact` waits for an open shell screen to
close inside its booking's expiry; its other refusals are not retried by a new
wait and end `skipped` with its card kept. An automatic one is judged again only while
its card request is still pending, and a refusal after the card was accepted
ends `unverified`/`compact-pending` for that work span (the next idle is
`not-rearmed`, the card stays). Keyboard bytes remain ordered behind the admitted paste and its
Enter, and are released once Enter is written even if a lifecycle callback is
lost. That transport boundary never acknowledges peer consumption.
The launcher retains the PTY master and original native process outside the
display worker. VT, scratch-display, layout and display-host failures degrade
to a plain relay of that same process; they never restart the CLI or request
manual recovery. A draw failure's relay first gives the outer terminal back the
native's own modes (11-26): what the host turned on for itself (bracketed paste
while the question popup had the keys, the panel's mouse) goes off, and what the
native asked for stays. Normal key bytes still go directly from the display worker
to the same PTY, without an extra broker hop.
A running window follows a new install without restarting its CLI. Each
display host compares the installed link it was started from
(`HEARTING_SHELL_HOST_PATH`, never resolved, including the Herdr hint's re-exec of the
entry) with its own resolved file; it
notices a change from a watch on the link's directory and at each idle
transition, with no timer; a successor that took over keeps the same watch. A look that
ends without asking is not lost: a reason that comes during a look is taken up when it ends, and
the second's pause after an attempt that ended unsafe (or a reading the backend did not answer)
ends in one more look. While a newer host is installed and not yet taken,
the tidy-notice slot shows one lowest-priority line (`session_shell.upgrade_pending`, dim and
without `⚠`, as a notice that leaves the person nothing to do), never over another notice, and nothing else on the screen changes.
A popup stands over the window: the panel under it keeps its notice slot.
The shell reads the mouse, so it is also what selects text in a popup: a drag over the popup's words
(never its frame) is copied on the release, to the outer terminal's clipboard with OSC 52 as in the native
area, and two presses take the link or path under them whole, over the rows it was cut onto. A question's
words are copied as they were asked, its folds undone; other popups' folded prose keeps its rows. A press on
a popup's words therefore acts on its release, and a drag presses nothing.
The host asks the PTY owner for a successor only at a safe moment: idle, an
empty composer, no open form, no popup, settings,
Fleet explorer or panel focus, and no delivery, held bytes, paste, drag or
action worker. A question waiting on the panel does not hold it (the new host draws the
QUESTIONS box again and the same keys answer it); one being answered does, by the panel focus or a popup. Keys that reached native since the last submitted turn leave the
composer unproven (an erased draft, a form answered with Enter, a local command such
as `/model` whose menu opened and closed, history-scroll keys, a turn stopped without
a stop callback) until the native has painted after them and a reading at least two
seconds after the last of them sees that newer screen idle with an empty composer;
delivery readiness settles them the same way. The two seconds are compared at a reading
that comes anyway (a courier pass's status, an idle transition), never waited for: right
after a person's Enter the composer is empty before that turn's prompt callback comes, and
a slow native repaints its old screen before the keys' own. A draft or form on that screen
keeps them unproven. Keys and reports that cannot put a character into an empty composer
(a lone Esc, Left, Home and page keys, a click the native reads, the terminal's own
replies), when nothing else came since the composer was last seen empty, owe no repaint:
they change nothing on screen, so after their two quiet seconds the reading alone settles
them (11-16: a window kept messages for hours after an Esc). So with any key that only changes what
already shows, or whose effect is not known (Backspace, Enter, Right, Down, Ctrl-Q, Alt+letter):
over an empty composer the native paints nothing after it (12-23). A typed character, a paste, a new
line, or a key that brings a whole text back (Up, Ctrl-P, Ctrl-R, Ctrl-Y, Ctrl-V, an undo, the Ctrl-S that gives a draft back) waits for the
native's next paint or submitted turn; a focus report is no key and restarts no quiet time.

What proves the box empty after such keys is the screen, never the time that passed (12-22: `?`
and Esc, or a draft and Ctrl-C, left an empty box "maybe a draft" until the window's next prompt,
and a retire and four messages waited for it). The box is found first, from its first row to its
closing rule, footer or border, in all three harnesses alike. Anything that shows in it besides the
native's own placeholder is a draft, whatever the caret and the keys say; a box with an end missing
is not read. After a key or a click the caret has to stand in that box: OpenCode's focus can leave the
composer while it still reads empty (a dialog such as `/models` over the transcript, its terminal
pane), and there every key and click since the last submitted turn counts.

**A message, and the hand-over to a newer host, ask nothing more: a box where nothing shows is empty.**
They lose nothing that does not show (measured 12-23 on the real Claude 2.1.356): blanks go in with
the message, and a draft Claude's Ctrl-S put away comes back into the box after the message's Enter,
as after the person's own; from then on it shows, and holds the window. Before, a key of unknown
effect or a Ctrl-S over an empty box kept such a window out of reach until its person's own next
prompt, and two windows kept most of three days' late messages.

**Closing the window (a retire) loses what stands there unseen, so it still tells a draft of blanks
from nothing** (`status.unseen`, the host's `retire-keys`): by the native's own faint placeholder,
which only an empty box has, or by the caret on the first cell of a one-row box, since it stands after
everything typed. So the clearing key need not be known. A caret that was moved back (Left, Home, Up, a
click) or a key of unknown effect may have left blanks right of it; the host keeps only that from the
keys (`composer-keys.cjs`), and such a box stays unproven until it is emptied again or a turn takes it.
An Enter on blanks alone and Ctrl-J submit nothing in any of the three, so neither ends that doubt. A
draft Claude's Ctrl-S put away keeps the window open as long as Claude says so over the box, or no
Enter that sent a text has given it back; a background task's turn does not. (OpenCode keeps its
stashed prompts in a file that outlives the window.)

A held message says why in the receiving host's word: `draft` only for a text in the box,
`input-unknown` when no whole box shows or the keys go elsewhere, which closing that view or dialog
ends. Its record keeps the first reason beside the last one, and what the reading had beside the text
(`saw`: keys since the last turn, their doubt, where the caret stood), never a typed character. For
delivery a Claude session record that says `shell` (the turn ended while a background shell
it started still runs) is at rest as `idle` is; tidy and Fleet read that record as before.
A start or selection (a resume picker's Enter, `/clear`,
OpenCode's plugin reload), or OpenCode's return to its home route (`/new`: its deselect),
counts the bytes up to the last Enter as submitted, as delivery readiness does; keys after
that Enter are settled as above. A window with no selected session (OpenCode on its home
route) reads its own composer only to take its first input (the host asks nothing else about
input there), by the same caret after a click or keys;
OpenCode's plugin reload (deselect, then select of the
same session, no keys between) keeps an open popup. The owner starts the successor from the same installed path. The old host stops
reading, withdraws its binding and writes a private seed: the native screen
with every line above the viewport, cursor, modes, scroll region and display
state. The successor restores it, takes the same `control.sock` path by an
atomic rename, registers, paints only the differences, and reads the PTY and
keyboard only after the owner commits the switch. The native process, its
conversation, the draft and pending deliveries stay; success shows nothing. A
failure or timeout before the commit resumes the old host as it was (its
display is painted whole once, and the successor's stderr never reaches the
terminal), and keys
typed meanwhile wait in the terminal buffer for whichever host reads next. An old
host that loses its own display while frozen falls to the plain relay and ends its
side of the hand-over channel, so the owner drops the successor before it reads;
a `retire` that was already sent still ends that host. The PTY and the keys never
have two readers.
After three failures toward one installed file the window stops asking and
keeps the waiting line. When the seed cannot carry the lines above the viewport
(over 8 MiB, or their serialization fails), the switch still happens with the
visible screen and shows `session_shell.upgrade_scrollback` until the next
submitted prompt; an unreadable scroll region keeps the old host. What a person
scrolls back to is native's own history view (same process) or the outer
terminal's history from before the shell entered the alternate screen, which
neither host leaves. A raw relay window is not revived. The protocol version is
`HEARTING_SHELL_SUCCESSION`; the PTY owner never changes during a window's life,
so a later host speaks the version of the owner that started it or does not
succeed. A window started before this protocol (v4.20.0 and earlier) is reopened
once; later installs need no reopen. The host sees the install through the link
rather than a signal from the installer, so no install path has to find live
windows; where the link's directory cannot be watched, only the idle check
remains.
A session reopened under the same native session ID (Claude `--resume`, Codex
`resume`, OpenCode `-s`; a sidless `--continue`/`--last` resolves its ID from the
native process the entry launched) takes back the routes it left running. The
one caller is this shell's entry (`utilities/session-shell/entry.py`): every
harness's window passes through it when the window opens, and a reopening
command there detaches `utilities/session_route_resume.py run` without waiting
for it — never the SessionStart hook's tail (its 5-second limit cancelled the
takeover whenever many windows reopened together, and Codex's hook runs only at
the first turn), the steward's periodic resume pass, or a harness-specific
resume report. The detached `run` does the lookup and the once-per-resume mark
itself, then runs `capability-route.py start --route` for every route this
session's route-chain ledger names whose file exists, has no outcome, and has
work this session launched still open in the dispatch registry: the latest
owner attempt is `open`/`running` (a route without an owner: any of its
attempts). Oldest first, this is the start a person used to run by hand, so a
live owner is reused, a dead one is replaced, and the existing gates still
refuse. A route that was only composed, or whose owner ended (`done`, `killed`,
`cancelled`), waits for a person's own `start`. Each result is kept under the
session state's `route-resume/`. Only the last started route's receipt reaches
the next prompt; the others show in the panel and Fleet. Resume aliases are a
display join and are not read. The same detached `run` has Herdr told which
conversation a reopened Codex window shows, once, because its hook runs only at
the first turn: the command's ID is reported when Codex itself confirms that the
window shows it, and the hook's later report wins. A window that moved on before
its first turn, and one whose command names no ID, stays unknown. After a
`/fork` before the first turn no hook report follows, so Herdr keeps showing the
original ID even once the fork has had a turn; the handoff, the retire and the
recovery save read such a window as unknown. An automatic display switch keeps the native
process and needs none of this.
During an admitted paste, its delayed Enter and held human bytes belong to the
retained PTY owner. The display publishes a held count only after those bytes
are retained outside its own memory. Input returns to the direct path after
the owner drains that transaction; host death cannot discard or replay it.
Unknown readiness retains the existing pending delivery. Select
one verified transport for a message; an uncertain submission never triggers
an alternate send. Codex keeps its native queue and exact receive evidence.
Native start, prompt and turn-completion callbacks update display identity and
state for Claude and Codex alike; they never replace the Codex queue with input.
The native callback supplies its session ID before a passive registry may exist.
Its nearest verified native process and birth must still belong to this wrapped
terminal; a worker or service callback cannot select another terminal's session.
A registered worker does not hold the attachment at all: every worker launch,
in every harness, leaves the launching window's `HEARTING_SHELL_*` values out of
the worker's environment, and the person's window keeps them. The same rule
(`utilities/environment_inheritance.py`) holds for the model an attempt's
summary owner runs, for the Claude capacity probe, and for the models of the
work-start prior-art scan and the sealed-cycle review and campaign title. It also
holds for the OpenCode 1 login lookup (`auth list`).
For a shared Codex daemon callback, reuse the native MCP origin's live TUI
PID/thread proof and its current unique selection. Read the attachment only
from that TUI's own initial environment; never inherit the daemon's first
client socket. Its PID/birth and exact wrapped PTY checks still apply. After
`/resume`, retained roots are membership, not selection. The existing strict
native footer judgment may select one of those roots from two unchanged raw
PTY viewport observations, joined to that same live TUI's fresh native origin.
The host frame and that judgment accept the same footer forms, including
Codex 0.163's status line with no help row and the rows Codex 0.177 wraps a
status line over in a narrow window, joined back into one row. The frame marks
only a standing location menu as refused; any other screen it cannot read goes
back empty and leaves the answer to the native proof. It keeps every whole or
clipped thread-id of an accepted row in place and drops nothing, so whether ids
repeat or conflict is decided once, by that judgment. Two conditions now admit
a root that was refused before, both only when the exact process-native proof
names that same thread: a repaint between the two reads (same rows and input
epoch, only the revision advanced), and a membership lookup that returns
nothing. An empty lookup does not tell a TUI without a daemon from a failed
observation, so it is never the ground; the independent native proof is.
One window has neither proof: while a thread's turn runs, its hooks included,
Codex 0.180 does not move the thread's origin, so a window reopened with it then
is never named and the origin stays a port nobody holds. A complete reading that
says so, the thread ID in the command that reopened the window and the same
footer in both reads together select it, a repaint between them included. A
second window reopened with that thread, another ID in the footer, or a footer
that cannot be read leaves it unknown. No start hook runs in such a window: the
first prompt or stop that proves its thread selects the `-` seat.
This reuses the existing attachment and selection event; projected status text,
model/context telemetry and an arbitrary screen UUID never supply authority.
Unknown, conflicting, worker, remote or changed evidence grants no attachment or input.
Preserve native shared startup: do not insert a footer configuration override
that silently selects embedded mode. Existing explicit native modes keep
their own behavior and the existing pending queue semantics.

Startup uses the running display host's Node ABI to validate the existing
prepared assets, without an auxiliary Node version probe. Native execution
retains the existing display-ready boundary, exact binding and same-child
input/relay ownership.

The approved v3.3 shell opens as a right Hearting work panel (left by choice,
or under the native area by choice). Spec E9 rule 49 folds and unfolds it: the
fold button `▾` at the right end of the panel's last row inside folds it (11-16, the person:
"접는게 하단 접힘인데, 여전히 화살표가 우측이고, 위치 자체도 직관적이지 않음": it points where the panel
folds to, the strip under the native area, in every placement, and stands where the strip's `▴`
opens it again, so folding and opening are one place). Folded there is one form, by itself or by hand, beside or
under: a strip under the native area, which keeps the whole width (the native
is told its new size through the same PTY resize a window resize uses). The
strip is one row (11-15, as the person changed rule 49 (c): "전체를 한줄로만"), whatever the
window's height and whatever it shows, so a question coming or going never moves the native
area: the session (the state glyph and number, the project and its Git branch where cells are
left, ` (branch)`, twelve cells at most, the model and effort, `CTX` and its gauge, 5h, 7d) │
`◑답 대기 N` in the question's rose while a person must answer (the wait alone: no question words
or choices; compaction imminent and a tidy notice stand in the same place) │ the routes
(`3 ROUTE ⠏2 ✕1`, no titles) │ `MESSAGES` with the sessions the recent messages came from or went
to (`← [e7] → [73]`: each way and session once, the newest first, `+N` for those that do not
fit), and `▴` at its right end; a group with nothing in it does not stand. Short of cells it gives
way whole value by whole value, in this order: the reset times, the branch, the effort, the model
windows, 7d, 5h, OpenCode's MCP count, the model, the messages' sessions (their count stays,
`MESSAGES 3`), MESSAGES, the project, the windows at Fleet's red level (11-16, review of #1662: they outlast the
other windows, the backend marks their parts `level: red`; the last of them goes first, so the 5h stays longest),
the notices, the CTX bar (its percent stays), the routes'
counts by state, and narrower than 44 cells `CTX` itself; past that last step the cell before `▴`
is taken too, and then the session's number gives way (11-15, review A5: from 30 cells the wait and
`N ROUTE` stand whole beside each other); the glyph, the wait, `N ROUTE` and `▴` stay, and nothing
wraps. Labels are dark gray upper case; there is no frame, gear, beat or moving rule, and only the
state glyph turns and, while an answer waits, `◑답 대기 N` blinks (below). The strip has no status button. While the strip paints its
session, Claude's row under its input is the shell's one line (spec rule 60) as with the panel open, so no value
shows twice; the strip carries no Git or job row. What the old notice row said stands on the strip: the answer wait
(`◑답 대기 N`, never given up), compaction imminent (the notices), a red usage window (kept as above), a failed
route (`✕N` after `N ROUTE`); a red context reading is the `CTX` percent, in its color. A press on the wait opens the question popup, on the routes the routes popup, on MESSAGES
its popup (above the strip: the strip stays and the native keeps its width); anywhere else, and
`▴`, opens the panel.
**Ctrl+]** always opens a popup and every popup names **`p`**, which folds or opens the panel: the
keyboard alone unfolds a folded panel (Ctrl+], then `p`). Where the open panel
would leave the native area under 60 columns it folds by itself, and opens again
once there are three columns more (63), so a window dragged across the line does
not jump back and forth; that one constant replaces the earlier minimum terminal width and
bottom fallback. It judges only until the person chooses, and the person's last
choice holds at every width: folded by hand it stays folded however wide the
window grows, opened by hand it stays open however the window is resized. An
open settings editor or a drag
of the panel's edge keeps it open; when that ends, a width the person set (the
drag, or a new width applied in the settings editor) counts as opening it by
hand, and otherwise (the editor closed) the width is judged once again. The
popups keep nothing open: they stand over the window whether the panel
is open or folded. Folding by hand closes an open settings
editor first; a press made while the panel is being drawn for another placement
is dropped. The fold choice lasts while the window is up
(it rides a host hand-over) and is not saved. A panel opened by hand where it
cannot stand beside the native area (under 48 native columns or 8 rows) opens
under it, and stands beside again, still open, once the window is wide enough.
All four edges belong
to Hearting and share its representative state color; never frame the native
terminal itself. By default the panel uses the terminal's neutral background,
without tinted fills; a chosen theme or shade recolors only the panel itself.
Text and glyphs accompany state colors in every theme. Native permission UI remains native; idle alone means
neither work complete nor failed. Unknown evidence stays unknown.
The same facts and available panel dimensions use the same content order and
editing controls in all three harnesses, including startup and restoration.
The panel follows the 2026-11-11 unified layout (the C3 draft the person
chose), placed by the C6 rule: what is always there sits at the top, what
comes and goes below it; the sections stand from the top one after another, and
MESSAGES and MEM keep to the panel's bottom, above the `5h`/`7d` row (beside the native area one thin
rule, a section head's rule in its color, parts them from that row: 11-16, the person: "MEM과 가장
하단을 구분하는 줄이 필요"; short of rows it goes before any content row), so the
rows left over stand between the sections above them and MESSAGES (the person's own
word, 2026-11-11, restored 2026-11-15; without MESSAGES MEM keeps to the bottom, with
neither the rows left over are below the last section). The top border carries Fleet's row head for this
session on the left: the state glyph (a spinner while it works or an answer is
being typed in for the person, `●` idle, `◑` waiting on a dialog or question),
the session number (`[e9]`), beside it the steward button (12-07, panel supervision piece D: a steward's `⚑`, else a dim
`⚐`, either followed by one more cell, as `⚑` is drawn two cells wide in some terminals) and the harness name in its Fleet hue
(a steward's number takes Fleet's steward color, fixed, as on Fleet's session row); the state has no word, its glyph and number share the
state's color (11-18: but a spinning glyph is in the session's harness color, `hb_*`: Claude 209, Codex 147, OpenCode 153; the same for every
working spinner on a line that names its harness: a route's owner and worker rows and a frame leg here, Fleet's SESSIONS rows, route rows and
PEERS cards; a route's first-line `●`, a stopped, waiting or finished mark and a line with no known harness keep the state's color), and the three
glyph shapes still differ in `mono` and under `NO_COLOR`. Short of cells the harness goes first, then the glyph; the number
and the flag stay. A press on the flag opens the steward popup: this repository's open sessions but this window (a linked
worktree is the same repository) and every target the session holds wherever its folder is registered now, held ones
checked, each row its number (in its harness hue), its harness and a check box (no state). Space or Enter checks a row or
presses SAVE or TURN OFF (↑↓ Tab move, Esc closes; no key reaches the native). SAVE sends only the rows whose check differs
from the list as read, by harness and session id, through the existing steward commands alone (`steward on` before a first
target; `watch` for a new check, `release_steward_target` for one taken off), after this window
and the targets are read again; TURN OFF lets every target go, then `steward off` (a target not let go stops it there). Each
row sent is then told ✓ or ✕ from the relation read again (a release that failed stays ✕), never from a command's exit code,
and the flag follows at once; the work is waited for however long it takes. What it changed is then told through `peer-steward
prompt`'s own path (piece E; sealed, recorded, its pending row on the delivery duty), by harness and session id: one notice to
the steward (what it took and let go, the role on or off) and one to each target taken or let go, none for a row that failed or
did not change; a person typing there keeps it waiting (the existing delivery rules), and an identical one still waiting is
reused. Under the buttons `✉ [34] · notice waiting` stands for such a row until its receipt, as of the list's reading; a notice
that could not be queued is one line, the relation as saved. Its keys, lines and reasons are the panel's
words (`labels`, English or Korean); the title and the two buttons are fixed words. Right of that head the border is the line alone:
the gear `⚙` stands on the panel's last row inside, three cells left of the fold button `▾`
at its right end, beside 5h/7d and the model windows (`5h … │ 7d … │
fable 70%`, the model word in its model color), and that row stays however
short rows run; short of cells it gives way whole value by whole value: the
reset times, then 5h, then the model values, then 7d. Claude's statusline
callback carries only its 5h and 7d windows: the same credential-bound account
cache's model windows stay beside them while that cache is fresh, never an older
reading shown as now (a callback that carries its own wins). That cache's existing
refresh is asked for two thirds into its fresh window, and the panel's own
projection wakes it once when due, so the value stays without Fleet; a refresh
that keeps failing still leaves the value out once the window ends. The state shown is the host's
own observation; hook events confirm and correct it, and input readiness and
every gate keep the hooks' lifecycle state. Claude's REPL writes its UI state
into its session record as it paints (`busy` while it shows progress, `waiting`
with a dialog or question open, `idle`); the host reads that record the moment
its watched file changes, only for this exact process and session. A `waiting`
is an answer wait only for the person's own reasons (`waitingFor`: `permission
prompt`, `input needed`, `worker request`, `sandbox request`, `goal proposal`);
a menu, settings or side dialog (`dialog open`) says nothing about the turn and
the previous reading stands, and an unlisted reason is left to the hooks. Codex
appends each turn's start and end to its rollout, read with the projection;
before any hook after a start or resume only its idle is taken (a last turn
start may be a turn cut off mid-way), and a turn seen starting after that reads
as running. After an approval the question screen leaving (the readiness
judgment's own form test) means the turn goes on; it is asked about for as long
as the hooks wait, and a question seen again turns the panel back to waiting.
OpenCode's plugin reports its native events, an answered or approved request
included (a rejected one resumes nothing); a turn stopped by the person (Esc) is
idle, a failed one keeps its wait. An Enter alone never claims a turn. Before any reading or event after
start, resume, `/clear` or a session switch the state is left blank. The whole
outer frame takes the state's color in the same paint: running and waiting
Fleet's session keys, idle its harness's running color one step back (12-21, the person: "완전한 회색이아니라 원래
컬러를 어둡게"; of three drawn steps, the second: `FACES.*.rest` and `restRGB`, on a dark or unknown face
#9e543b, #646491, #566a7e for Claude, Codex, OpenCode, in 256 colors 130, 61, 24; on a light face, where a
darker line would read stronger than a running one, the paler #c3806a, #7591c9, #6897ae, 137, 104, 67), an
unknown state or harness the neutral frame gray (the
terminal's dim on an unknown face), no hue in `mono` (idle is the neutral line there, under `NO_COLOR` and in eight colors); it stands still that way
with `rule motion` off, in `mono`, under `NO_COLOR`, in eight colors and on the
settings screen. Otherwise this session's own state (not a route's) moves the open panel, beside the
native area and under it alike (the folded strip has no frame: only its state glyph turns, and its wait blinks), as the
setting `rule motion` picks (11-15). While the session runs (an answer being typed in included):
`rule` (the default) keeps the outer frame still and lit one step below the running color (187;
`BORDER_LIT`) and passes a light over the SESSION head's rule (11-22; the rule only, never its name or value; 11-26, panel B: the head is that rule, so all its cells): its middle five cells brightest and four
on each side one shade down each (`FACES.*.scan`, 11-16, the person: "너무 과하게 은은해서 보이지도 않음": the
gray ramp, no longer the lit frame's vanilla whose khaki steps sank beside it and whose last step stood
an L* of 4 from the still rule; on a dark or unknown face 255 in the middle, a step brighter than the
body text, then 252, 249, 246 and 243, an L* of about 11 apart; on a light one 236, 238, 240, 242, 244), out past one end and back in 2.6 seconds (11-16, the person: "스캐너가 가속도가 붙는 방식이 아니네? 등속으로 오가는거 좀
거슬리네": its place is a cosine of the time, so it slows toward the end it turns at and runs fastest in the middle, like a
pendulum; `RULE_EASE` at the top of `panel-view.cjs` is the one value, 1 the cosine, 0 the steady speed of before), then the dark rule
rests one second and the light comes in again on the same side (the light runs over the cells of that rule alone, so its length is the rule's; a panel whose SESSION head carries no rule, and the bottom layout, which has none, move nothing but the glyph); `border` sends one
bright arc round the frame clockwise, its head the running color and its tail four shades down
into the neutral frame gray, a quarter of the frame long, once round every six seconds (the cells
of the head's words are passed behind); `scanners` lets a wide wave flow round the frame clockwise,
no edge anywhere: three waves share the frame (fewer where one would be narrower than 24 cells), a
place rises and falls once every 5.6 seconds, ten shades in 24-bit color (the four of the running
ramp in 256 colors; fewer on a narrow wave, so neighbouring cells differ by one shade at most), its
darkest never the still gray; `off` moves nothing. The motion starts with the state: on the very
paint that shows the session running the arc's head stands right after the head's words and the
rule's light is coming in. While an answer or a confirmation waits the whole frame breathes red
under every value but `off`, never blinking, once every 4.8 seconds on a cosine through six shades
in 24-bit color (when `COLORTERM` says the terminal takes it) or three in 256 colors, one shade at a
time, each for an equal stretch, starting at the frame's waiting red, and the SESSION head's rule stays the
plain thin rule; the steward `⚑` keeps its own blink. Idle and an unknown state keep the still
neutral frame under every value. What waits for the person's answer blinks (11-15, the person: "대기 중인건
점멸을 시키자" / "질문만"), whatever the session's state: between two reds, `FACES.*.waitBlink` (217 then
95 on a dark or unknown face, an L* gap of 34; 88 then 167 on a light one, a gap of 28; the person
tunes them on the installed copy), never off and always readable, on Fleet's own one-second beat from
the clock (`render_cells._blink_phase`; `WAIT_BLINK` 10 spinner frames: the lit red through the even
second, the other through the odd one; 11-16, the person on v4.40.0: "점멸은 안하는데" — 174 and 131, an
L* gap of 15, changing every 2.4 seconds on the breath's beat, did not read as a blink) and on the tick
that turns it, which runs folded too and wakes for nothing while no answer waits. It is the red
letters of the questions answered here (each waiting row's word `◑ 답 대기` and the action's first word `↵ 답하기`), the
`◑` of one answered elsewhere and the guide line's count (`1 QUESTIONS · answer below`, its count in
the wait's red), and the folded strip's `◑답 대기 N`; never the head's state glyph, the section head's
count, the route box, an answer on its way or anything in a popup. A beat writes those cells alone
(the moving frame's cells, a run at a time). Nothing blinks with `rule motion` `off`, in `mono`, under
`NO_COLOR`, in eight colors or on the settings screen. Every value is a constant in one place in `panel-view.cjs`; those
a person tunes stand at its top (the blink's `WAIT_BLINK` 10 frames; the rule's light `RULE_PEAK` 5, `RULE_FADE` 4, `RULE_SCAN` 26
frames, `RULE_REST` 10 frames, the lit frame `BORDER_LIT` 1; the wave `WAVE_COUNT` 3, `WAVE_LAP` 56
frames, `WAVE_STEPS` 10, `WAVE_FLOOR` 0.3, `WAVE_MIN` 24; the arc `BORDER_ARC` 1/4, `BORDER_LAP` 60
frames), the breath and its shade count with the other `BORDER_*`, the colors in `FACES.*.orbit`,
`scan`, `waveRGB`, `breath`, `breathRGB`, the blink's two reds in `FACES.*.waitBlink`. 11-18: while a session works (every `rule motion`
kind) those three tone ramps are its harness's own, `FACES.*.ramp.<harness>` (Claude 209, Codex 147, OpenCode 153 and their lit
tints on the dark face, their deep pairs 166, 25, 31 on the light one): the same number of steps, the same motion and speed; a waiting
session's reds, a window with no known harness (the vanilla ramp), mono and `NO_COLOR` are unchanged. A route's state stays in
the route box: a failed current route turns that box's line to the failure
color and a running one pulses its box's count (`N DIRECT`, `N DISPATCH`; `route N` under the native area); the question's count and `◑` keep their rose. An experiment's failure never colors the frame.
The gear opens a separate Settings popup. What runs shares Fleet's one beat
(its 100 ms spinner frame and one-second blink): this session's spinner, a
working route's mark, the running stage, the open route counts and a steward's
`⚑` (Fleet's steward pink, lit and receding; bold and plain without color), which
blinks even while the session is idle; the steward's number does not blink (plain
weight without color), and the moving frame. The host keeps that beat
only while the painted panel shows one of them and wakes at the next frame
anything painted changes (a spinner's frame, the scanners' next step, a breath's
next shade); a spinner turn swaps only its own cells, the moving frame sends
only its changed cells (a run at a time, the cursor kept where it was), the
blink repaints the panel once a second (a panel with only a blink wakes once a
second and changes only the blinking row), and an idle panel with nothing to
blink paints nothing between native frames.
Then the metadata, one block. Beside the native area the repository is one row (11-26, panel B; the person: "REPO 명 옆에 있는 GIT 브랜치 명은
GIT이라는 단어 자체를 날리고 괄호로 써두자" / "크 변경 사항은 화살표를 위 아래로 녹색 빨간색을 표시하던데? 원래 fleet을 봐봐"; no fitting icon, so the word
stays): `REPO   hearting (main ↑2 ↓5)  wt 12`, one cell in, the dim label `REPO` in the label column of `PEERS`, `MODEL`, `TITLE` and `NOW` (seven
cells; neither bold nor the title role), the repository name in its color with no trailing `/`, then in dim parentheses the Git words as the GIT row
had them, in their order and colors: the branch and dirty mark cut at 20 cells (32 with 60 cells inside), then `✓` when ahead and behind are both
known to be 0, else `↑N` in Fleet's green (`lvl_g`) and `↓N` in its red (`lvl_r`) (nothing when unknown: no upstream to compare with), then the
existing merge warnings and `💀merged · 이미 main에 들어감` (the word carries its meaning: this folder's branch is
already in the default branch — `main` stands for the repo's own default-branch name when the observation carries
one; short of cells the line gives way from its end by rule 5 below, the `💀merged` first), all else dim; `(no-git)` outside a repository; no parentheses when Git has nothing to say; no folder or branch
glyph. Then, two cells on, the worktree count `wt 12`, dim (none for zero or an unknown count). Nothing new is read: these are the parts the GIT
row drew. **Short of cells the row gives way in one order (11-26, fixes 2 and 3 of #1863).** `wt` and the label column's blanks stand again
where the narrower buttons leave room.
1. `wt N`;
2. the label column's blanks (`REPO trial (main ↑2 ↓5)`);
3. where the two folded buttons stand on this row (*Two groups*, below), their counts, then their words, leaving `›  ›` (the two change together);
4. the letters of the name and of the branch, the longer of the two first, each down to its first letter and `…` (a wide first letter, as Hangul,
   stands whole with its `…`); a branch the backend already cut (`bl-git-index-lock-1…`) is cut as it is, the cut's own `…` taking its last
   cell, so its mark never goes and no `… …` stands;
5. the Git words, from their end: the warning's letters first, then the arrows.

So the buttons fold before a letter of the name or the branch goes, and a wider window never shows a shorter name or branch. There is no GIT row (its place is still counted where rows are allotted: *Two groups*, below). (11-21: the
row has no status button where the STATUS and BACKLOG parts stand under the REPO group, below; short of rows, where their heads go, it ends in the
two buttons, 11-22; and the bottom layout's first row ends in two buttons.) The bottom layout keeps its own Git row as before. Directly under the REPO
row stands `PEERS` (11-17, the person's PEERS sketch; the label column of
`REPO`): `PEERS  [c7] ⚑  ─ [d4] [3b]`, the supervising session, its flag, two cells, a dash, then the sessions it
supervises, in that order from every window; a supervised window shows only its own group
(`[c7] ⚑  ─ [d4]`), a window that is both shows two groups joined by ` · `. Each number wears its session's
harness color: this window's own the lit color, bold; every other session's the same hue one step back and plain (11-18, "this window's
number should show at a glance": on the dark and unknown faces the USAGE names' own values, `FACES.*.harnessName`; on the light face
`FACES.light.peerOther`, the lighter step, Claude 209, Codex 68, OpenCode 66, so it is never this window's deep hue; each drawn as that
face's fixed color, never the terminal's dim; with no color, weight alone, as before); the flag is Fleet's steward pink, the dash and the dot dim; it shows no
session state. Short of cells the last numbers go from the back and the count of the ones a group lost stands
inside that group (`[3b] ⚑  ─ +2`), never after another group's; a group keeps its head (`[x] ⚑  ─`) while that fits, else the
group goes whole and no count is put on the groups left; a window with no relation has no row. The relation
is the one Fleet already uses (registered steward relations between live sessions, wherever each is registered now, so a
watched session whose folder moves to another repository keeps both lines; each end found by its harness and session id
together, since two harnesses can hold one id, 12-07), handed over by the shared cache producer as `session_peers` (at most as many keys as the cache keeps, cut at the producer):
no new read and no new file. The numbers are plain text, no
press. The bottom layout carries the row after Git and gives it up with the optional rows. Only `↑N` and `↓N` take a color, Fleet's own (`lvl_g` green, `lvl_r`
red), on the Git row, the bottom layout's head and Claude's statusline alike;
mono and eight colors paint them dim as the other Git words, and `NO_COLOR`
keeps the words with no color. The bottom layout and Claude's statusline keep the repository name
ending in `/` (`hearting/`, the mark only on a whole name) with Git dim in
parentheses (`(main ✓ 🚧 3)`, the same branch cut and `✓`; Claude's statusline
cuts at the width its lines are shown at, its bash fallback by `COLUMNS`),
cut with `…` within that row and absent without a Git reading; Fleet's own Git
words are unchanged. Beside the
native area one empty row then parts the repository, Git and peers from the model
(without Git, the repository from the model);
model and effort, then `context` with its gauge and percent (one row beside
the native area, one `│`-separated row with the repo row at the bottom). Beside
the native area the row takes the dim label `MODEL` (`MODEL  Fable 5.2 high  ━━━━────── 41%`,
`MODEL  Checking` before the model is known) and the context gauge and percent end it at the right edge, in their level's color,
with no row and no word of its own (11-27, the person: "패널에서 MODEL + CTX를 그냥 한줄로 고치자. CTX 단어도 필요 없을듯. 라우팅이랑
일관성을 맞추자는것", then "게이지는 놔두고"). Short of cells the identity gives up whole words first, in the route doers' order
(the effort, then the runtime; this row names none), then the gauge shortens (ten cells down to five, each at Fleet's own fill),
then the model name is cut with `…` beside the five-cell gauge while six cells of it stand, and only where no gauge can stand
(narrower than the side panel's 32 cells) does the percent stand alone; with no reading nothing stands there. The route box's
owner and worker rows keep their own rule (below: the five-cell gauge from 50 panel cells, the percent alone narrower). OpenCode's
MCP count and cost take the row under it, in the value column. Narrower than 30 cells inside the label goes with the other labels;
running jobs and the repo's open work (`◌ N open · headline`, giving way with
the jobs). Beside the native area no rule parts the metadata from this session's content any more
(11-22, the person: "두칸이 아니라 한칸만 띄우도록 하자 그러면": the line that stood between CTX and TITLE is gone); the SESSION head's rule
(the thin `─` in the messages rules' color, in every state; 11-26, panel B: the head is that rule alone, no word) is the line `rule motion` moves: under the default `rule motion` a light
passes over it while the session runs (above), otherwise it stands still (the session's state is told by the outer frame and the head's state
glyph). The
content: `TITLE` and `NOW` (Fleet's words, dim,
in one label column; the values start in one column and their next rows start
there too; narrower than 30 cells the labels go first), Fleet's title (bold,
in the session's harness color, Fleet's `hb_*`, on every row; plain without
color, the weight kept without color as the steward's `⚑`) and NOW (bright
while the session works or waits; 11-17: a press on any row of it opens the NOW popup, in the bottom layout the
row it shares with the title; 11-22: its last row ends in `›` at the row's right end (the one place every row that a press opens ends in) only where that row has the room, else the row's end is
`…›`, so the mark never adds a row, folds a title or moves another row), each on as many rows as it needs, then `SAID` (12-27, the person: "세션간의 소통
통신이 잦아지면서, 오히려 사용자가 가장 최근에 말했던게 뭔지를 세션에서 탐색하거나 recap하기가 어려운 문제가 있어"): what they said last in this window, on one row beside the
native area: its time (another day's with the day), the words, and for an answer what was asked, dim (`SAID   14:33 이 모양으로 짓기 ← 팝업에서 글을 …`; most windows' last words
are answers, which alone say nothing). It is the newer of the last prompt the recording hook knew to be the person's own (`said` in the session's timeline; another
session's letter and a runtime's line are not) and the last answer they gave outside the conversation (the session's question records). It goes before NOW in a low
window, and a press opens the SAID popup, a section after NOW in the ←→ cycle: the newest hundred, the newest first and open, each opening whole (a prompt whose record
keeps one line is read from the conversation then), on the list screen of MEM. Then a
tidy notice (11-16, the person: "알림이 알림이 아니라 경고 같아서": a result that ended well and leaves the
person nothing to do, which its writer marks `done`, is one or two dim rows without `⚠`, the machine's
own words left out of the panel's line (the `[tidy]` tag, the batch id, the undo command, a byte or rowid
range) while the line the session receives stays whole; a notice that leaves the person something to do,
a failure, a compaction whose continue could not be typed, or one written without the mark keeps `⚠` in
the caution color on up to three rows; the folded strip by the same rule); one empty row then parts the
head from the sections. The bottom
layout keeps the metadata row (or rows) first and one content row
(`title │ NOW …`, each keeping at least half of what is left).

Two groups (11-20, the person: "REPO에 엮어서 구분을 하나 더 두는게 맞을듯" / "REPO ---- SESSION ----"; 11-26, panel B, the person: "차라리 REPO에 구분줄 없애고,
Session 글자 없애고 그냥 구분선을 하나 두고 차라리 아래에 구분줄 하나 두는게 나을듯" and picked "B — 백로그는 상태 첫 열, 메시지는 본문과 시각을 한 줄에"), beside the
native area. REPO is the repository's: the REPO row (above: `REPO   hearting (main ↑2 ↓5)  wt 12`, no rule; no button: since the tabs (12-01)
the two buttons stand on the bottom layout's first row alone, wherever this section names them), then PEERS, then the **STATUS part** and the **BACKLOG part** (11-21, the person: "버튼을 REPO의 아래에 각각을
두고 +? 숫자 띄우고 백로그랑 현황을 나열하자"; 11-26, the person: "STATUS는 그냥 버튼만 만들고 목록은 없애는게 좋겠어. 백로그는 사용자가 말한 우선순위로 최대 3개 정도만
띄우고"), each a section head one cell in, no rule, the word in the title role, `›` at the row's right end, a press opening that popup
(12-01: since the tabs the two parts stand in the records tab, as sections under QUESTIONS, and no longer under REPO: Tabs, below):
- **STATUS** is its head alone at every size: ` STATUS 5                  ›`, the number the whole count the board shows (what is in progress,
  `session_status.panel_items`'s `total`; none for zero). No item row and no press on an item.
- **BACKLOG** shows `+N` for all distinct named topics with open work. A readable document with no such topic shows `+0`. A partial read appends `+` to the observed count. With no topic count available the panel omits the number. The expanded head and both folded buttons use this same value.
  Under the head, up to five topic names appear (three until 12-02). Each campaign and topic stands by its first job in the panel's order (12-03: the smallest `priority:` first, a topic with no ranked job after; the newest `date:` first within that, then document order). Press a name to read its jobs and details on the board. Ungrouped jobs stay accessible on the board; a document with no topic lists its first jobs in that order instead, each row `  · Ready   TASK 11-26 Fit long titles`: the dim dot, the state in seven cells (Discuss and Waiting the caution yellow, bold; Ready dim; none `—`), the kind in four (FIX yellow, TASK green, NOTE and TBD dim), the date (`MM-DD` this year, `YY-MM-DD` another, `—` none; as wide as the widest the rows show), from 55 cells inside the area in eight, then the title; the priority is not drawn.
No document, or one that cannot be read: the word plain dim, no count, no item, a press still opens the popup; no artifact root: neither part.
**One rule (11-22): the two parts never take a row from anything else**, and (11-26, the person: "나머지는 일단 그대로") B's forms move nothing else:
the rows are allotted as they were before B, the forms B replaced still counted (`heldRows`: the GIT row's place; STATUS's first three items and
BACKLOG's first three, as many as each document has; each message's two rows), by the same layout and `give` order as a window without the parts,
then the parts fitted in that order (the empty rows, the BACKLOG rows, MESSAGES and MEM folding, the STATUS rows, then the two heads together;
at no height is a BACKLOG row left short while an empty row is left). B's rows use fewer of those rows; what they leave goes, in this order, to
the messages (one row each, as many as stood before), the SESSION rule over MODEL's own row (where the head had taken MODEL's row, below), the
BACKLOG items (the person's priority, then the newest; the last go first short of rows), then the rule over the equipment (below: a rule gives way before what is read,
as the rule above the last row always did); what is left stands empty above MESSAGES, where the panel's free rows stand. So NOW, QUESTIONS, the
route box, PEERS, MODEL, TITLE, MEM, RESOURCES, USAGE, the notices and the last row have the rows, the places and the form they have without
B, and none has more; a message that had folded stays folded. Where the two heads do not stand the REPO row ends in the two buttons,
`STATUS 5 ›  BACKLOG +139 ›` (11-26, fix 1 of #1863: the numbers mean what the heads' do, STATUS the board's whole count without `+`, none for zero,
BACKLOG `+N` named topics). They give way as step 3 of the repository row's one order (above): beside the counted
buttons, then beside the words, then beside `›` alone, the row's value is tried whole (`wt` and the label column's blanks giving way first, and
standing again beside the narrower buttons where they fit); only beside `›` alone are the letters of the name and the branch cut, then the Git
words (so at 40 cells, the panel's default, a short window reads `REPO   trial (main ↑2 ↓5)      ›  ›`); a press on a button opens that popup, on
the rest of the row the status popup. (The layout is made once, then the parts are fitted in that order; there is no
second budget and nothing is drawn twice.) The bottom layout has no list and no more rows: its first row ends in `STATUS +N ›  BACKLOG +N ›` (`N`
the topic count for BACKLOG, the STATUS total when positive; short of cells the counts go, then the words, then the row is cut; the
rest of the row opens the status popup). The two parts' items come with the status button's value, in the same read and the same worker, only
where a document changed (the host sends the documents' path, modification time, size, inode and change time back as `have` and, for the backlog,
the folder it was read for; an unchanged one is neither read nor parsed again); the panel's drawing reads no file. SESSION is this session's: its
head (11-26, panel B) is one rule without a word across the row, standing where the empty row between the two groups of metadata stood; then
MODEL (its context gauge and percent at the right end, 11-27), TITLE, NOW (one cell in), QUESTIONS, the route box, MESSAGES, MEM. Short of rows, where the head used to take MODEL's value and row
(`SESSION Opus 5.5 xhigh ────`), MODEL stands on its own row and the rule over it takes one of the rows B left (above); where none is left the rule
goes and MODEL stands alone. Beside RESOURCES (11-26, panel B): one still rule without a word right above the `RESOURCES` name (above `USAGE`
where the equipment's rows are all folded), in a section head's rule color; the names keep their place and shape. **The line forms (11-22, the
person chose the one-cell indent over the two-cell draft; 11-26, panel B):**

| Layer | Form | Where |
|---|---|---|
| Group head | REPO: its row, the dim label in the labels' column; SESSION: one rule without a word | REPO, SESSION |
| Dependent row | one cell in | PEERS, STATUS, BACKLOG (under REPO); MODEL, TITLE, NOW (under SESSION) |
| Dependent's item | one cell more (two in all) | the BACKLOG items |
| Activity | rounded box, `›` at the right end of its top line (`╭─ 3 QUESTIONS ───── ›─╮`) | QUESTIONS, ROUTE |
| Lower section | the name alone (no rule) and `›` at the right end; an item one cell in, one row | MESSAGES, MEM (RESOURCES and USAGE: the name alone, no `›`, their rows as they were, RESOURCES folded to one row a host until its head is pressed; one rule over them) |
| Opens on a press | the one `›` at the right end of the row | STATUS, BACKLOG, NOW, QUESTIONS, ROUTE, MESSAGES, MEM |

The SESSION rule and the rule over the equipment are the panel's only lines but the boxes'; the light of `rule motion` runs over the SESSION rule
alone (all its cells; the one over the equipment stands still; `border`, `scanners` and `off` are as they were). No group name is bold; the
BACKLOG head's word is. What is shown, the order of the sections, what a press opens and the order in which rows give way are not changed by the
indent: a value cut with `…` is cut by the rule it was cut by, in the cells the indent leaves. RESOURCES and USAGE keep their own heads, place and
shape at the panel's bottom (they read under SESSION; they belong to neither group). The bottom layout has no group heads: its first row carries
the repository and the session together (and the two buttons), then GIT, PEERS, then the title and NOW row and the route box.

**Tabs (12-01, the person: "백로그 같은건 확실히 다른 탭으로 빼는게 좋긴하지", then "이 꼴로 진행" on the three tabs' pictures).** Beside the
native area the middle of the panel is one of three tabs, named on one tab row under NOW (one cell in, one empty row over it, 12-22, the
person: "NOW와 작업|소통|기록 쪽에 한칸 간격 두고": the panel is the one a row lower with that row added, alike in every tab, and where the tab
row would lose its rule for it, or a low window has no row for it, or no title and no NOW stand over it, it does not stand; the row under the tab row then parts it from
QUESTIONS, one of the frame's rows that may give way, below): `작업 N │ 소통 N ⇄N• │ 기록` (the screen language's names; English
`Work N │ Talk N ⇄N• │ Records`; 12-16, the person: "요청 탭의 이름도 고치는게 좋겠어", then 「탭 이름 「소통」 (권장)」: `요청`/`Requests`
before), the shown tab bright and bold, the others in the same
color, not dim; `작업`'s `N` is the route box head's count, `소통`'s the received requests still open or partial, in the question's rose and
bold whichever tab shows (none: no number); `⇄N` after it in the request zone's hue, the discussions between sessions still open (12-16; none:
nothing); a green `•` after `소통` while messages came since the person's last input (`messages_new`; bold
where no hue shows; the records tab has none). The row under it is the tab row's rule, as long as the tab row: `━` in the shown tab's color
under its press cells, `─` in the frame's line color under the rest, so the shown tab reads without color too; a press on it is the tab row's.
Short of cells `작업`'s count goes first (12-02), then the dots, then `⇄N`; the count to answer stays. (12-02, the person: "작업 요청 기록 탭이 좀 더
누르고 싶게", the mixed form of five pictures; before it the others were dim, with no dot, and the row under the tab row was empty.)
- **작업 (work)**, a new window's tab: the routes, each zone in a box of its own (12-02, the person: "그 direct / dispatch / request를 각각의 박스
  혹은 구역으로 나누는것을 이제 고려해도 되지 않나", then "안 1 · 상자 셋" on the pictures): `╭─ 2 DIRECT ── ›─╮` then `╭─ 3 DISPATCH ── ›─╮`, the
  zone's count of routes and its name on the top line where its rule stood (a press on it opens the route popup), a zone with no route no box.
  Two boxes take as many rows as the one box with its two rules, one box a row fewer than with its rule, so no step gives way for them; where
  the rules would go the zones go back into the one `N ROUTE` box. No request stands here (12-02, the person: "그 request가 1개만 보일거면 굳이 여기에 왜 넣지..?", then
  "작업 탭에서 뺌"): the requests live in the requests tab, and `소통 N` on the tab row tells of the ones to answer.
  **Goals are the tab's headings** (12-24, the person: "GOAL별로 그 아래에 배치하는 구조로 가야하는 것 같아. 그러면 GOAL는 박스로 둘게 아니라 일종의 헤더의 역할을
  해줘야하는거지", then of the drawn ones "2번 처럼 상자는 넣어야하고, 다만 헤더에 goal이라는 표시 정도는 앞에 달아야지", then, on the screen itself, "그러면 SHELL은
  일단 별도로 두고 라우팅만 GOAL아래에 두도록 개편하자. SHELL은 백로그로 두고"): where this window has goals, each is a heading and the boxes of its own routes
  (`DIRECT`, `DISPATCH`, and a route's direction check in its line's place) stand under it as they are drawn anywhere (a box's count is what stands
  in it, an empty box is not drawn). A heading is `GOAL` (green and bold while a route runs under it, dim otherwise), the goal
  document's end state in bold on up to two rows, the number of the window that has it (`[74]`) at the right end, and one dim row of the person's
  words (`「…」`). The other windows that launched work for the goal in the last day have no row in the panel: they are the top row of the goal's popup
  (below), `지난 하루에 함께 일한 창  [83] [5a]` (`Also worked on it in the last day`), the latest first, each number in its harness's color; short of cells
  the words shorten first (`함께 일한 창`), then the last numbers are counted (`+2`); the one that set it is on the heading already. Routes of no goal stand under
  `GOAL 없음` (`GOAL none`), there only with a route under it. The discussion with the person stands over the headings, and `SHELL` and `SCHEDULED` after them all with an empty
  row between, one box each as in a window with no goal: which goal a command is for is not known. A window with no goal of its own keeps its route
  boxes without a heading; with no goal anywhere the tab is exactly what it was.
  Whose a goal is: the window's that set it (12-25, the person: "응 목표도 그 세션에서 설정하고"; the number its title names, `감독 [74]`), and for a day the
  windows that launched work for it. One whose title names no number stands in the windows that launched work for it alone: who set it is not known, and
  is not guessed. Who works on a goal is counted from the launches the registry already holds and is declared nowhere (12-26, the person: "근데 팀은
  유동적이고 바뀔수 있는데 팀이라는 개념을 패널에 기록해두는것이 좋은건지 모르곘는데?", then 「일한 창을 세어 보이기」: the team a supervisor used to record was, that
  same day, five windows where three had worked; 12-30, of the row they then had under the heading: "패널 목표에 일한 창이라고 따로 한줄 더 먹는게 굳이
  필요한가... 싶은데..", then 「빼고 목표 창으로 옮기기」: they are counted as before and stand in the popup), so a window comes and goes by itself; what a window did for a goal without launching work is not counted. A window
  that received a request naming the goal, or shares its folder, does not have it, and nothing lists the goals of other windows.
  A window that took a seat on is read as the window before it (12-29, the person: "인계를 해도 패널에 뜨는건 다 안넘어온 느낌인데?"): what the
  earlier one launched until it handed the seat on counts for the one that holds the seat now (`dispatch_seat_handover.seats_moved`, from the
  lineage the panel already read), and so does the goal its number set. The title keeps its number (`감독 [98]`); the heading shows the number of the window
  that has the goal now (12-31: with its color the same on every panel, judged by all the work ever launched for the goal, whichever folder it was launched from; a title
  with no number shows the window that launched work for it first; the title's number stands without a color where its window is gone, and none until the registry was read whole or
  where nobody is known), and the earlier window has neither, but for a route of it still in its boxes. What it launches later is its own. A number that
  another window was given since does not bring it the goal: the number counts for a window whose seat launched work for the goal or that had the number
  before anybody did; else the goal stands where the seats that worked on it went, and where none went on it is nobody's, unless the
  conversation with the number had begun before that work (a window that came back; the first line of its timeline tells). One route handed over (`source=assign`) takes no goal along,
  and a seat that forked or cannot be read is not handed on. The goal line of a saved card and of the steward check goes by the same rule.
  A route stands under the goal its request points at (`goal_line.goal_paths`, the first written) where that is one of this window's, under none where it is not; one that names no goal
  stands under the window's goal where it has one alone, else under none. It is never guessed from
  the turn that started it (measured on the real records: the turn answered for 7 of 110 such routes and was right for 4 at most, and the turns are
  not kept alike by the three runtimes). A goal leaves only by its status line, whatever time passes (12-29, the person: "애초에 목표는 명시적으로 닫는게 아닌이상 닫으면 안되지"; `goal_line.standing`): one that has not moved for two days, one at rest and, for a day, an ended one stand under all the headings and boxes, a row each (`GOAL <its first words>…   5일째 멈춤  [74]`), found in the project's artifact folder. A document that is gone or cannot be read is no goal. Nothing is stored: the panel's process remembers each sealed route's goal and each
  document until it changes, and reads the registry back only to the newest row it knows. A first reading that takes long goes on behind the panel,
  which stands without headings until then.
  Short of rows the headings give way before any box: the empty rows between them and before `SHELL`, the person's words, the end state's second
  row; then, `SHELL` and `SCHEDULED` having given theirs, the still goals' rows but one that counts them (`멈춘 목표 4 ›`, a press lists them); then the boxes' own steps. A window of the routes takes
  the running ones first, whichever goal they stand under, each goal's lower border counting its own hidden ones. An own goal keeps its one row to
  the last, and one whose running routes no box shows says how many run (`도는 2`). A press on a heading opens it in a
  popup (`GOAL`, no section of the ←→ cycle): who else worked on it, the work that finished for it in the last seven days, a row each, what a window did itself (`--shape direct`, read from its route's
  outcome: no registry row tells of it) among what was launched, and the document whole. Such work moves a goal as launched work does.
  **Direction check box** (12-16, the person: "사용자와 직접 토론하는 라우팅도 있잖아? 그건 작업에 떠야할거고", "토론은 그냥 프롬프트 창에서 해도 상관없지?"):
  a framed route's direction check (`frame-review`) stands above the route boxes in the discussions' box, `╭─ 1 DISCUSSION ── 답 필요 ›─╮`:
  `⇄ <title>`, `frame · 물을 것 N` with the route's time, and, only while a question of that route is answered in this window, `◑ 답 필요:
  <question>` (the question that wait's QUESTIONS row shows; the box's top line says `답 필요`; a press opens that question, else the route
  popup). The box takes no answer itself, and the QUESTIONS row above stays. A route whose box is drawn leaves the DISPATCH box meanwhile (no
  second `frame → ??`); a box the rows cannot hold does not stand, and its route keeps its line and its press, so a check is never lost by its
  box (where those lines do not stand in the route box either, fewer boxes stand, down to none and the layout before them). The ROUTE popup
  shows every route. `작업 2 ⇄1` on the tab row counts every open check, whatever boxes stand (at most three), and is the first mark to go
  short of cells. Once it ended (`✓ <title>`, `끝`): `결론:`, `정한 것 N` (`· 대신 정함` when the supervisor answered for the person),
  `남은 쟁점:` and `이어진 작업: code(team·standard) ›` (a press opens that route); it stays as a route result does (10 minutes or the
  person's next input), and a check the supervisor answered at once shows only this form. Every word comes from records of that route and
  that round only (12-16, the review of #2530): open only while the route's workflow ledger holds that round's `frame-review` raised,
  `끝` once it released it to go on (an answer written before its release is still open; a check whose ledger is not read is neither, and
  `⇄N` does not count it); who decided is the answer's own source (`actor_kind`; an older answer without one, the release's or the agreed
  intent's front matter of that route and round), never words in a body; `결론:` follows the supervisor's rule (12-16, the second review),
  the first that holds: (가) words outside the route question's options, those words; (나) the understanding not confirmed and a
  correction written, that correction; (다) an option named only "go on" (`진행`, `예`, `네`, `yes`, `proceed` and the like, a `(권장)`
  mark aside), the proposal's first sentence, a note beside it notwithstanding (it says why, not what), and no line where the proposal has
  none; (라) an option named only "no" (`아니오`, `아니요`, `no`), `제안 거절`; (마) any other option, its name as it is, recommended or
  not, never with `제안 거절` before it; (바) else no line. The runtime's own "declined" (no route starts on its own from that option) does
  not pick the words; the "go on" and "no" words stand in one table in the screen-text catalog's languages, and a word not in it is shown as
  its name. The next work only once its start is recorded in the route decision of this route and its intent, and
  `›` only where the ROUTE popup opens that work (Fleet knows it for this session), else the line has no arrow and opens nothing of its own.
  The records are `shards/frame/round-N/{interview,answers}.json`, `intent.md`, `route-decision.json` and the ledger's journal
  (`frame_discussion`, read only, framed routes only, each file opened without waiting and read again only once it changed; one not written
  yet is missing until a later pass finds it in its place, never looked for among the cycle records); a record that is missing, broken or
  not a file, or a revision or stop, leaves the route line as before. Short of rows `남은 쟁점` goes first, then `이어진
  작업` (an open box's `frame · 물을 것`), then `정한 것`, then the boxes from the last. The bottom layout and the folded strip keep the route
  lines.
  **Discussion with the person** (12-22, the person: "실질적으로 사용자과 토론을 하는 라우팅도 그닥 없는듯", then direction 가 of the pictures,
  「대화가 곧 토의」): this session's discussion record (`hearting run discuss`, `core/WORKFLOW.md` §0.2.1) stands in the same box among the
  direction checks, after the ones still open: `⇄ <title>`, then `정해진 것 N: <the newest>`, `이견 N · …` (yellow) and `열린 것 N: a · b`,
  each only where the record has one. `⇄N` counts it while it is open. Once ended: `✓ <title>`, `끝`, the same lines and `로드맵: …`, for an
  hour. The box takes no answer; a press opens the record in a popup (`DISCUSSION`, no section of the ←→ cycle; read when it opens and again
  when the record changes). Every word is the record's own (`fleet.discussion_record`, read only): the session finds its record by a pointer
  in the state folder (`hearting/discussions/`), and a record that is missing, broken, not a file or another session's draws no box. A window that
  took a seat on (12-29) goes on with the discussion of the window before it, the box, the popup and every `discuss` command: without a pointer of
  its own it follows the nearest earlier one's written before the hand-over; neither the pointer nor the record's `session:` line is rewritten. Short of
  rows `열린 것` goes first, then `이견`, then the boxes from the last.
  **A topic with rounds** (12-22, the person: "토론을 계속 하나로 이어가는 기능을 만들자", then 「대화창에서만」 on the pictures): the same box
  says where the newest discussion between sessions of that topic stands. While it runs: `2차 · 도는 중` on the top line, `[83] ─ [c2]`, the
  round before it (`1차 결론 …`), the person's last words (`내 말씀 「…」`) with where they are (`→ 2차에 넣음 · 둘 다 받음 ✓`, only by the
  exact receipt; before it the delivery's own word, `전달됨`), a session its opening has not reached, and `다음 [c2] 답할 차례`. Between
  rounds: `2차 결론`, the last three rounds' conclusions, `이견 N · …`, and `말씀하시면 3차로 이어집니다` or the words that wait (`→ 3차를 열
  때 함께 전함`). A round that ended without a conclusion says so and why (`결론 없이 끝남 · 마감이 지남`). Short of rows the earlier
  conclusions and `말씀하시면 …` go first, then where the words are, then the numbers and `이견`, then `다음`; the title, the person's words and
  the last conclusion stay with the box. The topic's discussions stand nowhere else in this window's tabs (`topic` on their request rows; the
  bottom layout keeps the row, which opens the topic); the other session's window draws its box in `소통` as below. A press opens the rounds,
  the newest first: the words and what was said by time while one runs, then each one's conclusion and dissent with `▸ 오간 말 N` folded (a
  press on it, or Enter for all), `지금까지` (what is decided, disputed and open) and the record as written. It takes no words. Rows come from
  the record and, for this session's own rounds, their request records (`utilities/discussion_rounds.py`); where those are not there
  (another server) the record alone tells the ended ones, and no receipt is claimed. A record without rounds is drawn as above.
  Between three (12-22, picture 3): `[83] ─ [c2] [e5]  새로 들어옴`, the last words only in the first round of one no earlier round had. A
  temporary member has no number: `[codex 임시]`, in its harness's color. `다음` names everybody who is to answer, and `[83] 종합할 차례` once
  all have. The words read `모두 받음 ✓` only when everybody has them; else a row under them says who has not (`[c2] 아직 [codex 임시] 다음
  차례`). A member that could not answer reads `[codex 임시] 답하지 못함 · 사용량이 막힘`. The opened record has the three voices by time.
- **소통 (requests; `요청` before 12-16)**: first, one box for each discussion between sessions (12-16, the person: "세션간 토론은 … 패널에서도
  독립된 형식으로 띄워여할것 같아", "연 / 나 는 좀 이상한데? PEERS 같은 형식을 참고하자(깃발을 쓰라는 소리는 아니고)", then the picked sketch),
  in the request zone's line, `╭─ 1 DISCUSSION ── 18분 ›─╮` (the count on the first box; the minutes left yellow, `끝` green once it ended):
  `⇄ <title>`; the number row as PEERS draws it without its flag, `[74]  ─ [c2] [d4]` (the session that opened it, two cells, a dim dash,
  the sessions in it; each number in its harness's color, this window's own bold; no word says who is who); one row each session in it,
  `[c2]   일부✓ 확인· 최종·` (its partial answer, the opener's follow-up to it, its final answer: done green, `·` not yet, `✕` refused);
  `다음: [74] 추가 확인`, whose turn is next and what, in numbers. A three-session discussion's two records are one box (a session in it
  reads the other record and the root as well). Once it ended (its record closed with two sessions; its synthesis written with three)
  `✓ <title>`, the number row, `결론:`, `남은 이견:` and `근거:` (dim), from the written summary, else the answers; it stays as a request does
  (15 minutes, the opener's longer while its last answer is not seen). A press opens MESSAGES, whose top reads each discussion by time (read
  only). Short of rows, after the requests' two-row form, the evidence rows go, then the turn rows, the number rows and boxes from the last;
  the boxes go after REQUESTS. A discussion's request rows stand there alone, never in REQUESTS (the bottom layout keeps them as request
  rows). The rule of turns, the records and the delivery are `peer_request`'s, unchanged. Then one box of every other request,
  `17 REQUESTS ›` on its top line (no zone rule), the ones to answer first, each in its
  `requestForms` form (two rows or one), scrolling short of rows. MESSAGES under it: five, long ones on two rows as MEM's (12-02; short
  of rows second rows go, oldest first, then to three).
- **기록 (records)**: STATUS, BACKLOG and MEM under QUESTIONS, one after another, each as a section (the name at the row's start, `›` at its end):
  STATUS its head alone, BACKLOG `BACKLOG 39 · 128 ›` (topics · jobs; `+39` without a job count; 12-23: dim ` 7 installed` after it where some are) and its first items (priority, then newest), MEM its records on up to
  two rows each (12-02: five of each; short of rows MEM's second rows go, oldest first, then both lists to three, then as before). The head under
  REPO lists neither part: they live here. 12-08 (the person: "아냐 패널에 전부 동등한 위치로 뜨게해"): **BOARD**, the project's memo board
  (`<artifact root>/board.md`, a board to skim the person and the agents keep together), stands right after STATUS as STATUS does: its head,
  ` BOARD 12 ›` (the board's items; the word dim while there is no board), then (12-09) its first five items in the file's order as the
  BACKLOG topics stand (`  · words`, cut with `…`, ` ›` at the end of one with a link; a press opens the popup on that item), and ` BOARD 48 ·
  over ›` (the word the caution yellow) where a line runs past 60 cells or a part past five. The tab is laid out as it is without BOARD and
  BOARD's head, then each of its items, stands only on a row left over, so no part and no frame row gives way for it.
  12-09 (sian SIAN-PANEL-BOARD-SKIM-1209; the person: "이걸 내가 정독하려고 만든건 아닐거 아냐"): the board is read by one rule
  (`fleet.session_board.parse`, the one place the board is read): a `## ` heading (or a deeper one) is a part
  and each line under it, `- ` (`*`, `+`, `1.` too) or plain words, one item; the words before the first part, a `#` title and a comment are no
  item (a list line before the first part is an item of a part with no name); an indented line and a fenced block are the detail of the item
  above them (how an older board is read; on a board whose fence is left open to its end a part's heading ends it), and a Setext underline
  is none; a Markdown link at an item's end, `[›](path)` or `[words](path)` (a path in `<…>` or with matched parentheses or a title too; a
  picture is none), is the item's detail. An item's
  key is made of its line as written, so the panel's choice and a press on the records tab follow that line whatever other line goes. Two
  numbers: a line is 60 cells (the backlog title's), a part shows five; there is no limit on the whole board. A new board's parts are
  deadlines / your turn / decided / to read (the summary lines already say what is doing, next, waiting and done). An existing board is not
  moved: it reads as it stands, only drawn anew. Its popup is the STATUS popup's frame: the summary lines where STATUS has Fleet's lines, the
  `── board.md ──` rule, then the board as the STATUS list screen (`status-list.cjs`, the entries of `session_board.board_entries`): a part's
  name and count, one row per item cut with `…` (Enter opens its whole words in place, and an older item's detail under it), the sixth item
  on behind `+N more ▸`, and over a board that runs over one line, `! lines over 38 · hidden items 18 · one line 60 cells · 5 a part`. Enter on
  an item with a link (` ›` at the row's right end) opens that file in the popup, the item's whole words and detail lines over it, and Esc goes
  back to the list; the backend opens it only under the artifact root (relative to it) or the repository, name by name with no symbolic
  link on the way and no wait on a FIFO, and otherwise says why on the same screen, in place of the file. The
  file is never rewritten by the drawing. Every summary line is this repository's by one rule, the
  sessions whose folder is in it (a linked worktree too), never Fleet's project name: their TITLE · NOW, the session cards' next step, the
  questions they wait on (or whose route is this root's) and the open requests to them with `q` to the questions board, the routes recorded
  under this root that ended today and the PRs merged today; never written to the file. The backend's `board` operation opens the board for the
  person's edit (made from its template the first time) with a copy of it in `.runtime/board-copies/`, and saves the copy only over the board
  it read, checked again right before it replaces it: a board changed meanwhile is not overwritten (`changed`) and the copy stays (the popup
  names copies not saved). A save tells each steward (flag) session of the project once, the changed lines alone (a line that reads `---` or
  `++ …` is one; blank lines are none), through the steward popup's notice path; every save answers how many stewards there are.
  12-09 (part 2, the writing path; the person: "기억에 의존하면 또 이렇게 하겠지 뭐"): whoever writes meets the rule where they write. A new
  board's first line is the rule as a comment (`<!-- 메모판: 훑어보는 판입니다. … 쓰기: hearting run board -->`, drawn nowhere). `hearting run
  board` (`utilities/board.py`, every harness the same shell command) prints the board as the person sees it, 60-cell lines cut with `…`,
  `+N 더`, what runs over counted on top, then the rule and the file; `add "<one line>" [--part P] [--link F]` refuses a line past 60
  cells, with a line break or with a control character (C0 and C1 controls, a tab among them, the direction controls, U+FEFF; ZWNJ
  and ZWJ are taken), in its words or its part's name (`62칸입니다. 60칸으로 줄이고 자세한 것은 --link 파일로. 쓰지 않음`, exit 1), takes
  a link only to a file the popup would open, and says when a part goes past five (`칸 '사용자 차례' 6/5 · 1개는 판에서 숨음`); `done
  "<line start>"` takes out the one line its words start: none removes nothing, and more than one removes nothing unless exactly one
  line's words are those words in full (that line goes), and it says how many detail lines went with it (`지움 · A · a2 · 딸린 5줄도`).
  Its only target is the root's `board.md`. Both write through the backend's line edits (`session_board.add_line` / `drop_line`,
  and the popup's line keys' change): the board read by the one rule, the one line changed and every other byte kept (a byte
  order mark and bytes that are not UTF-8 too), an item pointed at as it was read, by its key (its part, its line as written and its
  order among the same lines there), its line as written and its detail lines, all checked again on the board read right before the
  write, so an item gone or changed meanwhile is not written over (two lines of the same words and other links stay two) and another
  line changed is no conflict; an added line meets none: it goes after the last line its part holds (never above a code block it would
  take for its detail), in a new part at the board's end, or in a new board from the template, and its link reads back as written (a
  path with a blank goes in `<…>`). A change keeps the line's end as written (a link, a web address, a picture) unless a link is given
  or taken off. One invariant holds every line edit: the board it would write, read by the one rule, is the board it read with only
  that one item put in, taken out or changed (every other item's line, words, link and detail lines and the parts' names as they
  were), else nothing is written. Every write, the person's `e` save too, holds `.runtime/board.lock`, reads the board again right
  before it replaces it, swaps it whole and keeps the replaced bytes in `.runtime/board.md.bak`; a save another write holds off is
  said as such (`busy`), and one that cannot be written (the disk, `.runtime`) as not written, its text kept in its copy. A board with
  no rule line gets it on top the first time a line edit writes it, and the command says so; reading writes nothing, and no line
  already written is cut or rewritten. An agent may still edit the board as any file: the status read watches it, so the panel shows
  the edit at once and no one is told. A session card's injection, when the board stands, says its rule, the command and what runs
  over now (`프로젝트 메모판: 한 줄 60칸 · 칸마다 5개 · hearting run board로 보고 씀 · 지금 넘친 줄 38 · 숨은 항목 18`; the sessions that get
  a card, as the sian chose); nothing tells anyone that it runs over (the drawing, the command and that line show it).
  In the popup `e` opens the board in the person's own editor (`$VISUAL`, else `$EDITOR`, else `vi`) on that copy, over the whole window
  as Fleet's explorer opens (every key the editor's, `Ctrl+]` too): an editor the person knows, none written into the panel. When it ends well,
  a changed copy is saved through that operation, waited for however long it takes (as the steward popup's save), and the popup opens again
  saying what came of it (stewards told, none to tell, only blank lines, nothing changed, or not saved because the board changed meanwhile,
  the copy's path said). An editor that failed (`:cq`, none found) saves nothing; one that ended at once (a GUI editor that does not wait)
  leaves its copy; `q` opens the questions board. Both keys come with the BOARD part: the two changes are released together.
  12-10 (part 3, the line keys; the person: "그리고 편집도 여전히 좀 번거롭고 말이야"): on the board's list `a` stands an input line right
  under the chosen item (after its detail lines; on a part's head or its `+N more ▸`, at that part's end; with nothing chosen or no board,
  at the first part's end, the board made from its template), `c` turns the chosen item's row into one filled with its words as written
  (its indent, list mark and the end a change keeps left out, that end drawn dim after the words; asked of the backend when it opens, the
  list carrying no line, only an item's key and, where it has detail lines, their digest, weighed without that digest and a head's key,
  which ride past the weighing; the host reads no Markdown; a tab is filled as one
  blank; a line holding bytes that are not UTF-8 does not open, `e` edits it whole), `x` takes the item out with what the reading rule gives it (its indented lines and
  fenced block and the blank lines among them; a comment, a `#` title, a rule or a Setext underline between them stays, and `done` is the
  same) and `u` undoes the last `a`, `c` or `x` while the popup stands (on a board unchanged since, byte for byte, a line taken out back
  among the lines it left; else the line put in is taken out and the line changed set back, each only where it still reads as that edit
  left it, and the line taken out goes back under the item before it, at its part's end, or as an add puts it; a line of the same words
  put in its part meanwhile makes it `changed`). The undo is kept by the backend the popup holds while it stands (`heldRead`), never sent to
  the host: `u` carries nothing, and a backend started anew has nothing to undo (`되돌릴 것이 없음`). A part's head can be chosen
  (the mark stands in front of it); `c` and `x` write only on an item. Each Enter (and `x`, `u`) is one write of the `board` operation's
  `line` step (`{op: add|change|drop|undo, part, anchor, text}`, `session_board.line_edit`), the command's own line edits: one lock, read
  again right before the write, one copy, 60 cells, the characters refused (a surrogate with no pair among them), the rule line put on top.
  A line changed meanwhile is written nothing over (`그 줄이 그 사이 바뀜 · 다시 읽음`, the input line keeps its words; a `c` then stands as
  `+` at its part's end, `… · Enter는 새 줄로 넣음 · Esc 그만`, Enter putting its words in as a new line), another line changed is no
  conflict, and an add meets none (an anchor gone: its part's end; the part chosen gone or renamed meanwhile, nothing is written,
  `changed`, and the input line keeps its words). The list is read again, the line written chosen (its part opened
  where it stands past five), and the popup's top row, fixed over the rows that scroll, says what came of it (`넣음 · 사용자 차례 · 감독 1에게 알림`, `고침 · …`, `끝냄:
  <words> · u 되돌림`, `되돌림 · …`; the command's words where a part goes past five or the line is refused or cannot be written). Each write
  tells each steward once, that one line (what was done, its part and words); with none, nothing is told. The input line
  (`board-line.cjs`) is `  + words▏` with `32/60칸` at its right end (the caution yellow past 60: a long old line opened with `c` takes
  deletions only): letters, ←→ Home End Backspace Delete, Enter puts it in (nothing with no words or with `c`'s words unchanged), Esc
  closes it alone; a paste's line break is one blank, a control and ESC are dropped, and it stops at 60 cells (the paste mode is on while
  it stands, whatever the native set); the bytes are read as a UTF-8 stream. What it counts and drops by is the backend's own
  (`session_board.measure`, riding on the board's first list answer past its weighing), so its
  count is the backend's; the backend still judges the line it is sent (60 cells of the words as drawn, which Markdown marks may make
  fewer). While it stands every key is its own (`q` `e` `a` `c` `x` `u` `p` `f` are letters; ↑↓, PgUp/PgDn, the sections and a press
  elsewhere do nothing; only Esc and `✕` leave it), a board read again behind it keeps it with its words and caret (an anchor gone: at its
  part's end), and the terminal's cursor stands at its caret and shows, so an input method composes there (with no input line a table
  popup's cursor stays hidden). Keys: `↑↓ · Enter open · a add · c change · x done · e whole board · q questions · ←→ section`, while
  typing `Enter put in · Esc stop · ←→ between letters · up to 60 cells`; short of rows, `a` `c` `x` are the last to go.

The head, the failure row, TITLE, NOW, the tab row, QUESTIONS, RESOURCES, USAGE and the last row stand in every tab on the same rows: the frame
gives way as though the middle took eight rows, whatever the tab shows (12-02: its three rows without a word, the tab row's rule under it, the
rule under REPO and the GIT row's held place, then go first where that lets any tab's middle stand larger, alike in every tab (before the work
tab's boxes: the work tab's alone, whose request zone stood for the requests; a draw that changes only the beat keeps that answer and lays out
no other tab); the middle's own steps fit what it shows in what is left. With every tab's say in it a taller window does not show the requests
and records tabs' middles less for those rows; they still fold, as before, where the request box takes its two-row form beside them or one of
the frame's own steps, QUESTIONS' borders or RESOURCES, comes back), so switching tabs moves no row of the frame and a 30-row
window still leaves the middle eight rows at least. A tab is one projection of what the model passes on before the rows are laid out (one height
ladder for every tab). The window holds its tab (`work` in a new one, never saved, not carried to a successor host); only a press on a tab's name
changes it; a new question, a failure or a new request does not. The bottom layout and the folded strip have no tabs and are as they
were.

Under the head the panel is a few rows per section (11-15, popup design E), each
a press away from its popup, where the section's own table reads whole: in order
QUESTIONS, the route box, MESSAGES and MEM (beside the native area all of
them; under it QUESTIONS, the route box and MESSAGES). The panel draws no LAB and no SESSIONS
section (11-15, the person: the experiment board and the machine's sessions read in Fleet's own
LAB and session tables, which stay; the panel no longer reads the board or the session table, nor
watches their files). Every other section's head has one form:
its count where it has one, its name tag in dark gray upper case, its counts by
state, and `›` at the right end (11-22: beside the native area no rule between them, `MESSAGES +3                ›`, `MEM                ›`
(11-20: MEM has a popup since), the items one cell in and a message's second row two; under the native area
`messages` keeps its word, its rule and its items as they were). The routes stand in the one thin rounded box, as
v4.36.4 drew it (restored 11-15: the person had asked for the routes to open a
popup, not for the box to go), its title in its top line, with the `›` at the right end of that line as QUESTIONS' (11-22, `╭─ 2 ROUTE ───── ›─╮`;
under the native area `route 2`; 11-17: the title counts the routes alone, `ROUTE` where only requests
stand, and the `PEER REQUEST` word is gone from it, the requests being a zone of the box, below). Nothing opens in place: a press on a
head or on any row of its section opens its popup (11-19, the person: "라우트를 눌렀을때 fleet에서 처럼 스테이지별 단계가
시각화되었으면 한다": any row of a route, its workers' box too, that route's page, Fleet's stage boxes; until its own
reading comes, Fleet's page frame drawn from the panel's values in the cells the reading fills (`routePageFirst`; 11-27, for every form, unit, solo and team:
the head, the legs' band with the producer's own count of its stage line, the picked leg's stage boxes in the colors this screen drew them in, the frame
closed under them; no word of Fleet's frame changes, a team route's head keeps the form word `team`, never `staged`; what only the reading has, a parallel
pair, a loop, the owner's raw strip, stages past the sixteen the panel holds, moves the rows under the band's panel title down, never the head, the band or
the top edge). A route the panel holds no leg band for (an older backend's record, more than six legs, a projection that had to shed these values to
keep every session's route details) is drawn as before 11-27: its stage boxes for a staged route, else its panel box (as is a first screen that cannot be
drawn); the
box's top line the routes popup, the table; a request row the MESSAGES popup, on that request, open: 12-22).

- QUESTIONS (11-16, the person: "질문은 이전처럼 그냥 붉은색 블록으로 감싸는게 모양은 제일 나아" / "붉은 바운더리
  말이야"): one thin rounded box like the route box's (v4.33.1's question box, restored: no ground is painted), its
  name in the top line (`╭─ 3 QUESTIONS ───── ›─╮`, the count in the rose, `QUESTIONS` dim, 11-22: the `›` at the right end of the line), the rows below inside
  it laid out at the box's inner width (nothing cut by the border). The line is the rose (`accent`) where this window
  has a question to answer, dim where only an answer on its way or a wait answered elsewhere stands; mono, eight colors
  and `NO_COLOR` tell the two by the line's weight (undimmed against dim). While an answer is wanted here the box's line
  blinks between the two reds of the waiting blink (`FACES.*.waitBlink`, Fleet's one-second beat) and the letters
  inside stand still; a `◑` and a count of a wait answered elsewhere keep their own letter blink. A section with
  nothing to show inside it stays its head row, and short of rows the box's two lines go after the content rows
  (the section then reads as below). The count is the answer wait's (the `◑답 대기 N` row is merged into
  it, in the question's rose), then the answers sent (one line each, `✓ answer sent · <what was sent>`, while
  delivery is pending and, once received or applied, only until ten minutes after sending), the questions
  waiting here (one row each, in the editor's order) and,
  for a wait answered elsewhere, where (`1 QUESTIONS · answer below`). 11-28 (the person: "선지는 미리 보기를
  날리고 대기중인 선지는 구분이 좀 되게끔 (앞에 답 대기를 붉은 색으로 쓴다던지해서 답 보냄과 표현 일관성을 맞추되 구분이
  되게끔)"): a waiting row reads as the sent line does, `◑ 답 대기 · <its first line>` (`◑ to answer` on an English
  screen: the folded strip's word, `fleet.session_line.ANSWER_WAIT_WORDS`): the word in the answer wait's rose
  (`accent`, 174 on a dark or unknown face, 131 on a light one; weight in mono and `NO_COLOR`), the ` · ` dim, the
  line in the body color (253 / 237), never dimmed and no weight added, on no ground of their own (no fill, no chip,
  no bar). One not answered now (its delivery not confirmed) reads `◑ <its state> · <its first line>`, its `◑` alone in
  the rose, its word dim. Only a request answered here has a row (fix 1): a display reference of one that has left this
  session's waits has none and is in no hidden count, and a changed question held with its draft changes no row's word.
  The panel shows no choices: they are the popup's (the backend sends the panel each waiting question's first line that
  draws, `brief_line`; a line left blank after removing control characters is skipped). Three rows at most; more waiting,
  the hidden count stands on the box's lower border in the route box's form (11-30: `↓ 2 more`, `↓2` where that does not fit; waits
  answered elsewhere and answers sent are not in it; a press on it opens the question popup; folded back to the plain section there
  is no border, and the count follows the name, `2 QUESTIONS +2`, dim). Short of cells the line is cut (`…`) before the
  word, which stands whole while it fits. 11-30 (the person: "그 답 대기에 답하기는 그냥 옆에 뜨게끔 하고 … 두줄로 늘릴건 아닌것 같다.
  그렇다고 바운더리에 걸치면 어떤 질문에 답하는건지 모르니까. 그냥 같은줄 우측에 짧게 붙여놔. 추가 질문 개수 표시는 바운더리에 하고"): the
  first shown wait that can be answered here ends in `↵ 답하기` (`↵ answer` on an English screen), in rose. `Ctrl+]` opens that
  question and Enter sends from the focused popup. Short of cells, the question's words are cut with `…` and the action shortens
  to `↵` while the question can still be identified. The word `◑ 답 대기` stays to the last. Inside the box the red
  letters stand still while the box's line blinks (11-16, the person: "G1에서 질문 바운더리만 붉게 하고, 내용은 흰색으로
  해": the line carries the red, the words the body color); folded back to the plain section (short of rows) the
  word and the action blink as in 11-15. Short of rows the extra rows go first (the third, then the second);
  the first row stays to the last. A press on a sent line opens a read-only view of that question
  and answer as they were when pressed (a secret stays `•••`). The view keeps that text when the board changes or
  the line leaves the panel. Esc/Ctrl+] closes the view and a press on another panel row switches to that row.
  ↑/↓, PgUp/PgDn and the wheel scroll long text. Other keys have no effect in the view.
  A press on a waiting row opens that question, a press anywhere else on the box the question
  popup as before (the question it stood on). 12-29 (the person: "열려 있는 모든 창에 보이고, 답을 고른 창이 받기"): a
  registered question whose asking window is proved closed, with nobody its seat went on to, stands in this box on every
  open window's panel, after the window's own: `◑ [42] 닫힘 · <its first line>` (`◑ [42] closed · …`; the number the
  window had as it asked, `닫힌 창` where none is known). Its popup says over the choices, in the same red and then dim,
  `물은 창 [42]는 닫혔습니다. 고르신 답은 이 창 [2c]가 받아 이어 갑니다.`, and that window takes the answer (`core/OPERATIONS.md`
  §5.14 S5). Answered in one window it leaves every other; one that still has it open in the popup reads
  `이미 다른 곳에서 답하셨습니다` until it is closed, and a question whose own window is open again reads `그 창에서 답`. Eight colors, mono and `NO_COLOR` tell a question to answer here from the
  rest by the box line's weight and by the two words. Nothing else is red but the box's line, the waiting word,
  a wait answered elsewhere's `◑` and the guide line's count (11-15: what waits blinks, above): not an answer on
  its way, not the guide line's words or `질문 변경됨`.
- The route box (spec rules 23-25, 34, 36, 38, 43, 48, 57): the routes the statusline
  counts, then the recent results the producer keeps after them, then the requests
  this session sent (→) or received (←, `✓` closed) with their status and age, every
  one of them shown (no `+N more`); laid out at the box's inner width (12-02: beside the native area, in the work tab, each zone is a box of
  its own, its count and name on its top line in place of its rule, and no request stands there: Tabs, above). 11-17: the box is one box
  of three zones, each under a named rule drawn inside it (`─ direct ───`, `─ dispatch ───`,
  `─ request ───`, in this order; the names are English in every language; it replaces the one
  `├────┤` rule that parted routes from requests since 11-16). `direct` is what this session does
  itself (its route line has no `(direct)` bracket: `● code  title`), `dispatch` the routes this
  session currently holds, then its recent results, and `request` the peer requests it sent
  or received (lines and presses as before). A zone's name and its mark (dot or arrow) have their own
  color: direct orange (208), dispatch violet, request aqua, none a harness color (the harnesses' own are Claude's orange 209, 14 apart
  by CIEDE2000, its light-face pair 166; Codex's lavender 147, light-face pair 25, the Sonnet family's own step on purpose; OpenCode's pale sky 153, light-face pair 31), a status color of the box (working green,
  idle yellow, failure coral, the spinner's vanilla) or the steward pink (an 8-color terminal has none left over: the zones read in
  the default color and the white there). 11-27 (the person: "dispatch랑 request 구분줄에 은은하게 동일 컬러로 해주라"): a
  rule's line (the `─` before the name and the run after it; the blanks keep their dim) is its zone's color one step down (dim), the name the lit color,
  so the zones' rules no longer read as one gray line; where no hue is shown (mono, `NO_COLOR`, fewer than 256 colors) it is
  the dim line it was. Only the color: the words, cells and rows are the same. A
  zone with no rows has no rule, no rows at all is the empty box; a route a request opened stands in
  direct or dispatch like any other. Fleet's session page lists its routes in the same zones and order
  (` ─ direct ─`, ` ─ dispatch ─`, ` ─ request ─`, each line in its zone's color dimmed; its section head counts routes alone), has the PEERS
  line directly under its title row, before MODEL (the numbers of other sessions open that session's page;
  the panel's are plain text), keeps its older bottom row (`PEERS  [e4] · [a3]   PEERS tab ›`: the sessions a link joins to
  this one, messages too, and the way to their tab) whole where the window has no supervision and, where it has, leaves off the
  numbers the top line names (the tab link stays on it where the top line has no room for it), and reads a route staged
  into a single stage as the panel does (`code(team·standard) · 1/1: execute`, was `code (execute ●)`).
  An open registered route follows the shared job-holder observation after a confirmed session
  handover or individual route assignment. The panel, route detail popup and Fleet list that route
  once under the exact current harness and session, before and after the starting window closes.
  They count the same rows. The launch and worker records keep their original identities. If the
  holder's row is absent or current lineage is unreadable, the route remains in Fleet without a
  session's current count. Display links such as a managed window or a launch chain confer no
  ownership. Finished rows keep their existing history and retention.
  Short of rows the content rows give way first (the steps
  below) and a zone's rule stays while one row of that zone shows, also in a box that scrolls. Beside the
  native area a route reads, by who set each row (11-17, the person's route row sketch 5):
  its first row is a state mark and the kind of work with its form and intensity (`● code(team·standard)`: the
  kind word is the one bold word of the route, in the color of its field (11-18: `code` 69, `lab` 214,
  `design` 205, `docs` 180, `research` 38 in 256 colors; the dark counterparts 26, 130, 162, 94, 24 on the light face;
  a route with no such field hue keeps the body color), never dim, in mono, eight colors and `NO_COLOR`
  as the bold body word; the intensity stands in brackets in the same hue at its weight (`quick` dim, `standard` plain,
  `strong`, `thorough`, `adversarial` bold; as dim brackets where no hue is shown) and nothing else goes in them; a
  direct route's word stands there when the record names no intensity; the bracket holds two axes (11-19, the person, in order: "code안에 어떤것인지 의미를 알려주는게 좋지 않아?", "code(unit) 이렇게
  쓰는건 이상한가?", "근데 강도랑은 좀 다르잖아. 어쨌든 전체 절차를 다 밟는 정식 라우트냐 아니면 한가지 일만 수행하는 건지", "unit, one-shot,
  staged을 괄호로 넣어야하나 싶은데", "unit도 어떤 모델을 부르냐에 따라서 강도는 정해질 수 있는 거잖아", "강도도 표기해 항상", "unit과 one-shot의 의미가 딱 들으면 잘 구분이 되나? staged도 그 framed랑 함께 잘 표현이 되는 단어인가? 전반적으로 전향적 검토가 필요해", "team도 괜찮은데?"): the FORM, read as who makes the
  work (`unit` one unit called and one thing done, no owner; `solo` the owner alone doing the whole procedure of its kind; `team` the owner and a worker
  for each stage; English in every language, decided once in the backend and carried as `kind_form`; the command's `--shape solo|staged` is the
  `solo` and `team` shown here), and after a `·` the
  INTENSITY, always written for `solo` and `team` (`● code(solo·quick)`, `● lab(team·strong)`); the color and weight of
  the whole bracket are the intensity's (as above). A `unit` route has no intensity on screen (11-20, the person: "unit에는 강도를 표시안하는게 맞겠네": it does one
  thing and has no procedure to weigh, so `quick` was always the same blank value; the record keeps it, only the text leaves it out): `● code(unit)`, its
  bracket the plain weight in the field's hue (dim where the field has no hue), as any bracket that holds no intensity. A record with no intensity reads the form alone, a route with no form (a frame, an older
  record) its intensity alone, an older unit route that records no field its bare `unit`, a `direct` route none, and a unit a worker called no
  bracket. Short of cells the `·intensity` tail goes first, then the bracket as before. The stage line never leads with `staged`
  (`code(team·standard) · 3/6: execute`; the stage box's title `3/6: execute`); the route's time stands at the right end of this
  row, the middle text going first short of cells, then the chain behind and the intensity, the kind word and the time
  staying), the chain of kinds it
  continues leading it (`frame ✓ → code(team·standard)`: what is behind dim with `✓`, this one bold;
  `research ✓ → draft ✓ → code(team·standard)`), then its title two cells in on at most two rows
  (the second ending in `…`), then the owner two cells in (the mark, the doer's recorded role as a dim label, then harness,
  model and effort). In the expanded side panel (11-30: a unit route's worker and a frame leg too, no `CTX` row of its own for any doer), the owner's and workers' CTX values end in one column at the right edge of
  the workers' content, inside the border of a closed box. At 50 panel cells and wider the percent has a five-cell gauge.
  Narrower panels show the percent alone. Short of cells, effort goes first, then the gauge, from every row of that route at once (12-30: where one of
  them holds its harness beside its model only without it), then the harness, then the model is shortened.
  Under it the session's NOW stands on one row
  four cells in (the value Fleet's session rows carry for that session, handed over by the cache producer from the job it already
  read: no read of its own; a word wider than the row is cut by cells so no row is wider than the box; the row
  ends in `…` where it runs over, with no row where the session has no NOW; 11-30, the person: "라우트나 에이전트들의 NOW는 한줄로만" and
  one row; its color is as it was, bright while the session works or waits and dim otherwise: a dimmer NOW was tried and dropped, the person's answer "NOW  어두운것만 빼고 반영"), and, for a route with a stage list, the stage line (`staged 3/7: execute`,
  `map-reduce 2/3: analyze`: the route's own shape word, none when the record names none, then the
  position; a failed stage keeps `✕`, a done one `✓`; with no stage running the next stage and
  what it waits for). A route whose owner is not known draws its mark and its context at the right edge of one row; its time is on the first row.
  The owner's mark spins while it works alone and is a dim `●` while its workers run. A route its owner
  does alone has no stage line. An owner's live workers (`workers_live`) stand under it, each as a session of its own
  (its mark, `worker`, harness, model, effort and right-aligned context, then its NOW on one row). The worker's time
  ends the NOW row (the value is cut with `…` before it). With no NOW it stands before the context on the first row. With no context the worker's time ends
  the first row when it fits. The stage line carries the stage name and its color.
  11-18, the person: "worker 부를떄 stage ~ 부분을 블록의 상단에 그려서 그냥 worker는 박스에 넣어도 되겠는데?" / "박스 여부는 내가
  골라가면서 볼 수 있게 그냥 옵션에 좀 넣어줘": the setting `worker box` (`closed`, the default; `open`; `none`, in the settings editor
  and `session-shell.json` as `worker_box`, previewed at once and saved with Apply) puts the workers of the route's stage in one box
  under the owner, two cells in, the stage text (`staged 3/6: execute`, the current stage's name blinking as it did) on its top
  line and no stage row apart: `closed` has four dim borders (the right one in one column whatever the text's widths), `open`
  only the top line and the left side, `none` the stage row and the workers hung by `↳` four cells in (their NOW eight
  cells in), as before. A route with no workers has no box: its stage text is on its first line (`· 3/6: execute`) where the name has room there, and where it does not (the default width among them) its stage row `staged 3/6: execute` stands under the owner (11-18, round 5); a frame route's legs have none either. Where the closed
  box's text would be under 24 cells wide it is the open one; short of rows its closing line goes first. A frame route has no owner yet: `● frame → ??`, its two legs (`frame`,
  `alt`) straight under it where an owner's row stands, with no arrow (12-30, the person: "일반 라우팅의 owner, worker 표시와 frame에서의 frame 쪽 하네스 표시
  방식이 좀 다른것 같네?", then 「둘 다 이대로 바꾸기」), and, once both are done and the direction
  is asked for, `◑ frame → ?? · waiting for direction` (not blinking); the person's choice
  continues the same route in the same place (`frame ✓ → code(standard)`), no new route stands
  beside it. Exactly one thing blinks per route, on Fleet's beat: the current stage's name while a
  stage line stands (so no `●` follows it), else the first row's mark. The role column is six
  cells (`worker`) in every route, so the harness starts at one place after the role; a route that records no role has no such column, and a unit
  route's is as wide as its unit's name. Short of cells the values go from the back, whole: the chain behind, then the
  intensity (`● code`), the stage line's word `staged` (`3/7: execute`), effort, the
  gauge, the harness. Short of rows, the closed box's closing line goes first, then each NOW's row (11-30: a route's and a worker's NOW is one row at
  every height, and its context stands on the identity row beside the model, so no second NOW row and no `CTX` row is given back);
  owner and worker lines then take their existing one-row form with its percent and time columns. A unit route's row gives up its values in
  one order at every height (11-30, review of #2028): from the gauge's five cells to the bare number before each step, then the effort,
  the harness, the percent, the time, the model; the unit's name is the last to stay, with the percent beside it only where not even the model has room.
  A route that records no kind carries its time at the end of its title's first row, the cells set aside before the title is fitted.
  Then the stage line goes (the workers' count, `· worker 2`, ends it), then the workers go, then every route takes one row.
  A request (11-16, the person: "양식을 맞추자. [6c] claude opus 5.5 xhigh 이런식으로") reads as a
  route's doer: beside the native area its first row is its mark (→ sent, ← received, `✓`/`✕`
  closed; 11-27, the person: "방향만 다르면 화살표 방향만 반대로 하면 되는걸 왜 삼각형을써? 메시지는 안그러잖아":
  a received request wears the received message's `←`, no longer the small triangle; 11-27, the eight marks, the person: "여덟
  가지 모두 지음": a closed one keeps which way it went after its result, `✓ ←`, `✕ →`, the result in the passing green or the
  failure red, a cell, then the direction in the request color; a record with no direction of its own takes it from the side it is
  on, and with neither the result stands alone), the other session's Fleet number, then that session's harness in
  a route row's color (`← [6c] claude`; 12-01, the person: "request 형식에 모델명은 제외하게끔 하자. 모델은
  바뀔수가 있으니까. 하네스까지만 쓰면 될것 같네..": the model and effort are no longer drawn, the harness alone names
  what the session runs, and a session that is gone keeps its name alone; 11-18, the person: "세션 id 외에도 repo
  위치까지 request는 표시를 해주는게 좋겠네": the other session's repository name, dim, right after its number
  (`[c2] other-repo`), the one Fleet puts on the session, not drawn for a session of this window's own repository or where it is not
  known; it stays after the harness and age have gone, the title going before it), with
  the age at the right edge where a route keeps its time; two cells in, the title (`…` where it
  goes on) where a route's title stands, and after it the status, dim, on that same row (11-30, the person: "일부답, 최종답은 정보량도
  별로 없는데 1줄이나 먹네": the status takes no row of its own; `title · partial answer`, the title the part cut; and "끝난 요청은 ✓만 남긴다":
  a finished request writes no status word, its `✓` says it, while the other states keep theirs)
  (`open`, `partial answer`, a sent one not yet seen `sent`/`delivered`, or `awaiting delivery` and why while its
  message has not gone in (11-17, `peer-steward show`'s words), a rejected or cancelled one in the failure color). 11-30 (review of
  #2028): the row says which request it is before it says why: where the whole title and the whole reason (`awaiting delivery · text stands in
  its input · …`) do not fit the row, the backend's short `status_head` (`awaiting delivery`, with or without a reason after it) goes to the
  head row (`→ [c2] · awaiting delivery`, cut with `…` where even that is short) and the title keeps the whole row under it; the whole
  reason is read in the MESSAGES popup. The request takes the one-row form when every route does: mark,
  number, harness, title, ` · ` status, the age at the right edge. Short of
  cells the age goes first, then the title is cut with `…`
  (past that the harness goes, then the title); the other session and the status stay. Under
  the native area a request takes that one-row form (`requestForms`). The MESSAGES popup lists all requests delivered to the panel. The `request` zone shows three at most (beside the
  native area the work tab has none and the requests tab shows them all: Tabs, above), in the
  same order when scrolled. Received open or partial requests come first, then sent requests answered, refused or withdrawn in
  the last 15 minutes, then the rest in the backend's order. The rest count as `+N` on the zone rule or the ROUTE lower border
  when the rule cannot show it. Press the count to open MESSAGES. A closed request stays 15 minutes after
  it closed, sent or received (11-16, the person: "패널에 요청 받은 기록이 안뜨네?": the receiving
  window shows it answered, `✓`, dim); a sent one also until its last answer or cancel notice
  has been seen (at most 7 days), and then only `show` lists it; a request whose message is
  not confirmed yet stays with `not confirmed`. The
  bottom layout keeps one row per route: title, harness·model·effort, context, then the
  kind (`code(standard) · staged 3/7: execute`, a failed one `code(standard) · staged 2/3:
  execute ✕`, `research(standard) · map-reduce 2/3: analyze`, a route with no stage list `lab(quick)`), then the open tool, and the elapsed
  time at the right edge (short of cells the kind word goes, then the tool, then the word
  `staged`). The box's line is the route line's color (the
  failure color while a current route has failed; 12-02: beside the native area each zone's box takes the zone's hue, Tabs above), its count
  pulses while a route of it runs (each zone box's its own), and no empty row parts two routes; with no rows yet the producer's own label
  stands over a `Checking` row, and a known empty list draws no box. The `route line`
  setting picks what a route keeps in its one-row form short of cells: `time` the
  elapsed time, `model` its context.
- MESSAGES (11-26, panel B; the person: "메시지 형식을 좀 더 다듬어", then picked "메시지는 본문과 시각을 한 줄에"): beside the native area one row
  each (12-02: up to two, Tabs), `← [d2] Review is ready                  09:01`: the arrow in its direction's color, the other session's number, the text's first
  meaningful line in the body color (cut with `…` within the cells left), and the time (dim) at the row's right end; harness, kind and the
  delivery state are the MESSAGES popup's. `+N` on the head counts the rest, as before. Under the native area (and before 11-26 beside it) the
  recent messages are two rows each as v4.36.4 drew them (spec rule 31, restored 11-16, the
  person: "메시지 형식은 퇴행했네? 최대 5개 정도로 늘리고, 그전에 원래 형식으로 돌려"): the head (the arrow in
  its direction's color, the other session's number, then dim harness, time, kind and a sent one's
  delivery state, which for a message that has not gone in is `awaiting delivery · why` (11-17): the first word stays whole
  and the why goes on as far as the row reaches, ending in `…`; short of cells kind, harness and time go first) and, two cells in, the text's first
  line in the body color (`…` where it goes on); three at most (`MESSAGES_MAX`; five until 11-20, the person: "대신 MESSAGE도 최대 3개
  정도로 다시 줄이고"), `+N` counts the rest. A message whose
  other end is this session itself (a session-tidy notice to its own seat; 11-16, the person: "메시지에 스스로 보내는
  메시지가 잡히는건 좀 불필요하지 않나?") is no message between two sessions: the MESSAGES rows, their popup, the folded
  strip's count and Fleet's session page leave it out (`peer_message_rows`, the one place they read them; Fleet's links
  already need two different ends), and the tidy line still says it. The requests stand once, in the route box (above); the
  popup reads both whole, the requests first (a request's numbers, reports and
  sealed body; a markdown table in the body drawn as aligned columns by Fleet's one table rule,
  `transcript.table_parts`, its other lines wrapped as before). A received message comes as one line
  (the backend joins its text), so it has no table. A received peer message is listed whatever carried it in (its own
  prompt, a hook comment added to another prompt, a tool boundary, a native queue): the receive path keeps its one
  display line in `peer-received/<key>.json` beside the prompt frontier (11-17), and runtime notices keep their own
  eight places, so a run of completion notices never pushes it out.
- MEM: the newest saved memory records of this repository and the global ones
  together (11-15), newest first, five at most (`MEM_MAX`; three from 11-18, the person: "MEM는 최대 최근 3개만 띄워도 되겠다", to 12-02), from the journal Fleet
  reads (the newest `add`/`supersede` rows of its project, and the global ones of the same read); 12-22: from the memory store itself (`collectors/memory.newest_records`),
  for the journal keeps its last lines only and one long expiry pushed every save out of it, and a tidy's or a decision's save was never counted. A record's age is the
  journal's time while it still has the save, else the day the store knows (`<1d`, `2d`: no hour made up, no new-memory dot); a machine's own `herdr-recovery-record` is
  left out; a store that cannot be read leaves the journal's rows as before. 11-20 (the person: "메모리 내용은 한줄로 바꾸고 (지금은 두줄이네)
  메시지 처럼 팝업이 가능하게"): one row a record (12-02: up to two, Tabs), as a message's one-row form (spec rule 46 (b) drew two rows from 11-16): its mark (`◆` durable,
  `◇` working, `·` for a record naming no tier), its age and its kind dim, then the stored headline (else the start of its snippet) in the body
  color, `…` where it goes on (`◆ 10m decision headline`; short of cells the kind goes first, from every shown row together where any shown row's headline would be left under 14 cells (12-01: rows with and without the color cue do not mix; 12-02: a second row counted where the first keeps four); the
  mark and the age stay). 11-27 (the person: "그 앞의 종류가 중요한데 그거 에따라서 컬러를 부여해주고"; of the design's two, "세 무리"): the kind word
  alone takes the color of what that kind of record can be for a worker, here and in the MEM popup: the request zone's teal
  (`zone_request`) for a preference carrying a `unit:` or `field:` label in its capsule topics (the labels a worker's prompt is given records
  by), the dispatch zone's violet (`zone_dispatch`) for every other type the worker bootstrap's own type fence takes
  (`mem_base.BOOTSTRAP_TYPE_FENCE`, read from that file and evaluated as it is, never copied; an unlabelled preference is this), and dim as
  before for the rest (reference, fact, project, artifact-pointer, lesson …) and wherever the fence cannot be read. The type and the topics
  are the shown record's own as stored now, old records and new alike: the read-only query that gives the record's headline (Fleet's
  `collectors/memory.py`, `SELECT id, headline, type, topics … WHERE id IN (…)`) gives them too, for the record the row shows (its headline
  id: the replacement where one was superseded); the type is judged whole and only the word drawn is cut. Where that read has no such
  record (the store unreadable, the record gone) the journal row's type stands with no labels: a preference violet, an unknown type dim.
  Nothing is written for it: the memory system's writes and its journal rows are unchanged. The backend decides the group
  (`session_panel.memory_group`) and the panel picks the color by it; a label is never guessed from the headline or body, and the color
  says what the kind can be, not whether a worker was given the record. The cells, words and cuts are unchanged, and a colorless terminal
  draws the same cells as before.
  The head is `MEM                ›` (no rule since 11-22): a press on it, or on a record (`popup:MEM:<n>`), opens the MEM popup. Short of rows MEM shows two
  records, then one, after the messages took the one-row form; no section without a journal row.
  The MEM popup (12-22, the person: "팝업 보드쪽 가독성을 높이는 작업은 계속 필요하겠어", then the picked sketch) is the list screen of STATUS, BACKLOG and
  MESSAGES (`status-list.cjs`, `panelView.memoryEntries`): the newest 90 records (`session_panel.MEMORY_LIST`; the same query as the panel's five,
  `newest_records(…, whole=True)`, so no `herdr-recovery-record`) by day, `Today 54 ───`, `Yesterday 3`, then the date (the store keeps no time of
  day). A record is two rows: its mark, its kind in its group's color (one width for all), its title in bold and, for a global one, `all projects`
  at the right end; then what a decision chose (`Chosen: …`, green: its body's `고른 답:` line, the word `tidy_decisions.py` writes in every
  language), else how the title goes on, else the body's start. The title is a decision's question without its `[결정]`, else the stored
  headline; a headline that only repeats the body's start is not said twice. Enter or a press opens one in place, behind a bar: the body whole in its
  own line breaks, going on from what the head row says (a title it cut stands whole). Short of cells `all projects` goes, then the kind, and the
  opened rows say them. A record pressed on the panel (`popup:MEM:<n>`) stands chosen and open; the head's press opens at the top. The records and
  their bodies are read when the popup opens (`askTable`, the backend's `memory` popup), and again only when the panel's own newest five changed; the
  panel's redraw reads five and no body. Until they come the five stand with `loading` under them, or `could not read`. An answer past 200 KiB cuts
  its longest bodies, each ending in `…`.

- USAGE (spec rule 59, 11-16, the person: "그 라우트는 다른 하네스도 쓰니까 usage에 3가지를 전부 띄우는게 좋겠어" / "구분줄을
  USAGE로 해서 넣자"): the section at the panel's bottom, its name row `USAGE` (as MESSAGES' and MEM's, no rule since 11-22, no `›`: it
  opens nothing; the thin rule that parted MEM from the last row became it), then one row per harness in Fleet's header
  order (Claude, Codex, OpenCode): the harness's name in its Fleet hue one step down (11-16, "하네스 이름도 어둡게 원래 테마 컬러를": claude 130, codex 104, opencode
  110 on a dark or unknown face, 166, 68, 31 on a light one, `FACES.*.harnessName`; none in mono, eight colors or `NO_COLOR`), then the windows that harness reports as the last row showed
  them (`5h 12%(↻ 2h) │ 7d 66%`, Fleet's level colors; a window not reported is left out; a harness with none reported reads a
  dim `?`). The values are the usage records Fleet already keeps (`~/.local/state/agent-fleet/usage/<harness>.json`, read
  by `usage_cache`; this window's own harness keeps the values its panel observed, a Claude callback included); nothing is
  fetched, and a change to any of the three records redraws the section where the 5h/7d row was redrawn. The last row
  carries the gear and the fold button at its right end; the last harness's row stands there while it fits beside them,
  else it keeps the row above and the buttons stand alone. Every harness window shows the same three rows. 11-27 (the person:
  "USAGES는 좀 더 이쁘게 행과열을 맞추고"; of the design's two, "USAGE 공통 열"): where the three rows report the same windows (11-28, the
  person on v4.81.0: "usage에 상태 파악해라 진짜 최악이네": the windows of time by name and order, the model windows by name; no window a
  harness does not report is drawn as `?`), they share one set of columns, chosen once from those windows (the windows of time in their order, then the model windows in the order seen; a row that gives
  way for rows moves no column; 11-28, review of #1911: which window is a window of time and which a model's is what the producer knows,
  `session_panel.quota_windows_parts`, sent as the row's `columns` beside its unchanged `parts`, never guessed from a label such as `wk`,
  `mo` or `4w`): each window the same width in every row, its name left and its value right-aligned in four cells, then, where some row has that window's reset time, a time column (a dim
  `(↻ ?)` where the row has the value and no time; blank where it has no value), two cells between windows, the harness names one
  column (`claude   5h   9%(↻ 45m)     7d  72%(↻ 3d 0h)  opus  86%` at 60 cells: 5h at column 12, 7d at 31, opus at 49). Short of cells
  the time columns go in every row together, then the model windows from the last, each value whole; a window of time with a value
  never gives way to a model window, and 5h and 7d stand side by side to the end (at 44 cells `5h` 12, `7d` 21, `opus` 30; at 36 the
  model windows go). Where the rows report different windows, where those of time cannot all stand in one set of columns, or where a
  backend sends no kinds, each row is fitted on its own as before 11-27 (its reset times, `│`, the last row beside the buttons), giving way in the last row's order (11-28: back to the design the
  person approved on 11-13): the reset times, 5h, the model windows from the last, 7d (`7d 66% │ fable 70%`, then `7d 66%`) — except the OpenCode row since 12-09 (the person: "usage opencode에서
  패널이 비좁으면 잔여시간 말고 5시간을 없애. 그리고 wk는 7d로 써"), which gives up the windows of time (5h) first and keeps its reset
  time longer, then the reset times, then the model windows from the last, and keeps 7d to the end. The stored label `wk` shows as
  `7d` (renamed where a payload becomes display values, `native_display.quota_windows`; the stored record and
  `harness-capacity._OPENCODE_WINDOW_DURATIONS` keep `wk`, the explorer's aliases read either). The
  last row is not laid out again beside the buttons (its columns would move): it shares their row only where it fits there as it is (at
  36), else the buttons stand on a row of their own (at 44 and 60: one row more than before, whatever the height; short of rows the
  sections above give way for it as for any USAGE row). Values keep their colors. Under the native area it stands as beside it, as rows
  are left. The folded strip is unchanged.
- RESOURCES (11-18, the person: "패널 제일 하단에 RESOURCES도 띄우자. USAGE 위에 그리고 어떤 세션이 잡고 있는지만 추가로 표시하고"): beside the
  native area, the section right above USAGE, its name row `RESOURCES` (no rule since 11-22, no `›`: it opens no popup; 11-26, panel B: one still rule
  without a word stands right above the name, above `USAGE` where every equipment row is folded, and short of rows it goes first), then for each host (this
  machine first, then the configured hosts, eight at most) one row, its name and `CPU 34%  MEM 61%`, and under it every GPU of the host in its number's order side by side (`  GPU0 92% 21/24G [3b]  GPU1 0% 0/24G  GPU3 58%
  14/24G [c7]`: no gauge of the use since 11-18 ("게이지는 없애자 ... 가로로 나열"); the use is its number, in Fleet's level color (green, yellow from 50, red
  from 80); the memory; and the Fleet numbers of the sessions that hold it (12-11: by any id a session answers to, a resumed session's earlier
  one too, a session's own id before another session's earlier ids, and for a session no panel draws by the number Fleet's tag registry
  holds for it, read once a pass and not where another session of the pass wears that number), nothing where its holder is no session,
  has no number yet (an unconfirmed row) or is not known (12-11, the person: "[?] 대신 그냥 아무것도 띄우지마": no `[?]`, no program name);
  a GPU nothing runs on
  is the same group with the sample's own values and no session number, the whole of it `dim`, the use too and not in a level's color, since 11-19:
  "빈 GPU도 일관성있게 표시해줘. 그냥 0% 0/48GB 이런식으로 해놔. 컬러만 좀 어둡게 하면 되잖아. 0%에"; the host row has no count of them any more), two cells in and two cells
  apart, one grid for the whole section since 11-19 ("그리고 GPU 표시를 행과 열 간격을 맞춰."): every group of every host the same width (the label left-aligned to the longest label, the use and the memory right-aligned to the widest, the session numbers left-aligned after them and blank where a GPU has none, the last group of a row not padded behind), the same number of groups on every row, one form for all groups (memory, then use go together), and the host rows aligned the same way (the name column as wide as the longest name, each stat's value right-aligned; MEM then CPU are given up for the section before a name is cut), onto the next row where they do not fit and never splitting one GPU's group; a host whose GPU values were not read has no `?` groups but its
  one word why, dim, on the row under it (12-11, the design: "GPU 값을 읽지 못한 호스트는 `?` 칸 대신 그 까닭 한 마디": `연결 못 함` not reached,
  `읽기 못 함(드라이버)` a driver that does not match its library, `읽기 못 함` otherwise; then the sessions holding its GPUs where the sample
  knows them), a host with no GPU is its one row. A memory gauge stands right before the memory number since 11-19 (the person, on v4.59.6's panel: "가로로 길어지면 RESOURCE에
  게이지도 넣어주면 좋고"; `GPU0  93% ━━━━━━━━─ 21/24G [3b]`) and only where it costs no row: the rows come first, the gauge is what the width leaves. It is
  Fleet's VRAM gauge (the memory ratio's fill by `render_gpu._gauge_segs`, the level color by `_resource_level_key`; a GPU nothing runs on has all
  of it `dim`, an unknown memory is Fleet's empty track), drawn by the producing side at each width 4 to 10 (`gauge4` … `gauge10`, as a route's
  context gauge is) and picked, never refilled, by the panel; the same width for every group of the section, the widest 4 to 10 the room allows.
  It stands only where the rows are as many as without it and it has 4 cells at least; the groups to a row may be fewer than they would be (a
  width for three where every host has two GPUs gives each row two and the rest to the gauge; the count that gives the widest gauge with as
  many rows wins). Not in the forms without the memory, not on the host rows; where it cannot stand the section is as it was without it. Short of cells a GPU's group gives up its memory, then its use, and keeps the session number (every group takes the
  form that lets the widest stand alone); a host row first cuts the name with `…` (to 12 cells at least; 12-01, the values stand before the name does), then gives up `MEM`, then `CPU`. The values are Fleet's own
  compute-host sample (`compute_hosts.collect`, the sample its RESOURCES view draws): a probe costs the servers an SSH read each, so the
  resident producer takes it only while a side panel that draws the section is open (the host's projection request carries `side`;
  `panel_projection` then touches `.resources-wanted`, at most every 20 seconds, and the producer reads no host once it is 90 seconds old),
  at most once in 60 seconds however many windows are open, in one short-lived thread its pass never waits for, and not at all while Fleet
  is open (Fleet's own ten-second pump leaves each sample in `resource-sample.json` beside the cache, and a sample younger than the period,
  whoever took it, stands in for a probe). It keeps the last result in the cache (`resources`, bounded:
  eight hosts, sixteen GPUs each); the panel reads that cache only, never a host. 12-11 (the person: "resources도 떴다가 사라졌다가 그러네
  애초에"): a sample's age is counted at the producer's pass that carried it (the projection's `observed_at`), not at the panel's read, so
  the wait for the next write no longer counts (the projection itself is shown only while it is fresh); at its pass a sample is at most
  the period, its round of up to the collector's 40 seconds and one pass gap old (measured under load: gaps of 60 seconds at most, 26 to 90
  earlier), and it is not drawn once it is older than five minutes there (it was two and a half by the wall clock, a 30-second pass's
  bound, and the section came and went while Fleet was closed); a round that fails or runs late keeps the last good sample rather than
  leaving nothing, a pass that could not read the displayed sessions whole (or failed on the way) publishes the last view as it was, and
  the producer leaves its good samples in `resource-sample.json` as Fleet does, so a producer that starts again (a new release) draws
  from the last one at once. A reason why a host was not read that this release does not know (a newer producer's) is left out for that
  host alone. A window with
  no producer, no configured host and no local sample has no section. The existing `MEM` section is the saved memory records, not
  the machine's memory, so nothing is merged with it. Short of rows it gives way before any other part of the panel (its GPU rows,
  then its host rows), so the sections above and USAGE stand as they do without it; 12-11 (the design's "한 줄 요약은 끝까지 남김"): its name
  row then stays with a one-row summary after it, `RESOURCES  GPU 3/10 쓰는 중 · [0f]` (the GPUs a process runs on, of all the sample has, and
  the sessions holding them; the GPUs outside sessions are not counted apart; cut with `…` where the row is shorter;
  `session_panel.resource_summary`, the panel's `resources_summary`), the last of the content to go (before 5h/7d only), so the section no
  longer comes and goes with the other sections' rows.
  11-27 (the person: "RESOURCES는 기본값을 접은것으로 두고 그때는 서버별로 1줄로만 뜨는 형식으로 좀 고쳐보자"; of the design's two, "세션 먼저"): the
  rows above are the section opened. It stands folded: one row a host, its name and then, as many as fit from the first and one cell apart,
  `GPU 2/4` (the GPUs a process runs on, of all of them; a host with no GPU `GPU 0/0`), the sessions that hold them (each once in the host, in
  GPU order, `[4f][b2]`; none for a busy GPU whose holder is no session or not known, 12-11), `max 92%` (the highest use the sample observed, `max ?` where it
  observed none: no 0 is made up; none for a host with no GPU), `CPU 34%`, `MEM 61%` (`atlas GPU 2/4 [4f][b2] max 92%` at 36 cells, `CPU` from
  44, `MEM` from 60); the words dim, the values in the body color; which GPU a session holds is read open. The backend sums the sample up
  (`session_panel.resource_brief`, the host's `brief`); a backend that sends none draws the section open and its head takes no press. A press on the `RESOURCES` head opens
  the section (the same cells as the open rows above) and another folds it again: the window holds which while it is up (`host.cjs`
  `resourcesOpen`, as it holds the route box's scroll; no setting, nothing saved, not carried to a successor host), so a new panel stands
  folded. The head's words are unchanged and no key is bound (the panel has no focus on its heads). Folded, the section counts one row a host
  (`resourceLines`, `resourceGpuTotal` 0); short of rows it gives up its hosts from the last, then stands as its one summary row (12-11),
  and the sample's age bounds it as before.
- The window's last line (spec rule 60, 11-16, the person: "맨 아래줄이 비면이 아니고 항상 비우라고 그냥" / "디렉토리 경로가 뜨던데,
  그걸 모든 셸에서 통일해도 좋겠네. 대신 hearting version은 우측으로 붙이고"): in every harness the row at the bottom of the
  native screen where the harness drew its own line (Claude's statusline rows, Codex's footer row with its thread id and
  fields, OpenCode's bottom bar with its folder, context and cost) is the shell's one line, always: the working folder
  at the left (the home folder as `~`, cut from the front with `…`), a dim `hearting v<release>` at the right end (the
  release folder this window runs from; a newer installed release waiting puts its words, `새 판 대기` /
  `New release waiting`, in its place). What the harness drew there is not shown; the shell paints over the row in its
  painted copy only and keeps reading the native screen (Codex's thread id, OpenCode's context) as before, and Codex's
  `status_line` setting is left as it is. OpenCode has no setting or plugin slot that hides its bottom bar (checked in
  the installed `@opencode-ai/plugin` types and the documentation), so the shell's own paint is the way. Only what the line
  alone showed moves: OpenCode's cost (from the session record Fleet reads) stands in that window's panel on the row under
  MODEL, in its value column, after the MCP count (`MCP 2/3 │ $1.23`; 11-27: the context gauge and percent end the MODEL row). A window started without the shell is untouched. The row is found only in the
  harness's own layout, and what is not found is not covered (review of #1662): Codex's footer is the status row and the help
  row (or the one thread-id status row) after the composer's last `›` row, the status row opening with a word, a number or a
  path, not a sign (`↳ queued`, `⏎ to send`, `■ stream error`) and not a draft line that begins with an id. A row with only the
  selected thread id and optional spinner also carries the folder and version after the composer's blank or ruled separator.
  This works with the full help row, a compact agents hint or no help row. OpenCode's bar is the
  row with `ctrl+p commands` and the folder row right above it, never a `/`- or `~`-led row without that bar.

The panel paints no clock and no last-input row. A value that was not
observed is left out, never painted as `?` or an estimate. When rows run short they give way in this order:
RESOURCES (11-18: its GPU rows, then its host rows; the idle count goes with its host row; 12-11: its name row with the one-row summary stays,
the last of the content to go, before 5h/7d only); empty rows and a value's further rows
(title, NOW, a route's title); then (11-20, the person: "MESSAGE, MEM은 좀 더 세로길이 따라서 과감하게 표시 줄을 줄여버려 1~2줄 수준으로" and "NOW·QUESTIONS·ROUTE가
MESSAGES·MEM보다 먼저 자리를 받게") MESSAGES and MEM go down before any other section gives a row, in this order: MEM's
every message takes the one-row form (`← [e7] text`; beside the native area every message has it since 11-26, the rows counted as two until 12-02); MEM shows two records;
MESSAGES two messages; MEM one record; MESSAGES one message (`+N` on its head counts the rest): from six rows (a record is one row since 11-20) down to two rows, then one;
then the question's extra waiting rows (the third, then the second; 11-28), its action row and the guidance line;
the structural rows (the SESSION head's own row, which then takes MODEL's value and row; 11-26, panel B: MODEL then stands on its own row and the rule over it on a row B's forms left; the question box's two border lines); then the
route box's own steps (11-17: its zone rules are not among them, they stay while a row of the zone shows), every
route at the same step (v4.36.4, spec rules 34 (b), 38,
48 (c); 11-18): the workers' closed box becomes the open one, then each NOW's row goes (it is one row at every height; the context is on the identity row, never a row of its own)
and the workers take their compact one-row form. Next the workers go (the kind row ends with
`· worker N`), the kind rows go, every route takes one row; then the box shows fewer
routes and scrolls in place (the wheel over it), down to one, its border counting
what it hides (11-27, the eight marks: `↑ 2 more`, `↓ 3 more`, so the counts do not read as Git's `↑2 ↓1` on the REPO row; where
that whole note does not fit its border, or would cost the title the short form leaves, the count stands in the short form `↑2 ›` /
`↓3` as before, so no width loses it; it takes the rows of its tallest window, so the wheel moves
nothing else); then Git; then MEM gives its row, then its head, then (11-16) the USAGE section's rows of the
harnesses that are not this window's (the last first) and its name row, then MESSAGES gives its row and its
head; then the route box (11-20: after MESSAGES and MEM; v4.36.4 had it before the
running jobs and them before MESSAGES); the running jobs; the question's head and first row stay to the last (its box's two border lines go after its content
rows, before the structural rows below them); this window's own usage row last of all. Rows a later step frees beyond its need go back to the steps
before it, the most important first. A section is placed whole or not at all; the
rows left over stand above MESSAGES and MEM (which keep to the bottom, with their
press targets), or under the last section when there are none. A row that gave way and goes back goes back to the next step in this order (MESSAGES, MEM, a list item, a NOW's further row): the line that no longer stands between CTX and TITLE is not one of the steps, so the row it freed goes to whichever of those comes next (as does the row the CTX row left when it joined the MODEL row, 11-27).
Groups are divided by `│`, stages joined by `›`. Fixed words are English
(`context`, `route`, `messages`, stage names, `5h`/`7d`, the section names
`QUESTIONS`, `ROUTE`, `MESSAGES`, `MEM` with their counts
first, Fleet's tab names); only real content and language-dependent text follows
the screen language: the answer wait reads `◑답 대기 N` on a Korean screen and
`◑ to answer N` otherwise, Fleet's same strings. Times use Fleet's spaced form
(`45m`, `3h 20m`, `3d 0h`) for elapsed time and quota resets alike.
Variable-width text (titles, message
bodies) is cut with `…` before fixed-shape values (percent, glyphs, elapsed
time), in two-cell Hangul and emoji as well. Claude's exact statusline callback
remains the source of its values; the panel shows them in the same groups as
the other harnesses.
Fields already painted in a native-owned status area are omitted from the compact duplicate.
Physical exceptions are explicit: the native scroll gutter (and, in a window the shell does not host, each harness's own
last line; inside the shell it is the shell's line, spec rule 60).
Native-owned spaces are not recolored or resized to imitate another harness.
Question interiors have one blank cell on both sides. Route state and shared
verification codes use the operator language; missing records remain absent or
unknown. Shorten displayed heads to seven characters and wrap route evidence at
token boundaries, omitting empty fragments rather than repeating separators.

The header keeps settings and observed model/effort in view even before session
binding completes. Native-selected display evidence is independent of question
or route binding; configured defaults never masquerade as observed selection.
An official startup callback's active-model field may travel with its existing
birth-checked lifecycle event, without another observation pass or event. This
display field never selects a session or authorizes input.
A native source that exists but was not read (an I/O error, a replacement
during the read, or a failed read of a readable OpenCode database) keeps the panel's last model and context for the same live
session, as Fleet's native reader does; the next projection reads it again.
Another session, a new process, an absent or refused source and an ended
process still clear them, and an unobserved value is never made up.
Beside the native area the two cells between the native and the panel take the
native's own background at that edge when it paints one (OpenCode paints its
whole area): the native's area then reaches the panel's frame and the panel
stands with the same space on both sides (inside, one cell between the frame
and the text on every row, in every harness); a native on the terminal's own
background keeps them plain. The panel's own background does not change.
The route box's count is the producer's whole current-route count (`4 ROUTE`,
under the native area `route 4`; routes alone, never the requests, 11-17; the producer's own label alone, with Fleet's
running, waiting and stopped counts after it, `4 ROUTE ⠏2 ●1 ✕1`, over a `Checking`
row while its rows are not read yet; a count the producer sent no rows for stands
in the box's lower line). Each current route (the ones the statusline counts) and
the recent results the producer keeps after them carry Fleet's route marker and
judgment (`⠏` while anything of it runs, its owner or a worker; `●` waiting, with
nothing running; `◑` waiting on a person's answer (11-27, the eight marks: the mark the session head, the folded strip and the
question box already wear; the `●1` of the waiting count above counts both and keeps its dot); `✕` stopped; `✓` done, a result
that did not pass `✕`; `◌` no response, nothing of it running). No press in the panel opens Fleet;
Fleet opens only from its own shortcut or the popups' `f`. These values come
from the answer-wait producer's existing pass: the shared line helper reads
Fleet's own route records from that pass and adds each row's marker and the
values of who does the work now (the working worker of the shown stage, else
the owner: harness, display model, effort, context, tool, active sub-agents;
with nothing of the route running, the owner attempt's harness, model and
effort as it recorded them, without context, tool or sub-agents)
plus an absolute start time, and counts running, waiting and stopped routes
into the statusline label (`route 3 ⠏2 ✕1`) by Fleet's own rule, over every
current route of that pass rather than the kept rows; a route
its supervisor closed is in neither count. Context is Fleet's own gauge
percent, else tokens over a known window, else the exact token count
(`250K`); a stopped job shows none. Before an attempt's own result the window
is its own evidence (usage above 200K is the 1M window), else the window its
launch requested (`CLAUDE_CODE_AUTO_COMPACT_WINDOW` in its launch env, 100K..1M)
when its settings env sets no other one and the model running is the one the
launch chose (this path is a dispatch worker's, the route rows'; a seat keeps the
native statusline's own value); `CLAUDE_CODE_DISABLE_1M_CONTEXT` holds 200K. That
variable is Claude's compaction threshold (the smaller of it and the model's own
window): a model the launch requested a window for is assumed to run with it. A start,
resume, `/clear` or switch keeps this seat's own values drawn (the folder, Git
and usage); session values clear until read again. A `/clear` (the native start
hook's own `source`) keeps the same process and model, so the model and effort
row also stays as last observed while its context starts empty; a start, a
resume or a switch reads the model anew (a configured value never stands in for
an observed selection). The judgment lives in one place
(`tools/fleet/session_line.py`) and uses Fleet's shared functions once they
exist. The display is as fresh as that cache; the routes popup reads Fleet's own
table and route page (owner, evidence summary, paths) for them.
The MESSAGES section shows the latest peer messages (`←` received
from the exact session's retained received inputs, `→` sent from this session's
own ledger shard and its 200-character summary), one row each beside the native area (11-26, panel B: the arrow, the number, the text's first
line and the time at the right end), two under it (the head and the text's first line, below; in the MESSAGES popup a message is one row and
reads whole opened, 12-22). The head is the
arrow in its direction's color, the other session's number, then dim harness,
`HH:MM` today or `MM-DD`, the record's kind and a sent one's delivery state:
`delivered`/`sent` dim, `not delivered` when delivery is unknown (no age) in the caution color,
`failed` red. An outgoing message still pending or held in the Codex queue reads `awaiting delivery` and why,
whole in the popup where the message is opened) and the text stands in the body color from its first
meaningful words (leading bracket frames and heading marks left out, nothing
else changed), the newest first. Five
show in the panel at most, however many rows are left (`MESSAGES +2` counts the rest); short of
rows they take the one-row form, then fewer show from the
oldest. Two limits differ: the source keeps a received input's first 384
characters and a sent message's 200-character summary, never the whole payload;
the popup never cuts that retained text further: a word wider than a row, such
as a long URL or unbroken Hangul, runs on to the next rows by character cells,
keeping wide characters and combining marks whole. Nothing new is stored.
A press on a route, request or message row opens its popup (above) and nothing
in place; while no popup stands focus, `empty` and the native input frontier stay
as they were.
The question popup, Fleet's unfolded question and matching private question title, and the panel's
one-line preview use the same question Markdown presentation. The first prose question ending in
`?` stands in bold with a blank row after it.
The renderer keeps authored line breaks and paragraph gaps and draws headings, quotes, rules,
numbered and nested lists with hanging indents, bold, italics, strike, inline and block code, links,
and paths. Unmatched markers and literal code stay readable. Links show their destination as text.
The shell uses native terminal strike. Fleet's curses painter uses a combining stroke on one-cell
glyphs and dims wider glyphs with their original text and other emphasis intact.
Tables use box rules, highlighted headers, right-aligned numbers with their units, and cells that
wrap at spaces or terminal-cell boundaries. When the minimum column widths exceed the available
space, the trailing columns continue below each row in order with that row's identifier and the
column header. Fleet's private question title and the panel preview take the first rendered line.
The full question appears in Fleet's unfolded row and the shell popup.
Choice labels use the same inline styles, and recommendations and descriptions stay dim beneath
the choice styling. The question text, choice values and order, and answer record keep their originals.
Question prose wraps as the MESSAGES popup's does: at spaces first, keeping leading indent and inner
spaces where it does not fold, and breaking a word wider than a row at terminal-cell boundaries.
Put each answer choice on
its own line, wrapping within that choice; every choice row leads with a
two-cell column for the mark. 11-17 (the person: "질문이랑 선지가 잘 구분되게" and "구분선 위에 여백도 하나 두고"): a question with choices ends its words, then one empty row, then a thin line in the popup frame's own color (dim where the frame is bright), then its choices, each number bold in the question's rose (the `◑` mark's color) with two cells before the words; a question answered in words has neither the line nor the empty row. A question with choices always shows its choice rows, focused or not (11-22, the person: "선지가 선택이 안되고 그냥 글에 있는 경우도 있다는거야. 그게 거슬린다"): only the question's words page (`+N · more …`, PgUp/PgDn, the wheel read them), and the answer row stands beside the choices. Short of rows the popup gives up, in this order, the key hints, the empty row, the thin line, the words down to one row and the `more` line (never to none: PgUp/PgDn read them to the last row, and a screen that shows words always pages them), and last the choices, which slide beside those words to keep the highlighted one in sight with `+N · more choices · ↑↓`. Tighter still the words keep one row with the head's `+N` saying they page, and with one row left (a limit of 3 with an answer row, or of 2 without one) the choices stand alone and the head promises no words. A question with choices shows a choice row at every limit but 2 (the head and one row: with an answer row the answer row is that row, and without one the highlighted choice is). Fleet's unfolded question does the same for an item with one question (its words end in `… +N more lines` before a choice or the answer row is cut); an item with several questions keeps every question's choices, answer row and the submit line first, and the words of all its questions give way (each later question's words keep their first row and the `more` line). A session that registers a question lists what is to be chosen with `--choice`, never as words in the question's text. 11-27 (the person: "답변 선지가 클로드 네이티브 질문창이 좀 더 상세하네?", design 가): what a choice means stands on the rows under its name, from its name's first cell, dim (the popup's floor gray, on the chosen ground too), wrapping there and keeping the lines its asker wrote (an empty line between them is left out): a native option's `description` (each question of a native question call is its own question; one with several picks or a preview stays a written listing), a frame option's `means` (a non-empty description first, once), or `questions ask --choice-description N=WORDS`. A choice and its words are one: ↑↓ and the number move by choice, and a press on its words picks it. The words take only rows the question would leave empty without them (review 2 of #1908): the popup and Fleet lay it out as the same question without words, row for row (names, `+N`, the answer, keys, notices, later questions, `submit`, the place it slides to), and the rows the popup could still grow by, or the page leaves empty, take the words: the highlighted choice's first, then the others from the top, a cut one ending in `…`. An older record, or words written into the text by hand, draws as before; the panel shows no choices (11-28: its row of the question is its first line alone). Fleet's unfolded question has the same empty row, line and numbers. In the question popup ↑↓ move the chosen
choice: its first row carries `▶` (11-27, the eight marks: the one mark of the place, as Fleet's open row and the settings'
current line; `▸` is a closed group) in this session's harness color, bold, and
every row of it (each row of a wrapped one) has its words bold in the bright
body color, while every
other choice keeps the mark's column blank and reads dim grey (without color
the mark and the weight alone tell them apart). Enter
sends it. A question opens with nothing chosen: its recommended choice only says so
beside its words (12-31, the person: "난 답변 한적이 없는데?": an Enter meant for another
popup sent the recommended choice). An Enter given before the person chooses or writes
anything on a question since the popup opened never sends. The first one only stands on
what the next would send (what was picked or written before, else the recommended choice,
else the first) under the words `Enter once more: send`, and the next one sends it; an
Enter held down counts once. A number, an arrow, a click or a character is the person's
own, and Enter then sends at once. The arrows start from the recommended choice. A choice
only Enter picked is let go by whatever the person does next (what they write goes alone;
its own number makes it theirs), by Backspace, and by leaving the question (Tab, closing
the popup, another question in its place). Where several may be chosen, one left off never
goes with what was written. The answer's record (`completion.via`) keeps the window, how the popup
came up, whether the person picked the answer and how long it stood open, never a key.
A question a session registers with `questions ask` takes words beside its choices (11-22: its answer row stands, and what is sent is `[choice value, text]` or the text alone, the forms that already existed; a native form keeps its own `is_other`, an approval and `--choice N` are unchanged). A free-text question's always-visible `› ` row takes
printable input immediately, including `r/w/f/p/t`; numbers select until writing
starts. Entering the answer row (the first accepted character, a click on the row,
or down past the last choice) clears a mark only Enter made, and down past the last choice
also clears a mark the arrows carried there: arrows passing through the choices to
the row pick none of them (12-02, the person: "그 질문 창에서 답변을 쓸떄 마지막
선지를 고른것 같은 오해가 있는듯 한데.."). So while writing no choice the person
did not pick is marked or sent. A choice picked by its number or a click, or one an
arrow stood on when writing began, stays while writing. Repeating its number before
writing clears that choice. While writing with choices, ↑ returns to them without
discarding text or picking one (a choice still marked stays marked), and ↓ scrolls
the body. With no choice marked there (back from the row, or a number repeated), ↓
goes back to writing and ↑ comes onto the last choice; a decision's first arrow is
unchanged. With no choices, ↑↓ scroll the body. The answer's
summary row (`▶ 3 · v3, text`, shown while the send waits for its receipt) reads the
values Enter sends, typed text included. Enter sends exactly the marked
original choice value and the separate typed text, `[original choice value, typed
text]`, omitting whichever is absent; with neither, `empty answer` keeps it open.
Input beyond 4,096 UTF-8 bytes shows a one-line notice until the next key.
The typed text has a place inside it (11-22, the person: "질문에 다른 사항을 입력할때
텍스트 수정이 중간으로 가서 하는게 안되네? 화살표로"), the same in the shell's question
input (the panel's QUESTIONS box once focused, and the popup) and in Fleet's question board.
`←` `→` move it one character at a time, where a character is what the person sees as one
(a Hangul syllable, a wide character, or a base with its combining marks, the unit
Backspace removes); `Home` `End` (also `Ctrl+A` `Ctrl+E`, and the `ESC [ H/F`,
`ESC [ 1~/4~` and SS3 forms) go to the text's start and end; typed characters and a
paste go in at the place; Backspace removes the character before it and `Delete`
(`ESC [ 3~`) the one at it. The 4,096-byte limit refuses an insert in the middle as it
refuses one at the end; a secret answer is still `•` and the place moves over those.
Wrapped, the place is drawn on its row at its cell (the terminal cursor in the shell; at
the end of a row `→` goes to the first cell of the next), and a short budget that cuts rows
keeps the row holding the place, as it kept the last. The place is a screen value only:
the sent answer (`[value, text]`), the saved draft and the questions API are as before, and
returning to a question starts it at the text's end. No selection, no undo. In the shell's question input `←` `→` move only the
place in the text and do nothing with no text (11-22, the person: "구획을 안옮겨도 되는데.
굳이"): they no longer change sections there, and its keys row no longer says `←→ section`;
the other popups (STATUS, BACKLOG, ROUTE, MESSAGES, MEM, NOW) keep `←→` for the sections.
`↑` `↓` Tab, numbers, Enter and Esc are as they were. In Fleet `←` `→` (otherwise the view switch, with Tab and
Shift+Tab) move the place only while an answer is being typed (`editing`) and has text;
`Home` `End` likewise, otherwise they scroll the pane; its key legend then names them.
Tab and closing/reopening retain each question's mark, its default/explicit
provenance, and its draft. Enter's existing next-field behavior stays.
Its one localized guidance row reads
`↑↓ choose · type to write · Enter send · Tab next · Esc/Ctrl+] back` before writing,
and `Enter send · \⏎ newline · ↑ choices · Tab next · Esc/Ctrl+] back` while writing
(without `↑ choices` when no choices exist). The existing key packing shortens narrow
rows, leaving out `Tab next` first, then `↑ choices`: in a popup narrower than 64 cells the
closing key reads `Esc/Ctrl+] 뒤로` in Korean, so a 50-cell popup (46 inside) keeps
`Enter 보내기 · \⏎ 줄바꿈 · Esc/Ctrl+] 뒤로` on its one row while writing (11-26: Enter, which
sends, stays named). Here `\⏎` means type a backslash, then press Enter. In a secret
answer the editor names Enter to send and ↑ to return to any choices. Narrower than 50 cells it reads `Esc back` (`Esc 뒤로`), so 46-48-cell
popups keep the line-break key too.
A written answer takes lines (11-26, the person: "질문 답변에서 줄바꿈이 안되네.. 내가 자유도
높이라고 했지 않나?"), alike in the shell's question popup and Fleet's question board. Enter
alone still sends the whole answer. A line break goes in at the place with the keys the
native input below takes for one: `Ctrl+J` (LF; the raw terminal sends Enter as CR, and
Fleet turns curses' newline mode off so Enter arrives as CR there too), `Alt/Option+Enter`
(`ESC CR` or `ESC LF`, also what a terminal set up for Shift+Enter often sends), `\` then
Enter (the `\` before the place becomes the break), and a modified Enter
the terminal reports (kitty `CSI 13;<mods>u`, xterm modifyOtherKeys `CSI 27;<mods>;13~`,
kitty's `Ctrl+J` `CSI 106;5u`). On a question answered only by a choice `Ctrl+J` is Enter
as before and the others do nothing. In a secret every one of these keys is Enter, as
`Ctrl+J` was before (11-26: a line break in a password is a slip; `\` then Enter sends the
`\`), and a pasted secret keeps its inner line breaks; of those it ends with, one stays when
it was pasted in several lines (a private key needs its last one) and none for a one-line
secret (a token, a password). A paste goes in whole: its line breaks (CR, LF or
CR LF) are line breaks, never Enter, a tab stays, and any other control character (and an
escape sequence, `ESC [` through its final byte, left out whole) is left out, since the
delivery to a Claude shell refuses them; the two screens read the same pasted bytes to the
same text (an Esc that starts no such sequence is left out alone). The shell
keeps the outer terminal's bracketed paste on while the question popup has the keys, and
Fleet asks for bracketed paste itself and gives it back (with its mouse reporting) when it
ends, by `q` or by SIGTERM or SIGHUP. In both a paste whose bytes stop for a second (its end
mark not come) has stalled, not ended (review 1861: one paste can come in reads seconds apart
over a slow link): what came stays in (Fleet puts it in then), and what comes after is still
its text, a line break, a tab or an Esc of it no key. The popup's key row then reads
`paste stalled · Enter send · Esc/Ctrl+] back` (its closing key as narrowed above); while the
paste still comes in it reads `pasting · Enter sends once it stops` (its Enter and Esc are its
bytes until then, so an Enter read a frame before the row changes does what it says; PR 1871).
While a
paste is open one rule tells the person's key from its bytes: a read holding one key (one byte,
one character, or one whole escape sequence such as an arrow or a mouse or focus report), with
nothing after it for 0.15 s (Fleet: nothing more to read within them). Such an Enter or Esc
once the paste stalled, or such a `Ctrl+]` at any time in a paste, ends the paste and is that
key: Enter sends what came, Esc closes the popup (in Fleet pauses the writing), `Ctrl+]` closes
it; what is not whole of the paste then (an escape sequence not ended, a character's first
bytes) is left out. A byte within the 0.15 s makes it the paste's own (a CR its line break, an
Esc an escape sequence's start). After such a key only the paste's bulk is dropped (a read of
more than one key, up to and with its end mark), never typed and never the native's; a read
holding one key and a new paste go on their way (to the popup, the native, the panel's mouse).
The dropping ends at the paste's end mark, at a new paste, or a second after the last read it
dropped (only those count the second again). A read of the person's that holds several keys
(an input method's word, keys a slow link brings together, two wheel reports) is the bulk too:
it is dropped and counts the second again. A paste that never ends holds nothing. Three gaps
remain: a paste that stalls and brings its next CR alone with more than 0.15 s before the rest
sends what came (the rest is then dropped); a rest that comes one key per read goes on as
keys (its CR an Enter there: the native's, or a second sending of an answer not confirmed); and
a terminal's report (focus, mouse) within 0.15 s of an Enter pressed in a stalled paste makes
that Enter its line break and the paste go on, every Enter within the next second a line break
too, the row reading `pasting · Enter sends once it stops` until a quiet second stalls it (PR 1871: the
same CR byte comes from a paste and from Enter, so no wait tells them apart). One
past the limit goes in as far as it fits, with the limit's notice.
The answer grows a row per line (and per wrap) within the popup or the page while the
question's first words (and their `more` line), its choices and the key line keep their
rows; taller than that, the rows shown are one unbroken stretch following the place (only
the answer's first row leads with `› `). `↑` `↓` go between its rows at the width it was
drawn, holding the cell column while they repeat; from its first row `↑` goes to the
choices (Fleet: leaves the typing) and from its last `↓` keeps its meaning, as before.
`Home` `End` (`Ctrl+A` `Ctrl+E`) go to the ends of the line holding the place,
`Ctrl+Home` `Ctrl+End` to the ends of the text; `Alt+←` `Alt+→` (`Ctrl+←→`, `Alt+B`
`Alt+F`) step over a run of letters and digits, `Ctrl+W` and `Alt+Backspace` delete the
word before the place, `Alt+D` and `Ctrl/Alt+Delete` the one after it, `Ctrl+U` the line
before it and `Ctrl+K` the line after it; Backspace and Delete join lines. Fleet decodes
`Delete` (`ESC [ 3~`) itself now (it was inert with keypad off), and while an answer is
written an Alt combination is the answer's (a word key, or dropped), not Esc and then a
key. The line breaks stay characters of the answer: the stored answer, the draft and the
questions API are unchanged; the one-line sent receipt joins the lines with spaces, and
the person's window shows the first line with `(+N lines)`.
Choice-only questions keep their selection behavior; their guidance omits the
retired `t text` / `t 답 입력`. Fleet's question board shows recommendations as
`(recommended)` and marks only choices picked by number or click. Repeating the
number clears the choice, but only in the question that number would pick for
(the first unanswered one, else the first); the same number on the next question
answers it. ↑↓ move among waits, with ↑ leaving the answer row first
when editing. Enter on an unfolded question submits only chosen values and typed
text, once all required fields are answered. Enter on a folded or untouched wait
keeps its usual open or read behavior. Direct typing belongs to the unfolded row.
A decision (approve/reject/defer) highlights nothing until ↑↓ or a number picks one, so
Enter alone still sends nothing. With the popup closed, arrows and Enter stay
the native's. Do not reserve a standalone
session/age row. Hide an empty result section. Use the
existing operator language setting and catalog. No last prompt is guessed
into a goal. Old peers and repo backlog stay in Fleet.
Route details reuse the common route-visibility projection for shape, basis,
tests, review, CI and completion evidence. Missing evidence is not a passing
check. Bounded detail pages remain readable at narrow widths; opening them
does not collect again or authorize an action.
The panel paints no thread ID: sessions are told apart by their number and
title. Inside the shell, Codex's footer field `thread-id` (the first
`[tui].status_line` item) belongs to the shell and is not shown: a footer row
holding only the ID (or the ID and a clip mark) is blanked, and otherwise only its leading ID cells are
(with a working spinner, and an untitled thread's title, which repeats the ID).
The value stays on the inner screen, where shell-wrapped identification and
peer delivery read it. The rest of that row may yield duplicate paint only to
the panel's visible model, compact status and session rows, all actually
painted. Exact native SID, the help row beneath (or, while a draft hides it,
the composer just above), an unchanged configuration
with `thread-id` first and matching native values are still required. Display
availability does not establish selection or input authority. A Codex window
started without the shell keeps the ID visible, since that footer row is then
the only place Hearting reads it.

The gear opens one centered popup over the whole terminal. Its size is capped by the available
window and the selected row scrolls into view. Panel placement does not select a different editor.
The first list groups panel layout and appearance, one model row per harness, and Fleet's
allocation and steward controls. Tab moves between groups, / finds nested fields, and Enter
opens a group or selects a model and then its effort. The picker uses Fleet's choices, including
OpenCode variants. A profile is one row (12-30, the person: "claude쪽은 프로필 수정이 안되네? 자동 갱신? 이런것도 없는것 같고?", then
「둘 다 이대로 바꾸기」): its model, and beside it what a newer version does to it (`새 판이 나오면`: `따라감`, `그대로`, `보류` or `되돌림`),
set with ←→; no separate list holds these. A name that stands for the newest model (`opus`) says `늘 최신` and has nothing to set.
Profiles that read one shared line show and change its one state. Where the state column does not fit beside every profile's whole name,
the selected row's state comes first in the description under the rows.
Context length and eligible follow cells use Fleet's same targets and setters.
The panel groups preview Hearting's existing session-shell policy:
side/bottom layout, panel position (right, the default, or left), side width,
narrow-window behavior, auxiliary detail, theme, shade, `route line`
(`time`, the default, or `model`), `worker box` (11-18: `closed`, the default, `open` or `none`: how the ROUTE box draws a
stage's workers, above; the person asked for it by name) and `rule motion` (`rule`, the default, `border`,
`scanners` or `off`, above; the `on` saved before 11-15 reads as `rule`, and the file is
not rewritten for it). One placement rule
serves every harness. Themes are `terminal` (the default: the shared palette),
`light` (a light terminal: the reviewed deep hues) and `mono` (no hue; weight,
glyphs and words remain). Shade is `none` (the default), `light` or `medium`:
a neutral grey panel background (dark face 234/235, light face 255/254), only
on a known face, in 256-color terminals and never under `NO_COLOR`. The face is
light for the `light` theme, else the terminal's background where it is
already known (`COLORFGBG`; nothing is asked); on an unknown background `terminal` and
`mono` keep the terminal's own and paint no shade. On a shade nothing is dimmed
on top: secondary text and messages take 248/241, body text 253/237, the panel
frame 244/243 while idle or unknown, messages rules 242/245; the question's border,
`◑` and the `▶` before the question the popup is on are 174/131 on every colored theme.
Neither recolors native space: the native area and Claude's status row keep
their colors (Claude's own statusline row, where the panel is not painted, takes the theme, not the shade). An unknown position, theme or shade falls back to its own
default without disabling the shell, and so does an unknown `route line`, `worker box` or
`rule motion`. On a shade a kind word's bracket keeps its field's hue and its weight step (11-18), and a zone rule's line its
zone's hue dimmed (11-27).
The same side width changes by dragging its boundary or by value controls.
On a list, s saves changes across groups. Merge only edited panel keys into the current file
and keep its backup. When a profile takes a direct model, write its automatic update preference
on the same line. Use the explicit choice when edited, otherwise carry the current tier's
effective setting. Other consumers keep the shared tier. A partial save identifies saved and
outstanding changes and retries only outstanding ones. Esc steps back, then
discards unsaved changes at the first list. There, d previews panel defaults and the opening Fleet
values, leaving model edits in place. The popup adds no storage or native permission settings.
During an admitted peer paste, keys for a visible shell editor remain with that
editor. Only native-directed human bytes join the retained delivery queue;
leaving shell focus preserves their order behind the paste's delayed Enter.
An accepted answer's read-only receipt view is not an editable draft. It may
remain focused while the existing guarded native transport delivers that answer;
pending API calls, editable questions, changed questions and unknown receipts
retain the normal input-occupied behavior. Native identity, idle/composer and
effect-time checks still apply without a manual Escape step to wake the CLI.
Respect a minimum native area; use configurable bounded bottom height at 80
columns and preserve the same child through resize. No new global hotkey.
OpenCode uses the same right (or chosen left) and bottom HEARTING panel as
Claude and Codex, with the same renderer, settings (layout, position, width,
theme, shade) and content order. The
shell window hides OpenCode's own sidebar through its official CLI-config
merge (`OPENCODE_CLI_CONFIG_CONTENT` with `session.sidebar: "hide"`, given only
to the started shell's native child), so two right rails never appear; an
explicit `session.sidebar` in that variable wins, and OpenCode's own toggle
still opens its sidebar on demand. Context stays in OpenCode's footer, and the
plugin reports the MCP server counts its sidebar listed as a display-only
observation, painted with the model and context group as `MCP
connected/total` (red while one has failed or needs authentication), at every
panel height. No Hearting section is
drawn inside OpenCode's sidebar. Panel placement never changes question authority.

Each waiting question's first line (one row each, three at most; 11-28) and
exact request state are readable in the panel before the
popup opens; the popup reads it whole (its body, a markdown table in it drawn as aligned
columns by Fleet's one table rule, every choice, a text or secret answer, `i/N` with Tab). An empty questions section reserves no space. Retain choices and drafts
by request ID, revision and question ID when moving with Tab or leaving focus.
Enter submits only explicit, complete answers. Keep a single active action.
A settled question (answered, expired, cancelled) stays to show its receipt
while the editor is focused; once focus returns to the native it is let go and
no longer asked for, and an answered registered question leaves the shared
answer-wait view the moment it completes, so the panel's count and question
follow the answer at once. Publishing re-reads each registered question's
source, and a source that is read decides: an open question stays, even one
answered before and registered again under the same id; one that is not open
(answered, expired, cancelled, removed, or replaced by its session's next
question) leaves. Only when a source cannot be read just then do the answers
already completed decide: a question that completion took out stays out, even
from a collection read before the answer, until its source is read; any other
stays as the collection read it, with the publication marked incomplete, until
the next collection.
Collect every current form draft at that one submit; moving with Tab does not
require Enter in each field and an edited draft supersedes its earlier value.
Secret answers remain masked while selected, submitted, unfocused or consumed;
only the unchanged canonical response carries their actual value.
Pending transport and proved consumption are distinct, and questions not
answerable here, expired or cancelled offer no active choices. A wait not
answerable here never reads "answer unavailable" or its machine reason: its
reason picks what to do, `answer below` (`아래 입력창에 답`) in this session's own
panel or `answer in its window` (`그 창에서 답`) from Fleet or another session for
a marker question with no bound reply surface, a missing exact session binding,
an unsupported native request and any reason not named here; `answer in the
parent` (`부모 창에서 답`) for a blocked worker's answer whose parent could not be
confirmed; `sending` (`보내는 중`) while another answer is on its way; `closed`
(`닫힘`) for a request already gone (an existing state word such as expired
stays). A registered question (`questions ask`) the panel already shows has gone
from this session's waits only when a complete observation of the waits leaves it
out (11-22): while that observation is missing, past its display time or incomplete
(the producer's failure record included) and does not list it at all, the question
stands as its own request says, an open one with its choices and its answer row.
A registered question's answer does not wait for a late producer (12-16): while a
producer still holds its lock, its last publication up to 600 seconds old finds the
question, whose own file then says whether it can still be answered, so one Enter
sends it and a closed or answered one is refused. Otherwise an answer sent before
the next observation is refused with one line saying why and
what is left (`not sent · reading the waits · Enter again or answer below`,
`아직 안 보냄 · 대기 목록 읽는 중 · 다시 Enter 또는 아래 입력창에 답`), the typed
answer kept. The line under the choices that says why nothing was sent is in the
warning color, not dim, and reads as words (a waiting action or a changed question
too, never a reason code). Another kind of wait (a native form, a human gate) leaves the panel
until the next observation. The head carries the short form under 64 columns and the body row the
whole words. Every count of answer waits (Fleet's head and session rows, the
`questions list` head, the status line, the panel's `◑ N` and the folded strip) counts every wait a person must answer, wherever
it is answered: a question the panel answers, a Claude native request, a marker
question and a human gate. Only a blocked worker's wait (its parent agent's) and
a finished one (closed, replaced, expired, an answer on its way) are not counted.
While an incomplete observation lists none of a session's waits, that session's own
question still open in its source (a registered or a marker question) counts as one wait
of an unknown total (`◑답 대기 ?` on the status line, the OpenCode footer and the panel),
unless it is older than 72 hours, which a complete observation would not count either; a
session with none shows no count (11-26).
The questions section holds what the person can answer here now (answerable
ones first; `Ctrl+]` opens the popup on the first of them); a counted wait answered in another
place is one dim guidance line beside the count saying where
(`1 QUESTIONS · answer below`), and the question box names `Ctrl+]` only when the
panel answers one. A blocked worker's wait is in no count or question block (the
route row shows the route blocked), and it closes once the route closes or its
parent holds the worker's exact acknowledged completion receipt. Once the person
sends an answer it has left their hands. The popup closes and the question is one line
(`✓ answer sent · <what was sent>`, which stands for rule 53's chosen choice;
`✓ answer sent` in the passing green of a route's `✓`, the `·` dim, what was sent
in plain text, a secret `•••`; 11-28: a press on it opens that question to read, its words and this line),
`Ctrl+]` no longer stands on it, and every count above leaves it out (Fleet lists
it as sent). The line stays while delivery is pending (`submitted`). Once received or applied it
stays only until ten minutes after sending (`SENT_KEEP_MS` in `block-input.cjs`) and leaves on the
next update or paint. A failed delivery brings the question back with its existing word. An answer its session
proves never to have received (`core/OPERATIONS.md` S5) brings it back too, with one line over its words saying so
(`The answer you chose did not reach that session. Please choose again.`,
`고르신 답이 그 창에 닿지 않았습니다. 다시 골라 주세요.`), here, in Fleet and in `questions list`. Until its session takes
it, the line says so: `✓ answer sent · <what was sent> · awaiting delivery`, and,
when its session rests (Fleet's idle, unused or stale) and only the person can let it in,
why: a window whose shell runs an older release than its launch path names
(`New release waiting`, the window's own line) or a Claude window outside the shell
takes it when that window is reopened or typed in once. A session still working takes it
when its turn ends, and one whose state is not known gives no reason either.
A message or request still on its way has the same kind of reason on the sender's side: each
courier pass keeps on its pending row (`held`) the word the receiving host gave for keeping it
(`busy`, `form`, `draft`, `paste`, `unsettled`, `unobserved`) or that the window is outside the
shell or on an older release. A Codex receipt that says its message is held in the queue after an interrupted
turn also means `awaiting delivery`. `peer-steward show <request>`, the panel's request and MESSAGES rows,
Fleet's session page and the NOW message rows show the reason when known. The panel reads and watches the
pending row of each visible outgoing message marked `sent` or `unknown`, up to eight. The existing sender
notice is due five minutes after sending if the message is still held in that Codex queue, or after one
hour for other unresolved messages. It includes the known reason. An exact receipt before the notice
is created skips it, and the courier and the sender's hook share one notice per message.
Fleet's QUESTIONS row and the panel's line draw the same parts from the same function
(`session_block.sent_answer_line`): a secret answer `•••`, no control or direction
characters; nothing offers to send it again. Answering returns
focus to the native input, and one lone Esc or Enter within ten seconds of the
answer is taken by the shell (never the native's interrupt of a running turn,
never a submit of what stands in the native input).
A registered question belongs to its session id: the same session in a new
process (a native resume, a restart, a compaction) still answers it, and only
another session that took the seat ends it. Long questions remain readable
in the popup (PgUp/PgDn while choosing, the wheel over it) with an explicit
overflow count. Use the bounded configured row budget,
preserve at least six native rows where possible, and retain the shared status
fields. The former rows/3 estimate does
not hide a question or require another user decision at 80 columns.
It shows the same session's routes, questions, received peers, repo work and
last real human input. Only session-owned GPU work warrants a resource row.
`Ctrl+]` always opens a popup in the middle of the window (the native area and
the panel together; above the folded strip, never over it): the question popup
while a question waits to be answered here, else the first section with
something in it. A press on a panel section (its head or a row) or on a group of
the folded strip opens that section's popup, and a new question or a failed
route never opens one. The popups are seven
kinds over one frame and one set of keys: STATUS (11-15, design 2, 11-21: the STATUS head under the REPO group; the table
popup's frame, width and keys; its title `STATUS <campaign> · <age>`, `STATUS` alone without a document.
11-21 (the person chose design C, "정할 것 먼저"; 11-22 the person: a question stands on the question screens only, so the list has no `기다리는 것` group and no `!` line): for the campaign document Hearting generates (its first line is the marker
`<!-- hearting:campaign-document v1 -->`, read whole) the popup opens on a **list screen**, of the document's own words and nothing
else (`session_status.popup_doc`; the host lays it out, `status-list.cjs`): the head (title, `updated MM-DD HH:MM` — how long ago is the
title band's, said once — and the one line folded to two rows; a document older than Fleet's own limit of three days adds `! … old document`
to that line, a time that cannot be read says so), then `하는 중` (the first three, then `all N ▸` for the rest; `all N` opens every one), named by its own words (`session_status._group_kind`), then
every other heading as one folded line `▸ <heading> <count>` in the document's order (a heading the screen does not know is one of them; 11-27, the eight
marks: a closed group is `▸`, an open one `▾`, and `›` is kept for a press that opens another place), and
`full document ›`. Only the first `하는 중` heading comes first; a second is one of the folded
groups. **A heading that waits for the person (`기다리는 것` and its near spellings, which an older generated document may still carry) is not drawn and not counted here: what waits for an answer is a registered question, and it stands on the question screens only (the panel's QUESTIONS, Fleet's question board); `full document ›` shows that older page as written.** A group the document has not is not drawn. Nothing is counted
off: every bullet of a group is on the screen. A list that alone is more than an answer may weigh (`POPUP_ANSWER_BYTES`) is left out, and the popup
then draws the page as it did before this. The keys that choose a line are short ids (a digest of the heading, of the words, an order number for
the same words twice), never the words, so a heading of any length, or the same heading twice, is chosen and opened as the one it is.
↑↓ and Tab (Shift+Tab back) choose a line (`▶ ` and the chosen ground tell it; 11-27, `> ` before), Enter or a press opens it: a folded heading opens in place
(`▾`; again folds it), `all N ▸` opens the whole running list, an item whose row was cut with `…` opens in that row's place as its whole words
folded to the width (`▶ ` on the first row, the following rows in the words' own column; again makes it one row), an item that fits its row has
nothing to open and Enter changes nothing, and `full document ›` is the screen the popup had before this (Fleet's status lines, then the whole
document: tables, fences and the lines outside any list are read there), Esc or Enter going back to the list on the line it left and a second Esc
closing; its one row of keys is the popups' own, which say Esc once. ←→ are still the sections and `p` `f` `r` `w`,
Esc, Ctrl+], `✕` and a press outside are unchanged; PgUp/PgDn and the wheel read a longer list on. A document read again while the popup
stands keeps the chosen line on the same words (else the top) and opens the same groups by their heading (headings of the same name are joined in order: the Nth of them is the one the chosen line and the open state follow). The first screen is the list alone
(`part: list`) and asks nothing of the document's rows or of Fleet: the document read whole is its own answer (`part: doc`, the rows and budget
it always had, whatever the list weighs), asked for when `full document ›` is opened and kept for the next entry, with Fleet's lines after it; a
page read again while that screen stands asks for both again, as the popup always did. Every other document (a hand-written
page, none, one that cannot be read, one cut at 64 KiB) draws the rows it always drew, in the one answer: Fleet's status lines for the project as
its project page draws them, an empty row, then the whole document's first 64 KiB as Fleet's cards, fences as written and markdown tables
aligned, `session_status.popup_head_rows` and `popup_doc`; without a document Fleet's `fleet.repo.no_status` and where it would
stand. The words the screen puts in (`updated`, `all N`, `full document`, the keys) are English and come the way the panel's do
(`ui_text`, the panel labels); the document's own are not changed. `utilities/status_popup_picture.py` draws these screens as text from one
document in an isolated environment (its widths are a plain rule, not the terminal's tables). The value, `session_status.read`, is read in its own worker at the first projection, when this
session's route list changes and at an event of the existing file watch on the paths it names, never
per paint, and the rows it read stand until such an event or another width; a read that failed or ran out its time is asked
again at the next projection event, one worker at a time. The popup reads in two parts: the document at once, from the value the button
already read (`session_status.held`, a path only inside the folder's own artifact root; for the generated page the first answer is its list screen
alone and the document's rows are asked for apart, when `full document ›` is opened), then Fleet's lines, which stand above it when
they arrive (for a page with a list screen, after the document read whole is asked for); a popup read that failed shows Fleet's `fleet.output.unreadable`, dim, and is read again at the next opening (a document it
cannot read is that same failure, not a `?`), and the Fleet part holds no place of the document's: a popup opened again while it is out
stands at once, and its lines are kept only for the width and value they were asked at), BACKLOG (11-21: the status popup's list screen over
`<artifact root>/backlog.md`, drawn by the same `status-list.cjs` with the same frame; 11-26, scheme A: the **board**, `session_status.backlog_board` laid out by `backlog-board.cjs`; its answer is the status popup's own (`part: list` / `doc` / `detail`, no Fleet part;
`session_status.backlog_view`, `session_shell._status_popup(kind="backlog")`). The document's form (written by another task, only read here): a title, `갱신 YYYY-MM-DD HH:MM`, then `##` headings, each a campaign folder name or `Unassigned`, under each one or more `###` topic headings (11-29: the result the person wants, e.g. `### 질문에 한 번 답하면 어디에 전달됐는지 안다`) and under a topic the top-level `- ` bullets, one item each (a bullet directly under the campaign, or under one with no `###`, is `No topic`), read by the one rule the entrance reads them by (core/ARTIFACT_META.md `backlog.md`, `utilities/backlog_items.py`; `parse_backlog` and `artifact_entrance._backlog` both call it, and are checked against each other on the same random documents: a heading is `##`, after at most three spaces,
followed by a blank or the end of the line; a topic line is `###` the same way (`####` is none, one before the first `##` is none, an empty one names no topic group); a `- ` before the first `##` is none; `*`, `+`, `-<tab>` and numbered lists are none; an indented line and a sub-bullet are none;
`- - -` and a `- ` inside an HTML comment are counted; a code fence (up to three spaces in, whatever follows) is not read, closes on the same character and the same or a longer length only, and one never closed runs to
the end; `갱신 YYYY-MM-DD HH:MM` (ASCII digits, one blank, the line's own surrounding blanks cut) is read before the first `##` only, and only where the date and the time are real, shown as `updated MM-DD HH:MM`, with `! … old document` after three days). An item's optional indented lines are its kind
(`kind:` `fix`, `task`, `note`, the earlier `improve` read as `task`; none, another value or two different values is `TBD`), its state (`state:` `discuss`, `ready`, `waiting`; else none), its one area (`area:`, case and runs of blanks folded, the first spelling the group's name; none or two
different is `No area`) and its date (`date:` `YYYY-MM-DD`, a real one; else none); a wrong value leaves only that cell undecided and the board still opens. **The board's answer carries one short row per item** (`[key, kind, date, area, state, title, campaign]`, newest first: the latest date first,
the same date in the document's order, no date last), the counts and the head, never the lines under an item, so a backlog of 1,000 items stands as one answer. A document with a topic (11-29) adds an eighth cell to each row, the index of its topic in the answer's `topics = [[name, campaign index], …]` (document order, `-1` for `No topic`), and `counts.topics`; a document with none answers exactly as before (seven cells, no `topics`), so an older popup and the panel's own lists read it as they did. **The board, top to bottom**: the title, `updated …`, the counts (`0 topics · 146 items · FIX 65 · TASK 43 · TBD 0 · NOTE 38`; with a topic `39 topics · 99 items · FIX 65 · …`, the same items the old total counted; 12-23: ` · 7 installed` after them where there are jobs installed and not seen working yet, which no other number holds), what it shows
(`group [Kind] Area Date Topic · showing 146 · Discuss 18`; filtered, `showing 18 of 146 · … · state Discuss` and `find Title "…"`, `find Area "…"` or `find Topic "…"`), then the groups: by kind (`FIX`, `TASK`, `TBD`, `NOTE`), by area (by name, `No area` last) or by date (the newest first, `No date` last) or by topic (11-29, in the document's order, `No topic` last; a topic whose name stands under two campaigns reads `<name> · <campaign>`), and after them all, by any grouping, `Installed · not seen working yet`; each a head with its count (`▾ FIX 65`,
the first open, the others folded `▸ TASK 43`), and under it its items, the newest first, each a row of fixed cells: the kind's word (colored as on the panel), the date `YYYY-MM-DD` (`—` none), the area (`No area`), `Discuss` or `Waiting` before the title (Ready and no state leave the cell blank), the title (cut with `…`;
opened, it stands whole). Short of cells the area cell goes first, then the date. Then `full document ›` (the document read whole, its first 64 KiB, `… 64 KiB` after a longer one). **Its keys** (on top of the list screen's ↑↓, PgUp/PgDn, Enter, ←→): `k`, `a`, `d`, `o` group by kind, area, date or topic (a new
grouping opens its first group and stands on its first item); `t` shows All, Discuss, Ready, Waiting, No state in turn; `/` finds a title (Tab first: an area's name, Tab again: a topic's; case and blanks folded; the words typed stand in one row above the keys, `/ Title: …▏`, and every key typed is the finder's until Enter or Esc);
a filtered or found view stands with every group open; `Home`/`End` stand on the first or the last item, opening its group; Enter on an item opens its lines (`part: detail`, `open` the item's key, `indent` the cells under the date: one item read; one `⠏` stands under it until they come): `2026-11-16 · FIX · Panel · Waiting`,
`campaign <heading>`, `topic <name>` (11-29, where it has one), then its own lines as written (`source …`, `note …`, the note wrapping to eight rows); Enter again closes it. Esc undoes the board's own state one step at a time (what is being typed, the opened items, what was found, the state shown), then closes the popup. The grouping,
the filter and what was found belong to the open board alone: the popup opened again starts grouped by topic where the document has one (else by kind), everything shown; a board opened on topic whose new answer has no topic goes back to kind. Pressing a topic name in the panel opens its group on the board. Item keys (`i:<digest of its campaign heading and title>`, with `:N` for duplicates) stay the same across board groupings. **The read limits** stand on the board: a file longer than the 1 MiB read limit counts what was read (`0+ topics · 146+ items`) and says `read 146 · more in backlog.md (the file is longer than is read)`; an answer whose rows pass 200 KiB (`BACKLOG_ANSWER_BYTES`; the host reads 256 KiB
of an answer) holds the newest that fit and says `showing the newest 600 of 1,000 · 400 more in backlog.md`. The campaign headings are the document's words as written, never invented. The words Hearting puts there (`BACKLOG`, `FIX`, `TASK`, `NOTE`, `TBD`, `Discuss`, `Ready`, `Waiting`, `No area`, `No date`, `Topic`, `No topic`,
`total`, `topics`, `items`, `updated`, `old document`, `full document`, `No backlog document yet.`) are English whatever the language. No document, a folder or link of that name, one that cannot be read: the popup's one dim line, no board.
A document of another form (no headings, no `- ` bullets) shows as much as is read and no item is none. The title is `BACKLOG · <age>`.),
QUESTIONS (the question editor),
ROUTE (Fleet's own table: the backend's `popup` reading draws
Fleet's `draw_routes` with one route unfolded and Fleet's route page into a grid of
the popup's width and sends the painted cells, Fleet's row tints left out; narrow,
Fleet's columns leave as Fleet leaves them), NOW (11-17, below), MESSAGES (12-22, the person: "하팅 패널을 열어서 요청 히스토리가 잘
구분이 안되네", then the picked sketch "목록으로": a list, the STATUS and BACKLOG list screen itself (`status-list.cjs`) over the values the panel
already holds (`messagesEntries`; only what is past is read for it, below). The discussions stand first, whole, as they were. Then the groups that have
something, each under its name and count: `To answer` (received, open or partly answered), `Waiting` (sent, not finished), `Done` (answered,
rejected, cancelled), `Messages` (newest first). A request is two rows: the way it went, the other session's number in its harness's color (a
repository other than this window's after it), the title in bold (`…` where it goes on), its state and its age at the right end; then its
latest answer (`My answer: …`, `Answer: …`), else the first point of its body, else its first line. The state is this session's side of it: `to
answer` and `partly answered` in the caution color, the only states so colored; `answered` (this session did) and `replied` (the other did)
behind a `✓`; a sent one still open keeps the backend's word (`sent`, `awaiting delivery`, `partial answer`), a rejected or cancelled one its
word in the failure color, its arrow after the `✕`. A message is one row: the arrow, the number, its first meaningful words, a sent one's
delivery state and the time. ↑↓ move, Enter or a press opens and closes one in place, several at once. Opened, behind a bar: the whole title
where the head row cut it; the parties, the number with `REV`, the delivery and its reason in one line (the harness's name too where no hue is
shown: mono, eight colors, `NO_COLOR`); `WORK` and `LAST` where they say more than the head row; every answer; the body whole, its tables
drawn, an empty row where it has one. Nothing the popup showed before is left out, and only what is open is laid out. It opens on the
first request, its group's name on the first row (with no request at the top); a request row pressed on the panel (`popup:MESSAGES:request:<id>`)
opens it on that request, chosen and open; a discussion's box on that discussion. Short of cells the repository goes, then the age (read
opened), then the title. Under the messages, folded, what closed in the last seven days and is not in the list above any more (12-22, the
person: "토론이 패널에서 닫혀있으면 내가 볼길이 없는데", then the picked sketch): `▸ Past 6 · last 7 days · discussions 2 ───`, no line where there
is none. Unfolded, one row each, newest first, sent and received alike: `⇄` a discussion, else the request's own mark; the number, the title,
how it ended (`concluded`, `replied`, `answered`, `rejected`, `cancelled`; a discussion that ended with no conclusion says so by its word,
`deadline`, `cancelled`, `done`) and when (the time today, else the day); a discussion's conclusion on a second row. Opened, each reads as it
did above, a discussion as a running one's box does; nothing is answered or changed there. The panel's own 15 minutes stay as they are; once
the requests tab has no other row that opens the popup, `MESSAGES` stands there alone with `Past` after it, and a press opens it. It is
the popup's one reading (`popup`, `kind: past`), made only as the person gets there: how many when the popup opens (again when the panel's
`requests_past` mark says that changed), the rows once unfolded, thirty at a time (`+N more ▸`), one's deliveries and body once it is opened;
`⠏` while it reads, `could not read` where that failed (the next press asks again). A drawing and a projection read none of it. `r` there reads the
deliveries' own records under the list (12-22: only then, as every message says its delivery in a word). On every list screen PgDn reads a chosen line longer than the
screen to its end before it goes on, and at either end of the list ↑↓ and PgUp/PgDn read on over the rows that cannot be chosen) and MEM (12-22: the same list over the saved records, MEM above). The bottom line lists the sections with
something in them in the panel's order, `STATUS · BOARD · BACKLOG · NOW · QUESTIONS · ROUTE · MESSAGES · MEM` (STATUS, BOARD and BACKLOG in English like the rest,
there while the parts stand; NOW while the panel holds a NOW; `Ctrl+]` still opens what it opened before, never NOW), the current one bright; in every popup but the question popup ←→ (or a press on a name) moves to
the next or previous one (QUESTIONS among them, when it is listed). In the question popup ←→ only move the place in the typed text: while a
question waits, `Ctrl+]` opens the question popup, and another popup is reached from it by a press on its name; the question popup, reached
from another one by →, is left by Esc or `Ctrl+]`, not by ←→. A popup row reaches the terminal with every control character (C0, DEL and
C1) as a space. In a table ↑↓, Tab and Shift+Tab unfold the next or
previous route (Fleet's `▶`) or read on a row; Enter opens the
unfolded route's page (Fleet's route page, `_route_page(whole=True)`: the stage frame first, then the route row,
then what is to do and the verification lines with the route's paths, so the frame stands on the rows its first
screen drew it on, where that first screen showed the frame and the whole page fits the answer's rows and bytes; else the
answer as before 11-27: the lines first, the frame under them (a long route's reading is as it was; its first screen still stands the frame,
which the reading replaces); Fleet's own screen keeps its order) and again goes back to the table. A route's page keeps its
top edge at the upper edge of the popup area while the reading comes in. The stage frame and the
popup grow down to fit their content. PgUp/PgDn and the wheel read a longer page or table on (its place,
`3/20`, leads the keys row; ↑↓ and Tab keep the unfolded row in view, and a table longer than the rows the popup carries, or than the answer the host reads, shows the rows that fit and ends with one dim line for the rest in the entrance's words, `외 N개`); `p` folds or opens the panel (the popup closes so
the panel is seen), `r` the messages, `w` the open work, `f` Fleet; the keys row
names them, broken between its pieces (` · `) where the popup is narrow, never inside a word
(the question popup's keys and the table and MESSAGES popups' keys are one rule, `keyRows`; the
closing key `Esc/Ctrl+]` stays to the last, and short of rows the pieces before it go first from
the end backward). A standing
table is read again at the events that change it, never on a timer: the routes
when this session's route rows change (the shared answer-wait cache's existing
watch); one reading at a time, in its own worker (a
person's read never takes the answer's action slot; a read past its 12 seconds ends then, an answer's does not).
Work basis (`fleet.work_basis`): press `e` on a route's page, or click the key hint. Press `e`, Enter or Esc
to return to the same position. The panel reads the evidence on demand and refreshes it when the routes change.
The evidence view reads the visible records’ history once per request. The age of the route list alone does
not trigger a second evidence read. For each attempt it compares saved input with the current record and shows earlier versions, sources
and the `mem show` command. Missing, unreadable, torn or ambiguous copies leave the delivery unknown.
A quoted heading in the work request cannot prove that the saved input reached the assignment.
A current preference block needs its own attempt's closing line.
The launcher records the saved input's digest on the attempt row (`input_sha256`). A copy that no longer
matches it, or is not valid UTF-8, leaves delivery unknown. Only a matching copy can show that a record was not
supplied when no block is closed for that attempt.
A copy from before the digest is read as an older delivery only in the section the launcher wrote: after the
work request the copy carries, whose end the route's own request text proves, and before the first assignment
heading. Otherwise it stays unknown.
`workflow-supervisor.py status --memory` and the resume assembly judge a kept input the same way
(`worker_bootstrap.kept_input_evidence`). A copy that judgement leaves unknown is unknown in all three, and it
never becomes the baseline of a correction notice. The panel alone also shows as unknown a copy without the
digest whose closed block holds no record the reader may see, so a hidden block looks like none; the status
and the resume assembly still read that block.
The evidence is read from one committed state of the store. When a checkpoint or WAL restart moves the files
during the read, it reads again. A store that never settles is reported as unreadable rather than as two states
mixed. The store is checked even when no record is named, so a hidden notice and an empty input look the same.
Earlier versions follow the store's write order (that write's replica counter), not a clock. Entries kept
before that order keep their file order, and a damaged history line costs only that line.
A resumed owner follows its actual retry before any older continuation link, just as the launcher does.
When only an earlier input mentions a record, the panel shows that earlier mention and leaves the current turn
unconfirmed. Only a visible correction notice proves a correction on resume.
The panel uses `mem.record_evidence` for the window's project and global records. It omits flagged records and
records outside that scope before ordering, grouping or counting them. A notice with a hidden endpoint leaves
the same display as no notice. Workers cannot open the evidence. The view writes nothing, not even a file
beside the memory store, and its rows fit the popup's inside on a narrow window. When space runs out,
it shows changed records first. The first record keeps its state, current text, history and `mem show` command.
The panel counts omitted records, older attempts and omitted groups of worker inputs. The remaining rows
keep their original attempt numbers.

NOW popup (11-17): this session's story, read in its own worker when the popup opens (never per paint, no
poller, no new file read by the projection): the backend's `popup` reading of kind `now` draws only what
`tools/fleet/explorer/timeline.py` gives (`rows`, `fold`, `passage`) in the
panel's own style keys and sends the painted cells with a note per row. It opens at once, with the NOW the panel
holds on its own row until the list arrives. The list is oldest first and opens on the current NOW, the bottom
row; a line is the time (5 cells), two cells, the mark and the text: a prompt `>` in its harness color (`hb_*`)
and bright text, `> 답 ·` for a prompt that answered a question; a NOW two cells further in, dim, the current one
bright with `지금` at the right; a route `⠏` start, `✓` or `✕` end with its time, a question `◑`, a message `←`
`→`, each in the mark and color the panel already uses; a date row `오늘 11-16 ───` and a dim mark for a clear,
compaction or handover (`●` `○` `◆`). A line's text is the layer's own masked, bounded one; a text too long for
the popup's inside is cut with `…` and the time, mark and `지금` stay. A list taller than the popup's rows is folded
by `timeline.fold` (each prompt its last NOW and `+N 접음`, the prompt stood on open, date and divider rows
never folded; the list is read again as the row stood on moves, by the one backend the popup holds while it
stands: it ends with the popup, another section or the window, and a read it cannot answer is made the one-shot way,
so a key starts no process; keys that come while a folded list is read again wait for it and step over it in order);
one that fits is whole; no record is one dim line. The event marks (`route`, the screen's word for a question,
a message's kind) are filled to the widest one so the text of every event row starts in one column. An answer
past the host's 60 KB leaves its oldest rows off at a group's start (a date, a divider or a prompt) and says so on
its first row (`… 이전 N줄`, dim). ↑↓ move the row stood on (the chosen tint, reversed where there is no hue), PgUp/PgDn a page of rows;
Enter on a prompt or NOW row reads that part of the conversation in the popup (`timeline.passage`, drawn as the
harness draws it; a part that cannot be read is one dim line in words from the layer's reason) and Enter again is
back on that row (keys `Enter 목록으로 돌아가기`); on a route row Enter opens that route's page (11-19), on a
question or message row that section's popup. No key or press goes to the native window and the window never
moves. Keys row: `↑↓ · Enter 그 대목 읽기 · ←→ 구획 · …`. The folded strip and a window too small for the panel's NOW row
reach it as every popup is reached: `Ctrl+]`, then ←→ (when no question waits; while one does, `Ctrl+]` opens the question popup and NOW is reached by a press on its name).
Free-text questions always show an answer row (`› `). Printable input starts writing;
before writing, digits select a choice. Down after the last choice or a press on the
answer row enters it; up returns to choices and retains the draft. Enter sends the
original selected value and the separate text together, or whichever is present;
an empty answer stays open. Choice-only questions and decisions keep their existing
controls. Long drafts wrap with two-cell continuation indentation, keeping their tail
and next input cell visible. The one localized key row describes choosing or writing.
Tab retains each question's choices and draft. Transport-specific single-value forms
must not offer mixed input that their recipient cannot retain.
For a `Question answer (request=…):` message, read a two-item JSON array as choice
and note, a one-item JSON array as one value, or the plain-text body as one value.
The sender wraps a single value when its text itself parses as a JSON array.

The question popup answers this session's own questions. Answer another session's wait in
its own window or in Fleet. In free-text questions, `f`, `r`, `p` and `w` enter text.
In the question popup `←→` move the place in the typed text and do nothing otherwise (see the question input rules above); the other popups' `←→` switch sections, and a section's name pressed on the bottom line opens it. While the popup
stands every key and press is its own (none reaches the native, a native that
reads the mouse included; whatever follows an Esc, in the same read or within its
25 ms, other than `[` or `O` (an arrow or function key) is the popup's, neither closing
it nor reaching the native: Alt/Option+Enter puts a line break in a written answer and
Alt+B/F/D/Backspace are its word keys (11-26); any other Alt+letter and Esc then a control
byte are dropped, and a second Esc closes it and is dropped (12-23: an Esc that begins a sequence of its own, a focus report or a paste's start, is no second Esc: the first one closes the popup and the sequence reaches the native whole); a paste enters a free-text answer row, its end mark `ESC[201~` read whole wherever it is split, and a paste that stalls (a second with no byte) goes on: its rest is its text, and a press then is no press (the panel's reader keeps reading the paste); only a key pressed then (a read holding one key, nothing after it for 0.15 s: Enter, Esc) ends it and is that key, and a `Ctrl+]` so pressed (one inside the pasted bytes is left out with them) closes the popup even mid paste; after such a key only the paste's bulk is dropped (up to its end mark, at a new paste, or a second after the last read dropped), never the native's, while a read holding one key (a press too) goes its way; the popup's input state, a paste under way, a key's front and the Esc waited on, ends with the popup, closed or opened again); a lone Escape,
`Ctrl+]`, its `✕` or a press outside it closes it
and returns to the native input and cursor (the drag and release that follow that
press are the popup's too; one lone Esc within a second of the Esc that closed it is
the shell's, never the native's; a key that starts with Esc, such as Alt+letter or
Shift+Enter, reaches the native whole), and a draft stays for the next opening. When the
question being read is replaced by another with nothing typed, `question changed`
shows once and stays up while Enter alone is pressed, however often and even
across an empty list in between; only engaging the new question (moving,
choosing, or text that lands) or reopening the popup releases it, and the
first Enter after that sends as before. Ordinary typing, including
digits, Enter, Tab and action letters, remains native while it is closed. The
popup is one layer over the host's own screen: the native's output under it
keeps arriving in the host's copy, every paint lays the popup again in the same
synchronized frame (a moving frame or spinner under it leaves it whole), closing
writes its rows again from that copy, and the PTY keeps its size. While a popup
stands (11-15, panel polish 3) everything outside it, the native area, the panel
and the strip, reads in one dark gray without any other color, weight or ground
(`FACES.*.veil`, 239 on a dark or unknown face, 250 on a light one): each row the
host writes anyway is written with that gray, so output under it keeps arriving
veiled at the frames it would have come at, and nothing in the panel turns (the
moving frame is a still gray line). Laying or lifting the veil writes every row
whole once; closing shows the screen as it is now in its own colors. The native
is never told (no size change, no focus report). Mono, eight colors and `NO_COLOR`
veil nothing; the popup's frame line is bright there instead. Where it veils, the
popup reads apart from what it covers (11-15, the person: "팝업이 여전히 구분이 잘
안되는데? 배경 컬러도 다르고 ... 폰트가 좀 더 밝아야"): every cell of its frame stands on
its own ground (`FACES.*.popup`, 236 on a dark or unknown face, 254 on a light one; a
part with a ground of its own keeps it), its line in `popupLine` (250 / 240), its title
and plain words in the brightest text color (`bright`, 255 / 232), and a word drawn dim
or gray (Fleet's dim table cells, the keys, the other sections' names) never fainter
than `popupFloor` (247 / 241); a hue (a state, a harness, the question's rose) keeps
its color at full strength. Inside a popup there are two grounds, the popup's and the chosen
choice's (11-15, the person: "질문 선지 선택 효과를 틴트로 해 명확하게"): in the question popup
every row of the chosen choice (each row of a wrapped one), and while this question is answered
here the answer being typed (`› …`) or picked (`▶ …`, 11-27), stands on `FACES.*.chosen` (24 on a dark or unknown
face, 153 on a light one) across its content's cells; `▶` and the bold words stay, no part keeps a
ground or a reversed cell of its own inside it, and the cell between it and each side line keeps the
popup's ground. A decision has none until ↑↓ or a number picks one; a question not answerable here
has none. Mono, eight colors and `NO_COLOR` reverse those same cells instead. The popup's ground
also runs one cell past each side line on the frame's rows (11-15, the person: "좌우가 더 좁거든?
스페이스바 한칸 정도 여백을 더"), where the window has that cell (under 28 columns the frame takes the
whole window and there is none); the empty rows above and below keep the terminal's own (the host
writes such a cell plain first, so a wide character it cuts in half leaves its other half in the
terminal's own look), and closing it leaves no ground behind. One frame
serves every popup: a thin rounded line one empty cell from what it covers,
the title and `✕` on its top line, the sections on its bottom line (the current
one bright) and the keys on the row above; the question popup the window less 4 (132 at most; 11-18, "가독성이 안좋다": it was 76),
a table the window
less 4 (116 at most; the routes popup 196 at most: 11-18, the read for it takes at most 200 columns), all the window less 4 under 80 columns and the whole
window under 28; its content's height, at most the rows above the strip less 2,
paging inside. A low window gives up the empty rows round the frame first (under
8 rows), then its bottom line (3 rows or fewer), so a 20×6 window still shows the
content. While an answer is being typed, its editor marks the answer's end explicitly,
including an empty draft; every paint leaves the terminal cursor at that cell.
Scrolling the question does not scroll the active answer out of view. Native
typing keeps unchanged terminal input modes: a redraw sends mode transitions
only when their requested values change, and keeps cursor movement inside the
synchronized paint. A whole-screen repaint (resize, Fleet, veil changes or host
resume, including SIGCONT) clears the remembered modes and cursor, and sends
all modes once; ordinary typing and periodic paints do not reassert them.
Normal exit also disables remembered application-cursor and x10 mouse modes. A popup that is not drawn (while the host is handed over) owns no keys. The focused question editor uses existing `questions list/answer`
choice, text and decision operations; original questions, exact binding, claims
and receipts remain with that common API. Marked Codex questions use the same
board, never a new question store. Runtime notices that carry these answers
select the same verified native attachment before consulting optional panes;
claims, producer bindings and exact-consumption receipts remain unchanged. Route, peer, repo and tidy actions use their
existing entry points. A changed selection cannot retarget an in-flight action.
Fleet's absence does not prevent an existing peer runner from
waking a shell. Shell display and input transport add no model instructions.


The common line (the collapsed panel row and Claude's statusline, inside and
outside the shell) reads `[e9] hearting (main 🚧 3) │ Fable 5.2 xhigh │ context
━━━━━━──── 58% │ ◑답 대기 1 │ route 3 ⠏2 ✕1 │ 5h 12%(↻ 2h) 7d 66%(↻ 5d)`;
outside the shell Claude's second (`>_ running:`) and third (tidy notice) rows are
unchanged; inside it Claude's statusline is that one line (below).
Narrow layouts shorten words before numeric values, routes and waits (the
answer wait shortens to `◑ N`); running jobs at the line's end go whole before
another group shortens. Where even the shortened line does not fit, it keeps what
the person must act on, the most urgent last to go: the answer wait, compaction
imminent, a context or usage reading at Fleet's red level, then the route count;
calm readings go, and the kept readings lose their reset time, then the context
gauge, before any of them goes. Its title and guidance use Fleet's
shared message catalog and language preference. Fleet owns the values, palette, glyph meanings, separators and
unknown-value rules. Native display callbacks and exact-session telemetry are
valid sources for these display values, including Claude's statusline JSON.
They never establish input readiness or add anything to the model's input.
An observed non-Git directory is `no-git`; unavailable Git evidence stays `?`.
While wrapped, the former Hearting Claude/OpenCode decorations yield to this
line. Unwrapped sessions keep their existing displays. Codex keeps native input,
execution and permission UI; verified common fields may replace duplicate paint.

Event-driven updates use native lifecycle and the existing record changes,
without tuning a polling interval. Fleet requests its narrow display reader on
file/lifecycle notifications or an adopted snapshot, never on an independent
periodic source probe. Validation compares native-to-common update
lag (median/p95) for end-of-turn context/model, route creation/stage/closure and
question creation/answer across all three harnesses. The target is at most one
additional second; keyboard latency stays within the prototype's +2–11 ms.
A value that cannot meet this is compared with retaining that native field.
While wrapped, Claude's panel shows the common status area in the same place
and with the same formatter as Codex and OpenCode. Claude keeps its reserved
statusline row and keeps running its callback, which stays the value source and
paints the former Hearting fields with that formatter on every callback, as one
row at the native width: the common line with the running jobs at its end
(`>_ name`), shortened by the common line's own narrow-width rule. Its first
callback at session start reads the same shared Git observation as later
callbacks, so folder, branch and model show before the first input; context and quota readings Claude has not reported yet
(it sends them after its first response) are left out, as the native statusline
did, rather than shown as `?`. For the callback's exact session the shell blanks Claude's
statusline area, the rows directly under the input box, when their text equals
the callback's latest recorded output. (11-16, spec rule 60: the rows are blanked
whatever the panel paints, and the first of them is the shell's one line; only a settings
screen or Fleet over the window keeps the native rows.) Folded, the strip takes the row's
place (its one row always paints the session; it carries no Git or job row), so the
values show once and the row is the shell's line. A native screen too short for the whole
record (the bottom layout's ten native rows) shows only its first rows, running
to the screen's last line; those rows are the recorded ones and are blanked
too. A session with a name carries it in the input box's upper border (rule glyphs around one blank-set-off piece
of text, at either end or between); that is still the input box. A screen without that input box, such
as the Ctrl+O transcript, keeps every row. Claude keeps as many rows as the
callback's output has, and at least one while a statusline is set; the one row
leaves two rows under the input box, this row and Claude's own mode row, at
every width and with running jobs. That row is, since 11-16, the shell's one line (spec rule 60: the working folder and `hearting v<release>`); what was the notice
row stood here until then (an answer this session owes, compaction imminent, a context or usage reading at Fleet's
red level, a failed or blocked route). Those four now stand in the panel and on the folded strip (the answer wait,
the notices, the red window, `✕N`; see the strip's order above), and where the panel is not painted Claude's own
statusline shows them (the common line's own order: the wait, compaction, a red reading, then the rest). The Python
`session_panel.notice_line` and the projection's `notice` field are no longer read by the host; they stay as they are.
News and release lines were never on that row: a received peer report stands in MESSAGES, a finished route's result in the
route box (the producer's recent results follow the current routes), and a
waiting release or a switch without scrollback in the panel's tidy-notice slot.
A finished result's row leads its title with the result word (`FAIL · title`),
takes Fleet's failure mark `✕` and color when the result did not pass, and leaves
the rows after the person's next input or ten minutes.
It reuses Fleet's glyphs and colors and adds no collection, setting or judgment.
A hidden (Fleet over the window), focused or not-yet-bound panel and a lost display host show
that native row unchanged; unwrapped sessions keep their complete native rows.
Unwrapped displays remain intact.
First display and updates are compared beside native and Fleet. Last-known
values and event observations belong in their shared source, not a block-only
store.
The marker did not survive Native Ink, so no native row is removed or inferred
from geometry; blanking matches exact recorded text only. Claude's status row
follows its native callback cadence; block updates retain their event-driven
contract. Parity compares Claude's panel status with its native row.
First paint reuses the latest display observation before optional collection.
Native terminal context is presentation evidence only, never input authority.
Fleet may consume that same narrow display observation between its normal
collection passes. The observation is bound to the current native session and
process birth; it contains no prompt, question or answer body. Updating context
or model text does not admit a new session, refresh action authority, complete a
collection generation or schedule another detail pass. Basic collection and its
CPU protection keep their existing cadence.
OpenCode's visible footer context percentage owns its common-line percentage too.
Wrapped Codex keeps its original native arguments, settings and permission flags.
OpenCode's Hearting route footer yields to the shell. The wrapped Codex viewport
reads its native footer unchanged. Concealment requires the unchanged managed
default preference, exact native SID and matching values for all seven managed
items. The work panel must actually paint its model, compact status and session
rows for that same selected session. Custom,
clipped, stale or ambiguous content stays visible. This affects
painting, not the native VT, its coordinates or its input/identity observations.
Person-requested answers use the existing separate action worker so a slow
submission cannot stall native input, readiness or event-driven display values.
An answer originating in a wrapped Codex terminal retains that exact attachment
in its existing private answer claim. Reuse the lifecycle bridge's current-root
proof before accepting it and at the existing native effect boundary, including
retained delivery retries. These authority reads refresh MCP origins even for
already loaded roots; loaded membership alone does not prove current selection.
An unknown selection, including multiple roots without that native viewport
and process evidence, withholds the answer;
an old displayed question, a later question or a waiting worker grants nothing.
This restriction belongs to the wrapped answer, not ordinary full-session-ID
queue delivery. Existing queue and consumption receipts remain unchanged, and
an already consumed answer can still settle after the terminal changes.
The block reserves only the rows it paints. Hidden guidance and empty sections
reserve no rows; native-owned spacing remains under the native renderer.
Inside a complete Herdr pane context, an eligible wrapped session uses Herdr's
official `HERDR_AGENT` foreground-wrapper hint. Keep an explicit operator hint,
leave unwrapped/noninteractive ingress unchanged, and never export it globally.
The hint must be present in the wrapper's initial exec environment so Herdr can
use its native manifests and integration authority. Do not imitate `herdr:`
reports with a Hearting-owned source. Native identity and input guards stay intact.
Preserve the native terminal-title signal through the VT attachment as well.
Herdr's native manifests use that signal for activity and its original title.
Forward normalized, bounded title text only; never forward control characters
inside a title as another terminal command.
A pane address may use that same native attachment only when its birth-bound
owner is the pane's current foreground group. Recheck that join immediately
before delivery; keep the existing composer/lifecycle and Codex queue guards.

Before the first lifecycle callback, a clipped Codex footer may supply only a
read address to the existing loaded `thread/read` display observation. The live
inner process/birth and its existing control socket are checked before and after
the bounded read. The reply supplies model/effort only; it never selects a SID,
publishes an attachment, subscribes/resumes a thread or authorizes input. An
unloaded/foreign/changed/unavailable response stays unknown. The native-output
event triggers this read; it creates no polling loop or additional collector.

In a short window every harness's question popup keeps the same question,
choices, draft and key rows, paging the rest; the panel under it keeps its own.
