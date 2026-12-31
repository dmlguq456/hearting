# The session panel and Fleet, in detail

The [README](../README.md#one-seat-for-every-session) shows what the panel and
Fleet are for. This page collects the keys, layouts, settings, and per-runtime
details behind them. The canonical contract is
[core/references/session-shell.md](../core/references/session-shell.md); peer
requests are specified in [core/OPERATIONS.md](../core/OPERATIONS.md)
(“Peer requests”).

- [Turning it on and off](#turning-it-on-and-off)
- [What the panel shows](#what-the-panel-shows)
- [Keys and mouse](#keys-and-mouse)
- [Narrow windows and folding](#narrow-windows-and-folding)
- [Settings](#settings)
- [Requests and messages](#requests-and-messages)
- [Per runtime](#per-runtime)
- [Fleet details](#fleet-details)

## Turning it on and off

New installations enable a common status area and a Hearting work panel for
new Claude Code, Codex, and OpenCode terminals. Updates preserve existing
choices, including older installations without a shell policy.

```bash
hearting session shell status    # the current choice
hearting session shell disable   # new terminals launch the native CLI as before
hearting session shell enable    # turn it on again
```

Existing sessions keep running either way; installation affects new wrapped
terminals, and running hosts are not replaced. Noninteractive commands and an
unavailable shell runtime run the original CLI without starting a second
native session. Herdr, cmux, and tmux remain optional.

Turning it on puts the panel's launchers first on `PATH` with one marked block
in the shell's startup file. For bash the block also goes into the file a login
shell reads (`~/.bash_profile`, `~/.bash_login`, or `~/.profile`, the first that
exists), so windows opened over ssh or in tmux get the panel too. Turning it off
removes the blocks.

## What the panel shows

The default is a 40-column panel on the right of the native area. Its top
border names the session the way Fleet's row does: the state glyph, the
session number (`[4f]`), the runtime, and `⚑` for a steward. The frame shows
that state the moment the native screen changes: while the session runs it
stands lit and a light passes over the rule that parts the repository from this session, while
an answer waits the whole frame breathes red (another motion, or none, under
[Settings](#settings)). An idle session's frame keeps its agent's color, darkened
(paler on a light terminal); it is gray where the state is not known, and in
mono, eight colors, or `NO_COLOR`. From the top:

| Rows | What they say |
|---|---|
| `REPO` | One row: the repository, then its Git words in parentheses, then the linked-worktree count: `REPO   web-api (main ↑2 ↓5)  wt 1` — the branch, then `✓` when it is level with its upstream or `↑N` in green and `↓N` in red (Fleet's colors), then any merge or rebase warning; `(no-git)` outside a repository. Short of room `wt` goes first, then the label's column, then (in a short window) the buttons below fold, then the longer of the name and the branch loses letters (down to one letter and `…`), and the arrows and the warning go last; a wider window never shows less of the name or the branch. Under it stand **STATUS** and **BACKLOG**, each a button one cell in (its word and number on the button ground, bracketed where no hue can be shown). `STATUS 5` is a button: the number is everything its board shows, and a press opens the status document (its list screen, then whole with Fleet's status lines and markdown tables as aligned columns); nothing is listed under it. `BACKLOG +40` means 40 named topics with open work. Under it are the names of up to five topics (three where the head stands under REPO), each placed by its first job: the smaller `priority:` in `backlog.md` first (1 first), the newest `date:` first at the same priority, and a topic with no ranked job after them, newest first. Opening a topic shows its jobs. With no named topics the count is `+0` and the document's first jobs stand there instead, in the same order; ungrouped jobs of a document with topics are on the board. A press on the head opens `backlog.md` as a board grouped by topic where the document has one (the result you want; else by kind), area or date (`o`/`k`/`a`/`d`), filtered by state (`t`) and searched by title, area or topic (`/`); press a topic name to open its group. The word is dim when the document is not there yet, and neither part stands where the project keeps no artifact root. Short of rows the two parts fold into buttons at the end of the REPO row, with the heads' numbers (`STATUS 5  BACKLOG +139`, then the words alone, before a letter of the name or the branch goes); in the bottom layout the first row ends in the two buttons `STATUS +N  BACKLOG +N` (BACKLOG's `N` is the same whole topic count) and nothing is listed |
| `PEERS` | Directly under `REPO`, the sessions tied by supervision: `[c7] ⚑  ─ [d4] [3b]`, the supervising session, its flag, two cells, a dash, then the sessions it supervises, in that order in every window. A supervised window shows only its own group (`[c7] ⚑  ─ [d4]`); a window that is both shows two groups joined by ` · `. Numbers wear their session's harness color: this window's own bold and at full strength, every other session's one step back (darker on a dark or unknown background, as the `USAGE` names are; lighter on a light one, so in 256 colors or more it is never the same color as this window's number), so the window's own number reads at once; with no color, or in 8 or 16 colors, where the two share one hue, weight alone tells them apart, the flag is Fleet's steward pink, and no session state is shown. Short of cells the last numbers become `+N`; a window with no such relation has no row. The numbers are plain text here; Fleet's session page has the same line, where they open that session's page |
| `MODEL` | The model and effort, and at the row's right end the context gauge and percent, in its level's color: `MODEL  Opus 5.5 xhigh   ━━━━────── 41%`. Short of room the effort goes first, then the gauge shortens (down to five cells), then the model name is shortened; the percent stands alone only where no gauge fits. The route box's owner and worker rows keep their own rule (below). Nothing stands there before the context is known. In OpenCode the MCP count and the cost stand on the row under it |
| `MODEL` … `NOW` | Under one rule without a word that parts the repository from this session. |
| `TITLE`, `NOW` | Fleet's title for the session and what it is doing now, one cell in (as `MODEL`). A press on the NOW row opens this session's story in a popup (below); no row ends in a `›` any more -- the presses stay, and what can be pressed is told by the row itself and the button shape |
| `N QUESTIONS` | The questions waiting for you, in one thin rounded box. The line is rose where this window has a question to answer, dim where only an answer on its way or a wait answered elsewhere stands. Inside, one row each: an answer on its way reads `✓ answer sent · Public only` (the first words green), then each question waiting here `◑ to answer · <its first line>` (on a Korean screen `◑ 답 대기 · …`; the first words red, the line in the body color; three at most, the rest counted on the box's lower border as `↓ 2 more`, `↓2` where that does not fit). The first of them that is answered here ends in the action's first word, short and in rose (`↵ answer`, `↵ 답하기`), on the same row. `Ctrl+]` opens that question and Enter sends from the focused popup. Short of cells, the title is cut with `…` and the action shortens to `↵` so the status and some title text still fit. The choices are the popup's alone. A press on a sent line opens that question with the answer sent (a secret stays `•••`); on a waiting row, that question; anywhere else, the question popup as before. Nothing else in the panel is red but that border, the waiting rows' first words and a wait answered elsewhere's `◑` and count; in mono, eight colors, or `NO_COLOR` the border's weight and the different words tell them apart |
| `N ROUTE` | The route box, one box in three zones under named rules drawn inside it (the names are English in every language): `─ direct ───` (what this session does itself; its line has no `(direct)` bracket: `● code  title`), `─ dispatch ───` (the routes this session currently holds and its recent results) and `─ request ───` (the requests it sent or received). The title counts the routes alone (`2 ROUTE`, `ROUTE` when only requests stand). A zone's name and mark have their own color: direct orange, dispatch violet, request aqua; its rule's line takes the same color, dimmed, so the name stays the brighter mark and the zones' rules stay apart (mono, `NO_COLOR` and fewer than 256 colors keep the dim line). The kind word wears the color of the route's field, `code` blue, `lab` amber, `design` rose, `docs` sand (`draft`, `refine`), `research` sky, and the bracket after it the same color by weight (`quick` dim, `standard` plain, `strong`, `thorough`, `adversarial` bold). The bracket holds two things, on two separate axes. The **form** says how the route runs: `unit` (one unit called, one thing done, no owner), `solo` (the owner alone does the whole procedure of its kind) or `team` (the owner and a worker for each stage); the words are English in every language, and they read as who makes the work (the command's `--shape solo|staged` is the `solo` and `team` shown here). The **intensity** says how heavily the procedure is walked (`quick`, `standard`, `strong`, `thorough`, `adversarial`); it follows the form after a `·` and is always written for `solo` and `team`: `● code(solo·quick)`, `● lab(team·strong)`. A `unit` route shows none (it does one thing and has no procedure to weigh; the record keeps its value, only the screen leaves it out): `● code(unit)`, its bracket the plain weight in the field's hue. A unit route whose recorded field is `other` (a read-only lookup or measure, such as `general/explore`) names the unit's last word in the field's place (`● explore(unit)`), in the body color; Fleet's KIND cell reads the same word, and the recorded field is unchanged. A record with no intensity reads the form alone (`code(team)`); a route of another shape (a frame, an older record) keeps its intensity bracket alone, an older unit route that records no field keeps its bare `unit`, a `direct` route has no bracket, and a unit a worker called stands on its caller's rows with no bracket. The whole bracket wears the color and weight of the intensity. Short of room the intensity goes first (`code(solo)`), then the bracket and the chain as before. A route with no such field (an older one is read by its kind's name) keeps the bold body word and the dim bracket, as do mono, `NO_COLOR` and fewer than 256 colors; on a light face the colors take their dark counterparts. Under the native area the route's row has no command column (`>_ Edit`), its NOW on the row under it. A zone with no rows has no rule. A route in `dispatch`: its kind, form and intensity first (`● code(team·standard)`, after the kinds it continues: `frame ✓ → code(team·standard)`) with the route's time at the right end of that line (short of room its middle text goes first, then the chain behind it and the intensity; the kind word and the time stay; none where the route has no time), its title, who works on it now (role, runtime, model, effort, and context at the right edge of the same row) and what that session is doing now (its NOW, one row ending in `…` where it goes on, one step under the body's ink, none when it has none), and where it stands (`2/4: execute`, the stage name blinking; the word `staged` is never written before the position). The live workers of that stage stand under it in one box with the stage text on its top line, each with its runtime, model, effort and right-aligned context on one row, followed by its NOW; the workers of each stage that has any stand in a box of their own, its top line that stage's position and name (two stages running at once: `2/4: eval-asr`, `3/4: eval-sep`); the setting `worker box` picks `closed` (the default), `open` (the top line and the left side only) or `none` (each stage's row and its workers hung under it by `↳`). The route's first line carries `· 3/6` (with the name, `· 3/6: execute`, where no box holds it, as when no worker runs; short of cells the name goes first, then the stage text, before the kind, the intensity or the time; where the name is not on the first line of a route with no worker, its stage row `3/6: execute` stands under the owner). A route's name takes two rows and ends in `…` where it goes on. In `request`, the requests this session sent (`→`) or received (`←`, `✓` closed): the first row names the other session (`[6c] other-repo claude`: its number, the name of its repository (dim; none for a session of this window's own repository), then its runtime — the model and effort are not named (12-01: the model can change, the harness is enough) — its age at the right), then the title with the status after it on the same row (`review the popup keys · partial answer`; a request takes two rows, never one more for its status); the zone shows three requests at most, in the same order when scrolled. Received open or partial requests come first, then sent requests answered, refused or withdrawn in the last 15 minutes, then the rest in the panel's request order. The count `+N` sits on the zone rule or the ROUTE lower border when the rule cannot show it. Press it to open MESSAGES, which lists all requests delivered to the panel; short of room the title goes before the repository name does, and a status that does not fit even beside three cells of the title stands alone on that row (a sent one not yet read puts its short word `awaiting delivery` on the first row, cut with `…` there, and the title keeps the second). A route a request opened stands in `direct` or `dispatch` like any other. A failed route colors only its own line. A finished route stays with its result -- a passed one for an hour, any other until you close it -- whatever your input in the session since; its first line ends in a `✕` button (on the button ground, bracketed where no hue can be shown) whose press closes it for good, and the rest of the row still opens it. The newest two finished results stand as rows; the rest fold into one `+N finished` button row (with the failures among them counted in it), whose press opens a list of every result still open, each with its own `✕`, `x` or Enter closing the stood-on one, `a` closing them all and Esc leaving |
| `MESSAGES +N` | Up to three messages, one row each: `← [d2] Review is ready      09:01` (the direction, the other session's number, the first line, the time at the right end); its runtime, kind and delivery state are in the popup; short of rows fewer show, `+N` counting the rest; see [Requests and messages](#requests-and-messages) |
| `MEM` | Up to five of the newest saved memory records of this repository and global ones, one or two rows each (`◆` durable or `◇` working, its age and kind, then the headline); a press opens the MEM popup on that record: the newest 90 as a list by day (`Today 54`, `Yesterday 3`, `12-20 3`), each with its kind, its title, `all projects` for a global one, and under it what a decision chose or how the text goes on. The kind word's color says what that kind of record can be for a worker, on the row and in the popup alike: teal for a work-style preference (one carrying a `unit:` or `field:` label, the labels a worker's prompt is given records by), violet for every other type a worker's guidance may come from (feedback, decision, convention, correction, an unlabelled preference), and dim, as before, for the rest (reference, fact, project, lesson …). It is the kind's qualification, not whether a worker was given the record; without color the row reads as before |
| `RESOURCES` | Above `USAGE`, under one rule without a word (above `USAGE` where the hosts are folded; short of rows the rule goes first). It stands folded, a row a host: its name, then one group a GPU in its number's order: the number, the use, the memory and, on a busy GPU, the sessions holding it (`[?]` where Hearting does not know whose it is; several show the first and how many more, `[9c]+1`, the open rows showing them all): `server1  0  0%  0/48G       1 63%  9/48G [3b]`. The groups are one grid for the section: the name column as wide as the longest name, the use and the memory right-aligned, a group with no session blank to the same width, so a group stands on the same cells on every host's row; a GPU nothing runs on is all dim, the use of a busy one in its level's color, and a use or a memory not observed is a dim `?`. A host stands on one row before it keeps those columns: where its row does not fit in them it stands in its own widths (each group as it reads), and only where it fits in no way do its groups go onto further rows, in by the name column, as many on each; those rows stand only on rows the panel leaves empty in every tab, so nothing else moves for them. A host with no GPU (and any host of a backend that sends no GPU number) keeps the summary row: its name, then as many as fit of `GPU 2/4` (the GPUs a process runs on, of all), the sessions holding them, `max 92%` (the highest GPU use observed; `max ?` where none was), `CPU 34%` and `MEM 61%`, in that order. A press on the `RESOURCES` name opens it, and another folds it again; the window keeps which while it is open, and a new panel starts folded. Open, it is one row for each host (this machine and any configured host: `host-a  CPU 34%  MEM 61%`), under it every GPU of the host in its number's order, side by side (`GPU0  92% 21/24G [3b]  GPU1   0%  0/48G`: the use in its level's color, the number being the session that holds it, empty where Hearting does not know it; a GPU nothing runs on is the same group with the sample's values, all of it dim and with no session number), laid out as one grid for the whole section: every group the same width, the label left-aligned, the use and the memory right-aligned, the session numbers left-aligned after them (blank where there is none, so the next group keeps its place), the same number of groups on every row of every host; the host rows align the same way (the name column as wide as the longest name, `CPU` and `MEM` values right-aligned), onto the next row where they do not fit and never splitting one GPU's group. Where the width has room left and the rows would not be more, each group also has Fleet's memory gauge right before its memory number (`GPU0  93% ━━━━━━━━─ 21/24G [3b]`: the same bar as Fleet's `VRAM` gauge, the fill and level color from the memory ratio; a GPU nothing runs on has it all dim; the same width for every group, 4 to 10 cells, the widest the section has room for; the groups may then stand fewer to a row where that keeps the rows as many; not where the memory is already given up, and not on the host rows). Short of cells a host row gives up MEM, then CPU; if that is still short the name is cut with `…` (to 12 cells at least); a GPU's group gives up its memory, then its use, and keeps the session number. It is Fleet's own host sample, which the shared producer takes only while a side panel that draws this section is open (a status line alone, a bottom panel or no panel reads no host), at most once a minute however many windows are open, and not at all while Fleet is open (Fleet reads the hosts every ten seconds and leaves each sample for the producer); so it can be about two minutes old, and is not drawn past that; the panel never reads a host. Short of rows it goes first, GPU rows (folded, a host's further rows) before host rows. A machine with no configured host and no local sample shows none |
| `USAGE` | One row each for Claude, Codex, and OpenCode with the 5h, 7d, and model windows each reports, from the usage records Fleet already keeps; nothing is fetched. Where the three agents report the same windows, their rows share one set of columns, so the same window stands at the same place in each row: its name, then its value right-aligned, then its reset time where one is known (`(↻ ?)` where the value is and its time is not); where they report different windows, each row shows only its own windows as the last row does (`7d 54%(↻ 3d 3h) │ fable 36%`), and `?` only where an agent reports none. Short of cells the shared columns give up the reset times in every row together, then the model windows from the last, and a window of time with a value (5h, 7d, a week, a month) stays; a row on its own gives up its reset times, then 5h, then its model windows from the last, then 7d. The last row shares the gear and fold button's row where it fits there; otherwise the buttons take a row of their own |
| Last row | The gear `⚙` and the fold button `▾` |

Beside the native area, `SAID` under NOW is the last thing you said in this window: a prompt you typed or an answer you picked in the
panel, with what was asked after it. What other sessions send never stands there. A press on it lists everything you said here, the newest first.

Beside the native area, the work tab reads by goal. When the work of this window points at a goal document (`GOAL-*.md`, named by its path in a
task), that goal is a heading: `GOAL`, green while a route runs under it, then its end state, the number of the supervisor that holds it, and
the words you gave. A goal is shown in the window that set it and, for a day, in the windows that launched work for it;
those windows are counted from the launches, so nobody keeps the list, and have no row in the panel.
When a window hands its seat on, its goals and its open discussion go on in the window that takes it, under that window's number, and
leave the earlier one; what the earlier one starts later is its own. A goal's routes stand in their usual boxes under it. A route that names no goal goes under the
window's goal when it has only one, and under `GOAL none` when it has several. Shell commands and schedules keep one box each below the goals, and your discussion one above them. A press on a heading opens the goal document and the work finished for it,
with the other windows that worked on it on the top row (`Also worked on it in the last day  [83] [5a]`).
A goal stays until its document says it was achieved or stopped (a status line under its title). One that has not moved for two days, one at rest and, for a day,
an ended one stand last, a row each (`stalled 5d`, `rests to 01-01`, `✓ achieved`, `stopped`); short of rows one row counts them (`Stalled goals 4 ›`). A window without a goal
looks as it did before.

In the expanded side ROUTE box, the owner's and workers' context values end in
one column, inside the workers' right border when the box is closed. From 50
panel cells the percent has a five-cell gauge. At smaller widths only the
percent is shown. Effort gives way first, then the gauge, from every row of that
route at once, then the runtime, then the model name is shortened. A worker's own time ends its NOW row (the value is cut with `…` before it), or stands before its
context when there is no NOW. A worker without a context reading keeps its time
at the end of its first row when it fits. The session's own `MODEL` row above
the route box ends in its context too, and keeps its gauge (see `MODEL` above).

A unit a worker called (`compose --start --unit …` run from a worker; the registry row names the worker, `caller_attempt_id`) is not a route of this box: it stands on one row right under the row of the worker that called it, two cells in, and a unit it called in turn two cells further in: `⠋ code-review claude Opus 5.5 xhigh  3m` (its mark, the unit's short name, runtime, model, effort, and its time at the right edge; short of cells the effort goes first, then the runtime, then the model, and the name and the time stay). Under the route the row stands in the route row's columns: its title two cells in, the unit's name leading the worker cell, its kind in the kind cell, its time at the end. The columns and the stage form are the route rows' own, as they read with no called unit: a route row never loses a word to the row under it, and the called row is drawn into them (its title cut with `…`, empty where no cells are left; its worker cell folded in the narrow worker line's order; its time cut to the routes' time width). Only where the columns grown by the called rows leave every route row reading the same does the box take them. A called unit follows its caller's rows. A unit that ended cleanly leaves, so its row goes; one that is not running but not over (its process dead and its row not yet closed, waiting for a place, not known) stands under its caller with that state's mark (`✕`, `●`, `◌`), as a route row would carry it. A called unit is not counted: the box's title, a session's `route N` and Fleet's route counts are the current work that session holds (the worker counts by runtime do count it, it is a session that runs). Short of rows these rows go before any other row of the route, and the strip folded to its band draws none. The same unit stands in Fleet's ROUTES and OVERVIEW as an indented row under its caller's route row, and in the route popup's table right under the row of the worker that called it (a unit the owner called, after the last worker row); a press on the row opens the route as one on its caller's row does. The route that called is read as it was before the call.

Each section head reads `N NAME counts`, the name and counts at the left, with no rule (the rule under the repository's rows and the one over `RESOURCES` are the panel's two lines; the
route box and the question box carry their name in their top line); no head or box line ends in a `›` -- a press on them opens as before; messages and memory records stand one cell in; a press on `RESOURCES` opens or folds its rows, and `USAGE` opens nothing. Experiments and the
machine's other sessions read in Fleet (LAB, SESSIONS), not in the panel. A
40-row window keeps two or three rows per section; short of rows the other
sections step down to one row first (`RESOURCES` before any of them), then the route box folds its routes
(the closed workers' box becomes the open one, each NOW's row goes (a NOW is one row at every height and the context stands beside the model, so no second NOW row or `CTX` row is left to give back) and workers use their compact line, then the kind row goes and each route takes one row. A zone's rule stays while one row of the zone shows) and scrolls
in place under the wheel, its borders counting what they hide (`↑ 2 more`, `↓ 22 more`; the REPO row's `↑2 ↓5` is Git's own count). A press on a
section's head or rows opens its popup (below); a press on any row of a route
opens the routes popup on that route's page (Fleet's route page: the frame first, then the route row, then the lines about it). From the press on, the
popup shows that frame at once for every form (unit, solo, team), drawn from the values the panel already holds, in the cells the reading fills (only values
come in; no border, title or name moves, and the reading leaves the frame on its rows; what only the reading knows, a parallel pair, a loop, the owner's raw
strip, more than sixteen stages, can lengthen the frame below its band); a team route's head keeps the form word `team`, never `staged`. A long route (its frame and
lines past what the popup's answer carries) reads as it did, the lines first and the frame under them (right after the press its frame stands, until the reading
replaces it); a route of seven legs or more and one the cache keeps without these values are as they were on both screens), a press on the
section's head (or Ctrl+], ←→) the routes table, a request's row the MESSAGES
popup. Values the host could not refresh for a while are shown, not claimed:
nothing spins, and the frame takes no route state. A value that cannot be read
stays `?`.

The window's last line under the native screen is the shell's one line in
every harness: the working folder at the left and `hearting v<release>` at the
right (a newer release waiting takes its place). OpenCode's cost moves into its
panel. While an answer waits, the question box's border and the folded strip's
`◑to answer N` blink between two clearly different reds once a second, on
Fleet's own beat (still with rule motion `off`; not in mono or `NO_COLOR`).

## Keys and mouse

Ordinary keys stay with the native CLI. A section opens in a popup in the
middle of the window (the native area and the panel together), never by
itself: the question editor for QUESTIONS (up to 132 cells wide; the window less 4 where that is narrower), Fleet's own table at the popup's
width for ROUTE (up to 196 cells; the other table popups up to 116, text 76) (a route unfolded with its failure reason whole, Enter for its
page with its paths), the status document for STATUS (a campaign page Hearting generates opens on its list: a folded heading `▸`, an open one `▾`, the chosen line `▶`; BACKLOG's board groups the same way), this session's story for NOW, and the list of requests and
messages for MESSAGES. A route's page starts at the upper edge of the popup area while it reads.
On a route's page, **e** (or a press on those words) opens its **work basis**: which saved memory each worker was
handed in the input kept for it, what that memory says now, and how it changed. A worker with no kept input reads
unknown. An earlier mention confirms only what appeared in that earlier input. The panel shows a correction
on resume only when both records are visible. It shows records available to this window's project and global records.
It grows down to fit its content and scrolls when the page is taller than that area.
While a popup stands every key and press is its own,
everything behind it reads in one dark gray (the native's output keeps
arriving, still gray, and the native is never told) while the popup stands on
its own lighter ground with bright words; in the question popup a thin line under the question's words (with an empty row above it) parts them from the choices, whose numbers are bold in the question's rose, and the chosen
choice leads with `▶` (the place, as the question being answered and the setting being changed do) and stands on its own blue ground (reversed in mono, eight colors, or
`NO_COLOR`). **Esc**, **Ctrl+]**, its `✕`, or a press outside it closes it.

| Key | What it does |
|---|---|
| **Ctrl+]** | Open a popup: the question you can answer here, else the first section with something in it; again (or **Esc**) closes it |
| **←/→** | Move to the next or previous section (`STATUS · BACKLOG · NOW · QUESTIONS · ROUTE · MESSAGES · MEM`, its name on the popup's bottom line); **Ctrl+]** skips NOW |
| **Tab**, **1–9**, **t** | In a question: the next waiting question, an option (**↑/↓** too; **PgUp/PgDn** read a long question), an answer in text, including pasted text; **p**, **f**, **r**, **w** below work while you choose and are letters while you type |
| **Enter** | In a question: send, once every form field is answered. Before you choose or write anything the first press only picks the recommended choice, and a second one sends it; the popup closes and keys go back to the native CLI. In ROUTE: the unfolded route's page, and again back to the table (a popup opened on a route's page goes to the table first, then back to the page) |
| **↑/↓** | In ROUTE: unfold the next route; elsewhere read on (**PgUp/PgDn** a page) |
| **e** | On a route's page: its work basis; again (or **Enter**, **Esc**) back to the page |
| **↑/↓**, **Enter** | In NOW: choose a line of the story (oldest first, the latest NOW at the bottom; a prompt's own NOW values fold under it and open with it). **Enter** reads that part of the conversation in the popup and again goes back to the list; on a route line it opens that route's page, on a question or message line that section's popup. Nothing is sent to the agent's window. A very long story shows `… N earlier lines` on top where the oldest were left out |
| **k/a/d/o**, **t**, **/** | On the BACKLOG board: group by kind, area, date or topic (a backlog with a topic opens on topic), show one state, find a title (**Tab** first an area's name, again a topic's) |
| **↑/↓**, **Enter** | In MESSAGES and MEM: choose a request, a message or a memory; **Enter** (or a press) opens it in place and closes it again. **PgDn** reads a long one to its end |
| **p** | Fold the panel into the strip, or open a folded one (the popup closes) |
| **f** | Open Fleet in the same window; **Ctrl+]** closes it and returns |
| **r**, **w** | The MESSAGES popup; this repository's open work |
| Click | A section's head or rows open its popup, a goal's heading its document; a name on the popup's bottom line moves there; the wheel reads a long table on |
| Drag, two presses | In a popup: dragging over its words selects them and letting go copies them to your terminal's clipboard (`copied` stands beside the `✕` a moment). Two presses copy the link or path under them whole, over the rows it was folded onto, else the word; three the line (words that are themselves pressed, a choice's or a row's, only the link). A question's folded lines are copied as they were asked. A press on a choice or a row acts when it is let go, so a drag that starts there picks nothing |

Choices and drafts survive moving between questions. The line
`✓ answer sent · <choice>` stays while delivery is pending. If the answer never
reached that session, the question comes back and says so; choose again. After receipt or
application it stays only until ten minutes after sending. A press on the line
opens a read-only view of the question and answer as they were at that moment.
Use **Esc/Ctrl+]** to close it or click another panel row to switch. **↑/↓**,
**PgUp/PgDn** and the wheel scroll long text. Other keys have no effect in the
view. A transport receipt is
shown separately from proved consumption, and expired or cancelled questions
cannot be submitted. In a question, **↑/↓** scroll long content and an explicit
count marks the hidden lines; a question section with nothing in it is not
drawn. A question that has to be answered somewhere else says
where instead of offering choices: `answer below` (in the native input),
`answer in its window`, or `answer in the parent`. Only **f** opens Fleet. In
Fleet, **Ctrl+]** on a session page opens that exact session's panel.

<p align="center">
  <img src="fleet/panel-question.png" alt="The bottom layout in a 100-column window: the panel under the native area. Its head shows session [9c], Sonnet 5.5, context 33%, the title Release notes 2.4 and NOW Choose a layout; under it the 2 QUESTIONS box with a rose border, the first question, its three choices as text, the first recommended, and answer, Ctrl+] at the right; then messages and the usage of the three agents." width="90%">
</p>
<p align="center"><sub>The bottom layout: the question to answer here in a rose-bordered box, which <b>Ctrl+]</b> or a press opens in the popup. The conversation is illustrative; demo data.</sub></p>

## Narrow windows and folding

**▾** at the right end of the last row, right of the gear (**▾** also when the
panel is under the native area), folds the panel into a strip under the native
area, whose **▴** opens it again from the same corner; the native area gets
the whole width back. The strip is one row at any window height:
`● [4f] web-api │ Opus 5.5 xhigh │ CTX ━━━━──── 46% │ 5h 12% │ 7d 66% │ ◑to answer 1 │ 3 ROUTE ⠏2 ✕1 │ MESSAGES ← [b2] → [9c]`
with **▴** at its right end. The wait shows only while you owe an answer; compaction about to
happen or a tidy notice takes its place; the Git branch follows the project
where it fits. Narrow, whole values go: reset times, branch, effort, 7d, 5h,
the model, the message sessions (their count stays), MESSAGES, the project, a
window at Fleet's red level (it outlasts the other windows), the context bar
(its percent stays), the route counts, and at 30 cells the session number; the
state, wait, `N ROUTE`, and **▴** stay. A press on the wait opens the question
popup, on the routes or MESSAGES their popup above the strip, anywhere else
opens the panel again; from the keyboard, **Ctrl+]** then **p**. Where the open
panel would leave the native area under 60 columns (a 40-column panel in a
terminal under 102 columns) it folds by itself into the same strip and opens
again with room; a choice made by hand holds at every width. In the bottom
layout (when `layout` is set to bottom, or when you open the panel by hand in a
window too narrow to hold it beside the native area, until the window widens)
the panel sits under the native area.

## Settings

While a session works, its working spinners (the head line's, and the owner, worker and frame-leg rows of the route box, wherever the row names its harness) turn in that harness's color, and the moving frame and the head rule's light (every `rule motion` kind) take steps of the same color; stopped, waiting, failed and finished marks and a window with no known harness keep their state colors, and a waiting session's red breath is unchanged.

**⚙** opens a centered settings popup over the terminal. The same list opens with the panel
beside or below your session. Use ↑↓ to move, Tab or Shift+Tab to jump between groups, and
`/` to find a setting, including those inside a group. Press Enter to open a group or jump to
a search result. Use ←→ or −/+ to adjust a value.

The two **Panel** groups preview placement,
panel position (right or left), width, narrow-window behavior, bottom height,
auxiliary detail, route line, worker box (`closed`, the default, `open`, or
`none`: how a stage's workers stand in the route box), rule motion (`rule`, the default: the lit frame
and the light over the rule; `border`: one arc round the frame; `scanners`: a
wide wave round it; `off`), theme (terminal, light terminal, or monochrome),
and shade (none, light, or medium). The panel keeps a backup when saving `session-shell.json`.
Fleet takes its light colors from the same `light terminal` choice, the next time it opens.
Outside the popup, dragging the side boundary resizes and saves the panel.

Under **Harness**, each row shows whether that agent CLI is connected to Hearting (`●`) or not
(`○`), and what stands in the way of work, such as a missing sign-in. Open one to connect or
disconnect it with ←→ and `s`. The rules are those of `hearting connect` and `hearting disconnect`:
connecting needs the CLI and its sign-in, the last connected harness stays, and the window says
why when a choice is not saved. The rows below it only read: install, sign-in, Hearting's own
files, and the usage the panel already has. The window asks the CLIs once when it opens and shows
`Checking` until they answer.

In the same harness, each profile is one row: Enter selects its model, then its effort, and ←→ sets
what happens when a newer version comes (`follow`, `keep`, or `restore` an earlier model; `held` means a
newer version was refused). A name that is always the newest version, such as `opus`, reads `Newest` and
has nothing to set. You can also set context length. **Fleet** has the
allocation strategy, recent attempts, usage threshold, headroom exponent, steward check interval
and supervisors per repository. Both groups use Fleet's settings files.

`▶` marks the cursor, `✓` a saved choice and `*` an unsaved change. Press `s` on a list to save
all changes. Settings you left alone keep the latest values saved by other windows. Choosing
a model for a profile keeps the `follow` or `keep` you set unless you change it too. `held`, and a `keep`
that came from restoring a model, go with the old model where the profile names its model directly, and that profile follows again.
Other profiles using the same tier are unaffected. After a partial save, `s` retries only
the remaining changes. Esc goes back one
step and cancels unsaved edits at the first list. There, `d` previews panel defaults and restores
the opening Fleet values while keeping your model edits.

## Requests and messages

A **request** is work handed from one session to another, with a number,
revisions, and reports. You ask in your own words (“Ask session [b2] to re-run
the tests and report back”); the agent runs the commands:

```bash
hearting run peer-steward request <session> --body-file <file>   # new request; --rev <label> supersedes, <rq-id> --cancel withdraws
hearting run peer-steward report [<rq-id>] --partial --result "<line>"   # or --reject "<why>", or a final report without --partial
hearting run peer-steward show [<rq-id>]                         # the sealed body; no id: this session's open requests
```

The other session may be on another registered server: `request 74@server-a …`
is the same command, its reports come back the same way, and a received one is
listed as `rq-…@server-b`. A discussion does not cross.

The line that reaches the other conversation names the request; the body
stays sealed, and the receiving model opens it with `show`. Delivery and work
are separate: a receipt does not change a request's state; only a final or
reject report, or the requester's cancel, closes it, and a partial report keeps
it open. A report is not approval, release, or a user answer. A request
follows the other session to a successor only when Hearting's lineage confirms
the handover.

In the panel, every open request has rows in the route box's `request` zone, under its own rule:
`→ [b2] codex gpt-5.5 high   2m`, its title, then `partial answer`; a request row opens the MESSAGES popup on that request. The
popup is a list in groups, each with its count: **To answer**, **Waiting**, **Done**, **Messages** (a group with nothing is not shown). A request
takes two rows, its title with its state and age, then its latest answer or the first words of its body; `to answer` and `partly answered` are
yellow, and only those still need you. **Enter** or a press opens one in place: the
parties and number, `REV`, the delivery (`sent`, `delivered`, `seen`; `awaiting delivery` and why while the other window has not taken it in, as `peer-steward show` says), `WORK`
(`open`, `partial answer`, `final answer`, `rejected`, `cancelled`, with what is
left), every report, and the body. A closed request stays 15 minutes after it closed, sent or received; on the panel its result stands first and then the way it went (`✓ ←` answered, `✕ →` rejected or cancelled; the result green or red, the arrow the request color; at 36 cells its time gives way); a sent one
stays longer until its last answer has been seen. After that, **Past** at the bottom of the popup keeps what closed in the last 7 days, requests and
discussions, sent or received: **Enter** unfolds it, and again on a row reads that one (also in a window you restored).
With nothing else left there the tab keeps one row, `MESSAGES Past`; press it.

A message you sent that has not gone into the other window reads the same in `MESSAGES` (`→ [b2] · awaiting delivery · text stands in its input …`): the first words always show, the reason as far as the row reaches, and the `MESSAGES` popup shows it whole when you open the message.

<p align="center">
  <img src="fleet/requests.png" alt="Two panels: in its route box, under the request rule, the session that asked shows an arrow to [b2] with its harness, model, and effort, Test run, partial answer, and a finished review, its check mark followed by the arrow it went; in its route box, under the request rule, the session that was asked shows an arrow from [4f] with its harness, model, and effort, Test run, partial answer." width="80%">
</p>

**Messages** are short notes, sent with
`hearting run peer-steward prompt <session> --body-file <file>`; reply text
addressed to another session in a conversation reaches nobody. **Looking after a session**
(`hearting run peer-steward watch <session>`) puts it on this session's list: this session is told once
when that window closes (one that closes within seconds of being listed shows in the next check), and every two hours what
each listed session is doing. None of these needs herdr
or tmux.

How an idle session is reached differs by runtime
([core/ADAPTATION.md](../core/ADAPTATION.md), PG-59):

- In a terminal with the panel, the shell injects a waiting message, request
  line, or report into an idle Claude Code, Codex, or OpenCode session when its
  input is empty and no form is open. With text typed or a menu open it waits,
  and the sender sees `awaiting delivery` with the reason.
- Codex takes them through its own thread queue, with or without the panel.
- Outside the panel's terminal, Claude Code takes them at its next callback
  (an idle session at your next prompt), and OpenCode at its next idle or tool
  callback. Neither is woken at once; the request stays open and listed on
  both sides.

Fleet lists a session's requests on its session page, in the `request` zone of its route list, and shows the newest as a PEERS
link; it has no list of every request across sessions, and you cannot send a request or
message from Fleet yet.

## Per runtime

- **Claude Code.** The panel shows the same status area as Codex and OpenCode,
  and the row under the input is the shell's one line there too (the working
  folder and `hearting v<release>`). What you must do now stands in the panel
  or its folded strip: an answer you owe in the question box and the strip's
  `◑to answer N`, compaction about to happen in the panel's top and the strip's
  `⚠`, a red usage reading in `USAGE` and on the strip (on a narrow strip the
  other windows go first and the red one stays), a failed or blocked route in
  the route box and the strip's `✕N`. News stays in the panel: messages in
  `MESSAGES`, a finished route's result in the route box. Where the panel is
  not painted (Fleet over the window, the settings screen, a window not yet
  bound), Claude's own statusline shows the status line itself, keeping what
  is urgent first on a narrow screen.
- **Codex.** A wrapped Codex keeps its native shared-daemon startup. The shell
  hides the footer's thread ID (it stays on the inner screen for
  identification; a Codex window without the shell still shows it), and the
  rest of that row can yield duplicate paint to the common area. Custom,
  clipped, or uncertain rows remain visible. Codex context keeps the latest
  server-reported usage; a separate `compaction imminent` label appears only
  when the exact session's current native diagnostic supports it, and
  unavailable or stale diagnostic data stays unknown. The 500K/700K
  preservation notices do not guarantee remaining time before native
  compaction.
- **OpenCode.** It uses the same panel and settings. Its own sidebar is hidden
  in the shell window (OpenCode's toggle still opens it), with Context in its
  footer and its MCP server count in the panel; its cost stands after the
  context in the panel.

Where independent telemetry cannot provide a value, the native context display
remains as a fallback. Answers keep the existing queue and consumption
receipts; an unproved native target stays pending.

## Fleet details

- **NOW and the expanded row.** NOW is what the session is doing now (`·`
  when nothing is observed). Expand a row in OVERVIEW for LAST INPUT and
  RECEIVED: `› 1m · …` is your last confirmed input, `› ?` means the text
  cannot be confirmed (including older inputs whose first line was not kept,
  or sessions with no readable input record), and `› ·` means no human input
  was recorded. Received peer and runtime messages show their first lines
  without notification wrappers.
- **The project page.** Select a project in the session list for its campaign status
  (up to three campaign summaries), backlog and work in progress, open
  requests and stages, completed results, recent small work records, its
  `LAB` table (the experiment board, which the panel does not draw), and its
  sessions. Open work uses the same records as MEMORY;
  saving a memory does not count as completing a task.
- **Pages and raw output.** Select a session or a request to open its page,
  and from there its raw output: tool calls and results in order, without
  opening the runtime itself.
- **Commands.** `fleet --once` and `fleet --json` need no `curses`, so they
  also work on Windows under Git Bash; `fleet-monitor` is the earlier
  group/process view. Session titles follow your language; set
  `title_language` in `${XDG_CONFIG_HOME:-~/.config}/hearting/fleet.json` to
  override it.
- **First screen.** A newly started window draws its first screen as soon as
  the session list is read and marks the cells still loading `details wait`;
  the rest fills in as it is read.
