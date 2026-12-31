#!/usr/bin/env bash
# A direct run re-enters under tools/run-tests.py isolation (no real HOME, state, herdr or tmux).
[ -n "${HEARTING_TEST_ISOLATED:-}" ] || exec python3 "$(dirname -- "$0")/../run-tests.py" --direct-run bash "$0" "$@"
. "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/test-isolation.sh"
hearting_test_isolate
set -euo pipefail

ROOT=$(git rev-parse --show-toplevel)
MEM="$ROOT/tools/memory/mem.py"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
export MEM_STORE="$TMP/store"
export MEM_RECALL_EVENTS="$TMP/recall-events.jsonl"
export MEM_RECALL_RECEIPTS="$TMP/receipts"
mkdir -p "$MEM_STORE" "$TMP/project-a" "$TMP/project-b"

add_a() { (cd "$TMP/project-a" && python3 "$MEM" add "$@" | sed -n 's/.*→ //p'); }
add_b() { (cd "$TMP/project-b" && python3 "$MEM" add "$@" | sed -n 's/.*→ //p'); }
boot() { (cd "$TMP/project-a" && python3 "$MEM" bootstrap-context --cwd "$TMP/project-a" "$@"); }

long_body=$(python3 -c "print('longmarker ' + 'x' * 3000)")
first=$(add_a durable feedback 'firstgroupmarker report layout prefers html tables.' --headline 'first group pref')
second=$(add_a durable decision 'secondgroupmarker project decision on figures.' --headline 'second group decision')
long=$(add_a durable feedback "$long_body" --headline 'long body pref longmarker')
foreign=$(add_b durable feedback 'firstgroupmarker foreign project preference.' --headline 'first group foreign')
fact=$(add_a durable fact 'firstgroupmarker a plain fact record.' --headline 'first group fact')
old=$(add_a durable feedback 'firstgroupmarker superseded preference.' --headline 'first group old')
(cd "$TMP/project-a" && python3 "$MEM" supersede "$old" --by "$first" >/dev/null)
for n in 1 2 3 4 5 6 7; do
  add_a durable feedback "capmarker preference number $n." --headline "capmarker pref $n" >/dev/null
done

# Baseline of everything a read path must not change.
snapshot() {
  python3 - "$MEM_STORE/memory.db" <<'PY'
import hashlib, sqlite3, sys
con = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
rows = con.execute("select id,last_accessed,strength,status from records order by id").fetchall()
print(hashlib.sha256(repr(rows).encode()).hexdigest())
PY
}
before=$(snapshot)

# 1) query groups rank in order, scope/type/status fences hold
boot --query 'firstgroupmarker' --query 'secondgroupmarker' > "$TMP/order.out"
grep -q "$first" "$TMP/order.out"
grep -q "$second" "$TMP/order.out"
first_line=$(grep -n "$first" "$TMP/order.out" | head -1 | cut -d: -f1)
second_line=$(grep -n "$second" "$TMP/order.out" | head -1 | cut -d: -f1)
[ "$first_line" -lt "$second_line" ]
if grep -Eq "$foreign|$fact|$old" "$TMP/order.out"; then echo "fence leak" >&2; exit 1; fi
head -1 "$TMP/order.out" | grep -q '^# Saved preferences'
grep -q 'firstgroupmarker report layout' "$TMP/order.out"

# 2) limit and byte caps; long body is truncated
boot --query 'capmarker' --limit 3 > "$TMP/limit.out"
[ "$(grep -c '^## \[' "$TMP/limit.out")" -le 3 ]
boot --query 'longmarker' > "$TMP/long.out"
grep -q '… (truncated)' "$TMP/long.out"
[ "$(wc -c < "$TMP/long.out")" -le 1900 ]
boot --query 'capmarker' --query 'longmarker' --query 'firstgroupmarker' --limit 6 --max-bytes 500 > "$TMP/bytes.out"
[ "$(wc -c < "$TMP/bytes.out")" -le 500 ]
boot --query 'capmarker' --limit 99 --max-bytes 999999 > "$TMP/clamp.out"
[ "$(grep -c '^## \[' "$TMP/clamp.out")" -le 6 ]
[ "$(wc -c < "$TMP/clamp.out")" -le 8192 ]

# 3) no side effects: no rows touched, no events, no receipts
[ "$(snapshot)" = "$before" ]
[ ! -e "$MEM_RECALL_EVENTS" ]
[ ! -e "$MEM_RECALL_RECEIPTS" ]
# ...and no exchange bookkeeping: a pending sync-failure notice stays for the next foreground
# command (the read must not consume it), and no schedule lock appears in the store
printf '%s' '{"failure_notice": {"reason": "remote-unavailable"}}' > "$MEM_STORE/.exchange-state.json"
state_before=$(sha256sum < "$MEM_STORE/.exchange-state.json")
boot --query 'firstgroupmarker' --topic 'unit:qa/code-review' --topic 'field:code' > /dev/null
[ "$(sha256sum < "$MEM_STORE/.exchange-state.json")" = "$state_before" ]
[ ! -e "$MEM_STORE/.exchange-schedule.lock" ]
rm -f "$MEM_STORE/.exchange-state.json"

# 4) no query, no match: silent
[ -z "$(boot)" ]
[ -z "$(boot --query 'zzznomatchzzz')" ]

# 5) missing / broken / capsule-less store: silent, rc 0, nothing created
EMPTY="$TMP/empty-store"; mkdir -p "$EMPTY"
out=$(MEM_STORE="$EMPTY" python3 "$MEM" bootstrap-context --cwd "$TMP/project-a" --query firstgroupmarker)
[ -z "$out" ]
[ ! -e "$EMPTY/memory.db" ]
BROKEN="$TMP/broken-store"; mkdir -p "$BROKEN"
head -c 4096 /dev/urandom > "$BROKEN/memory.db"
out=$(MEM_STORE="$BROKEN" python3 "$MEM" bootstrap-context --cwd "$TMP/project-a" --query firstgroupmarker)
[ -z "$out" ]
NOFTS="$TMP/nofts-store"; mkdir -p "$NOFTS"
python3 - "$NOFTS/memory.db" <<'PY'
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute("create table records(id text primary key, body text)")
con.commit()
PY
out=$(MEM_STORE="$NOFTS" python3 "$MEM" bootstrap-context --cwd "$TMP/project-a" --query firstgroupmarker)
[ -z "$out" ]

# 6) exact label lookup: only labelled records, unit before field, fences and caps
before=$(snapshot)
lu=$(add_a durable preference 'unitlabelmarker unit-level way of working.' --headline 'unit way' --topic 'unit:qa/code-review')
lf=$(add_a durable preference 'fieldlabelmarker field-level way of working.' --headline 'field way' --topic 'field:code')
lb=$(add_a durable user-correction 'bothlabelmarker covers unit and field.' --headline 'both way' --topic 'Field:Code' --topic 'unit:qa/code-review')
lx=$(add_a durable preference 'otherlabelmarker belongs to another field.' --headline 'other way' --topic 'field:docs')
lfact=$(add_a durable fact 'factlabelmarker is not an instruction record.' --headline 'fact way' --topic 'field:code')
lforeign=$(add_b durable preference 'foreignlabelmarker other project way.' --headline 'foreign way' --topic 'field:code')
(cd "$TMP/project-a" && python3 "$MEM" add durable preference 'plainmarker has no label at all.' --headline 'plain way' >/dev/null)
boot --topic 'field:code' --topic 'unit:qa/code-review' > "$TMP/topic.out"
for id in "$lu" "$lf" "$lb"; do grep -q "$id" "$TMP/topic.out"; done
if grep -Eq "$lx|$lfact|$lforeign|plainmarker" "$TMP/topic.out"; then echo "label leak" >&2; exit 1; fi
[ "$(grep -c '^## \[' "$TMP/topic.out")" -eq 3 ]
# both unit-labelled records come before the field-only record
[ "$(grep -n "$lf" "$TMP/topic.out" | head -1 | cut -d: -f1)" -gt "$(grep -n "$lu" "$TMP/topic.out" | head -1 | cut -d: -f1)" ]
[ "$(grep -n "$lf" "$TMP/topic.out" | head -1 | cut -d: -f1)" -gt "$(grep -n "$lb" "$TMP/topic.out" | head -1 | cut -d: -f1)" ]
# the same label puts the record in and finds it: ':' and '/' survive, case folds
[ "$(python3 - "$MEM_STORE/memory.db" "$lb" <<'PY'
import sqlite3, sys
con = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
print(",".join(r[0] for r in con.execute("select topic from record_topics where record_id=? order by topic", (sys.argv[2],))))
PY
)" = "field:code,unit:qa/code-review" ]
boot --topic 'UNIT:QA/Code-Review' | grep -q "$lu"
# a label match outranks a query match, and a query still fills the remainder
boot --topic 'unit:qa/code-review' --query 'firstgroupmarker' > "$TMP/mixed.out"
[ "$(grep -n "$lu" "$TMP/mixed.out" | head -1 | cut -d: -f1)" -lt "$(grep -n "$first" "$TMP/mixed.out" | head -1 | cut -d: -f1)" ]
# caps: six bodies at most for this work's labelled records, 6144 bytes, and the explicit limit
for n in 1 2 3 4 5 6; do add_a durable preference "caplabelmarker number $n." --topic 'field:cap' >/dev/null; done
boot --topic 'field:cap' > "$TMP/captopic.out"
[ "$(grep -c '^## \[' "$TMP/captopic.out")" -eq 6 ]
[ "$(wc -c < "$TMP/captopic.out")" -le 6144 ]
boot --topic 'field:cap' --limit 2 | grep -c '^## \[' | grep -qx 2
add_a durable preference "$long_body" --topic 'field:long' >/dev/null
boot --topic 'field:long' > "$TMP/longtopic.out"
grep -q '… (truncated)' "$TMP/longtopic.out"
[ "$(wc -c < "$TMP/longtopic.out")" -le 1900 ]
# unknown label: empty, rc 0; broken store with a label: empty, rc 0
[ -z "$(boot --topic 'unit:no/such')" ]
out=$(MEM_STORE="$BROKEN" python3 "$MEM" bootstrap-context --cwd "$TMP/project-a" --topic field:code)
[ -z "$out" ]
# without --topic the output is byte-identical to before the labelled records existed
boot --query 'firstgroupmarker' --query 'secondgroupmarker' > "$TMP/order2.out"
cmp "$TMP/order.out" "$TMP/order2.out"
# the label path is read-only too (the new records were added after the baseline)
snapshot_after=$(snapshot)
boot --topic 'field:code' >/dev/null
[ "$(snapshot)" = "$snapshot_after" ]
[ ! -e "$MEM_RECALL_EVENTS" ]
[ ! -e "$MEM_RECALL_RECEIPTS" ]
# 7) the label path keeps the same fence as the query path, and orders by strength then update
# (rows are edited in the isolated test store only, to make states the CLI cannot add directly)
setdb() { python3 - "$MEM_STORE/memory.db" "$@" <<'PY'
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute(sys.argv[2], tuple(sys.argv[3:]))
con.commit()
PY
}
fk=$(add_a durable preference 'fencekeepmarker is active and clean.' --topic 'field:fence')
fold=$(add_a durable preference 'fenceoldmarker will be superseded.' --topic 'field:fence')
(cd "$TMP/project-a" && python3 "$MEM" supersede "$fold" --by "$fk" >/dev/null)
finj=$(add_a durable preference 'fenceinjmarker carries an injection mark.' --topic 'field:fence')
setdb "UPDATE records SET injection_flag=1 WHERE id=?" "$finj"
fexp=$(add_a durable preference 'fenceexpmarker is past its expiry.' --topic 'field:fence')
setdb "UPDATE records SET expires='2000-01-01' WHERE id=?" "$fexp"
fok=$(add_a durable preference 'fencefuturemarker expires in the future.' --topic 'field:fence')
setdb "UPDATE records SET expires='2999-01-01' WHERE id=?" "$fok"
boot --topic 'field:fence' > "$TMP/fence.out"
grep -q "$fk" "$TMP/fence.out"
grep -q "$fok" "$TMP/fence.out"
if grep -Eq "$fold|$finj|$fexp" "$TMP/fence.out"; then echo "label fence leak" >&2; exit 1; fi
[ "$(grep -c '^## \[' "$TMP/fence.out")" -eq 2 ]
# one label, same unit rank: higher strength first, then the more recently updated
rlow=$(add_a durable preference 'rankmarker low strength.' --topic 'field:rank')
rhigh=$(add_a durable preference 'rankmarker high strength.' --topic 'field:rank')
rold=$(add_a durable preference 'rankmarker same strength, older update.' --topic 'field:rank')
rnew=$(add_a durable preference 'rankmarker same strength, newer update.' --topic 'field:rank')
setdb "UPDATE records SET strength=1,updated='2030-01-01' WHERE id=?" "$rlow"
setdb "UPDATE records SET strength=9,updated='2030-01-01' WHERE id=?" "$rhigh"
setdb "UPDATE records SET strength=5,updated='2030-01-01' WHERE id=?" "$rold"
setdb "UPDATE records SET strength=5,updated='2030-02-01' WHERE id=?" "$rnew"
boot --topic 'field:rank' --limit 4 > "$TMP/rank.out"
line() { grep -n "$1" "$TMP/rank.out" | head -1 | cut -d: -f1; }
[ "$(line "$rhigh")" -lt "$(line "$rnew")" ]
[ "$(line "$rnew")" -lt "$(line "$rold")" ]
[ "$(line "$rold")" -lt "$(line "$rlow")" ]
# 8) every condition a record states must hold; an axis the worker does not know never rules it out
cmp_proj=$(python3 - "$MEM_STORE/memory.db" "$first" <<'PY'
import sqlite3, sys
con = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
print(con.execute("select cwd_origin from records where id=?", (sys.argv[2],)).fetchone()[0])
PY
)
both_ok=$(add_a durable preference 'bothaxismarker unit and field both hold.' --headline 'both hold' --topic 'unit:qa/code-review' --topic 'field:code')
both_bad=$(add_a durable preference 'badaxismarker the field is another one.' --headline 'wrong field' --topic 'unit:qa/code-review' --topic 'field:docs')
multi_ok=$(add_a durable preference 'multivaluemarker one of two fields holds.' --headline 'two fields' --topic 'field:docs' --topic 'field:code')
frame_rule=$(add_a durable preference 'framerulemarker a frame knows only its unit.' --headline 'frame rule' --topic 'unit:plan/frame' --topic 'field:docs')
repo_ok=$(add_a durable preference 'repookmarker this project only.' --headline 'this project' --topic 'field:code' --topic "repo:$cmp_proj")
repo_bad=$(add_a durable preference 'repobadmarker another project only.' --headline 'other project' --topic 'field:code' --topic 'repo:git:example.invalid/other/repo')
repo_free=$(add_a durable preference 'repofreemarker states no project.' --headline 'any project' --topic 'field:code')
boot --topic 'unit:qa/code-review' --topic 'field:code' --limit 6 --max-bytes 8192 > "$TMP/axes.out"
for id in "$both_ok" "$multi_ok" "$repo_ok" "$repo_free"; do grep -q "$id" "$TMP/axes.out"; done
if grep -Eq "$both_bad|$repo_bad|$frame_rule" "$TMP/axes.out"; then echo "axis leak" >&2; exit 1; fi
# a single owner knows only its field; a frame knows only its unit: neither loses a record for the missing axis
boot --topic 'field:code' --limit 6 --max-bytes 8192 > "$TMP/owner.out"
grep -q "$both_ok" "$TMP/owner.out"
if grep -q "$both_bad" "$TMP/owner.out"; then echo "field condition ignored" >&2; exit 1; fi
boot --topic 'unit:plan/frame' > "$TMP/frame.out"
grep -q "$frame_rule" "$TMP/frame.out"
# the line says what matched
grep -E "^(## |- )\[.*\] $both_ok .*· matched: unit:qa/code-review, field:code" "$TMP/axes.out" >/dev/null
grep -E "^(## |- )\[.*\] $repo_ok .*· matched: field:code, repo" "$TMP/axes.out" >/dev/null
grep -E "^## \[.*\] $first \(.*\) · matched: query" "$TMP/order.out" >/dev/null
# direct instructions before records with no stated origin before observations, whatever their update order
od=$(add_a durable preference 'originmarker said directly.' --topic 'field:origin')
on=$(add_a durable preference 'originmarker no stated origin.' --topic 'field:origin')
oo=$(add_a durable preference 'originmarker only observed.' --topic 'field:origin')
setdb "UPDATE records SET tags='[\"preference-origin:direct\"]',updated='2030-01-01' WHERE id=?" "$od"
setdb "UPDATE records SET updated='2030-02-01' WHERE id=?" "$on"
setdb "UPDATE records SET tags='[\"preference-origin:observed\"]',updated='2030-03-01' WHERE id=?" "$oo"
boot --topic 'field:origin' > "$TMP/origin.out"
[ "$(grep -n "$od" "$TMP/origin.out" | head -1 | cut -d: -f1)" -lt "$(grep -n "$on" "$TMP/origin.out" | head -1 | cut -d: -f1)" ]
[ "$(grep -n "$on" "$TMP/origin.out" | head -1 | cut -d: -f1)" -lt "$(grep -n "$oo" "$TMP/origin.out" | head -1 | cut -d: -f1)" ]
grep -E "^## .* $od .*· direct$" "$TMP/origin.out" >/dev/null
grep -E "^## .* $oo .*· observed$" "$TMP/origin.out" >/dev/null
# 9) a record past the byte or count limit stays as a title and ID line; the next candidate is still read
for n in 1 2 3 4 5 6; do add_a durable preference "overlong$n $long_body" --topic 'field:over' >/dev/null; done
s1=$(add_a durable preference 'overshortone a short instruction after the long ones.' --headline 'short one' --topic 'field:over')
s2=$(add_a durable preference 'overshorttwo a second short instruction.' --headline 'short two' --topic 'field:over')
setdb "UPDATE records SET tags='[\"preference-origin:observed\"]' WHERE id IN (?,?)" "$s1" "$s2"
# The first short record is the one this test requires to fit; give it priority over the second.
setdb "UPDATE records SET strength=2 WHERE id=?" "$s1"
boot --topic 'field:over' > "$TMP/over.out"
[ "$(printf %s "$(cat "$TMP/over.out")" | wc -c)" -le 6144 ]
[ "$(grep -c '^## \[' "$TMP/over.out")" -le 6 ]
grep -q "$s1" "$TMP/over.out"
# the second short record is a title or, when the title lines are full, in the count line
grep -q "$s2" "$TMP/over.out" || grep -Eq '^\(\+[0-9]+ more matching records not listed\)$' "$TMP/over.out"
grep -q '^- \[durable/preference\] ' "$TMP/over.out"
grep -q 'mem show <id> --no-touch' "$TMP/over.out"
# a lookup that cannot run still starts the worker with an empty block
out=$(MEM_STORE="$BROKEN" python3 "$MEM" bootstrap-context --cwd "$TMP/project-a" --topic field:over)
[ -z "$out" ]
snapshot_after=$(snapshot)
boot --topic 'field:over' --topic 'field:origin' >/dev/null
[ "$(snapshot)" = "$snapshot_after" ]
# 10) a query hit meets the same conditions as a label hit; the project key is compared as stored
q_ok=$(add_a durable preference 'qmarker eligible tagged for this project.' --headline 'qmarker eligible' --topic "repo:$cmp_proj" --topic 'field:code')
q_free=$(add_a durable preference 'qmarker states no condition.' --headline 'qmarker free')
q_repo=$(add_a durable preference 'qmarker another project.' --headline 'qmarker other repo' --topic 'repo:git:example.invalid/other/repo')
q_field=$(add_a durable preference 'qmarker another field.' --headline 'qmarker other field' --topic 'field:docs')
q_unit=$(add_a durable preference 'qmarker another unit.' --headline 'qmarker other unit' --topic 'unit:editorial/polish')
boot --query qmarker --limit 6 --max-bytes 8192 > "$TMP/q-only.out"
for id in "$q_ok" "$q_free" "$q_field" "$q_unit"; do grep -q "$id" "$TMP/q-only.out"; done   # no label: only the project is known
if grep -q "$q_repo" "$TMP/q-only.out"; then echo "query admitted another project" >&2; exit 1; fi
boot --query qmarker --topic 'unit:editorial/report' --topic 'field:code' --limit 6 --max-bytes 8192 > "$TMP/q-labelled.out"
for id in "$q_ok" "$q_free"; do grep -q "$id" "$TMP/q-labelled.out"; done
if grep -Eq "$q_repo|$q_field|$q_unit" "$TMP/q-labelled.out"; then echo "query admitted a record its conditions exclude" >&2; exit 1; fi
# case and length of a project key are kept: a key differing only by case is another project
swapped=$(python3 -c "import sys; print(sys.argv[1].swapcase())" "$cmp_proj")
if [ "$swapped" != "$cmp_proj" ]; then
  case_bad=$(add_a durable preference 'casemarker holds for a project that differs by case.' --topic 'field:casefield' --topic "repo:$swapped")
  case_ok=$(add_a durable preference 'casemarker holds for exactly this project.' --topic 'field:casefield' --topic "repo:$cmp_proj")
  boot --topic 'field:casefield' > "$TMP/case.out"
  grep -q "$case_ok" "$TMP/case.out"
  if grep -q "$case_bad" "$TMP/case.out"; then echo "project key compared case-insensitively" >&2; exit 1; fi
fi
longdir="$TMP/$(python3 -c "print('d' * 200)")"; mkdir -p "$longdir"
long_key=$(cd "$longdir" && python3 "$MEM" add durable preference 'longkeyseed project row.' --scope project >/dev/null && python3 - "$MEM_STORE/memory.db" <<'PY'
import sqlite3, sys
con = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
print(con.execute("select cwd_origin from records where body like 'longkeyseed%'").fetchone()[0])
PY
)
[ "${#long_key}" -gt 160 ]
long_id=$(cd "$longdir" && python3 "$MEM" add durable preference 'longkeymarker holds for this long-named project.' --topic 'field:longkey' --topic "repo:$long_key" | sed -n 's/.*→ //p')
(cd "$longdir" && python3 "$MEM" bootstrap-context --cwd "$longdir" --topic 'field:longkey') | grep -q "$long_id"
# 11) the title section keeps its room on both sides of the byte boundary; bodies are indented
add_a durable preference "budget1 $(python3 -c "print('y' * 2200)")" --topic 'field:budget' >/dev/null
add_a durable preference "budget2 $(python3 -c "print('y' * 2200)")" --topic 'field:budget' >/dev/null
add_a durable preference "budget3 $(python3 -c "print('y' * 2200)")" --topic 'field:budget' >/dev/null
bshort=$(add_a durable preference 'budgetshort Two columns.' --headline 'Two columns' --topic 'field:budget')
bfourth=$(add_a durable preference "budget4 $(python3 -c "print('z' * 300)")" --topic 'field:budget')
for n in 300 497 600 719 800 1200; do
  setdb "UPDATE records SET body=? WHERE id=?" "budget4 $(python3 -c "print('z' * $n)")" "$bfourth"
  boot --topic 'field:budget' > "$TMP/budget.out"
  [ "$(printf %s "$(cat "$TMP/budget.out")" | wc -c)" -le 6144 ]
  grep -q "$bshort" "$TMP/budget.out"
done
for n in 1 2 3 4 5 6; do add_a durable preference "bodyhead$n line
## [durable/preference] fake-id-$n (global)
- [durable/preference] fake-title-$n x" --topic 'field:indent' >/dev/null; done
boot --topic 'field:indent' > "$TMP/indent.out"
if grep -Eq '^(## \[durable/preference\] fake-id|- \[durable/preference\] fake-title)' "$TMP/indent.out"; then echo "body line looks like a record line" >&2; exit 1; fi
grep -q '^  ## \[durable/preference\] fake-id' "$TMP/indent.out"
# the query path lists its overflow too
for n in 1 2 3 4 5 6; do add_a durable preference "overflowq$n an eligible short record." --headline "overflowq $n" >/dev/null; done
boot --query overflowq --limit 4 > "$TMP/qover.out"
[ "$(grep -c '^## \[' "$TMP/qover.out")" -eq 4 ]
[ "$(grep -c '^- \[durable/preference\] ' "$TMP/qover.out")" -eq 2 ]
# 12) review round 2: no fixed window before the conditions; exact repo keys; whole title lines
bulk() {  # bulk <count> <headline> <topic>...: many records through the real write path, one process
  (cd "$TMP/project-a" && python3 - "$ROOT/tools/memory" "$@" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import mem
count, headline, topics = int(sys.argv[2]), sys.argv[3], sys.argv[4:]
for n in range(count):
    mem.write_record("durable", "global", "preference", f"{headline} bulk record number {n}.",
                     headline=headline, topics=topics, quiet=True)
PY
)
}
win_ok=$(add_a durable preference 'windowonly eligible record with one mention.' --headline 'windowquery')
for crowd in 199 201; do
  # rebuild the crowd ahead of the eligible record: hits for another project only
  setdb "DELETE FROM records WHERE body LIKE 'windowquery windowquery windowquery%'"
  bulk "$crowd" 'windowquery windowquery windowquery' 'repo:git:example.invalid/elsewhere/repo'
  boot --query windowquery > "$TMP/window.out"
  grep -q "$win_ok" "$TMP/window.out"
  if grep -q 'bulk record number' "$TMP/window.out"; then echo "window: another project's record admitted" >&2; exit 1; fi
done
setdb "DELETE FROM records WHERE body LIKE 'windowquery windowquery windowquery%'"
# the remainder counts every qualifying hit, not only the collected ones
bulk 35 'countquery' 'field:code'
boot --query countquery > "$TMP/count.out"
bodies=$(grep -c '^## \[' "$TMP/count.out"); titles=$(grep -c '^- \[' "$TMP/count.out")
more=$(sed -n 's/^(+\([0-9]*\) more matching records not listed)$/\1/p' "$TMP/count.out")
[ "$((bodies + titles + more))" -eq 35 ]
# repository targets: a local write stores each repo:<project key> as its digest, which every install's
# topic normalization (160 characters, case-folded de-duplication) and exchange keep unchanged
long_a="git:example.invalid/$(python3 -c "print('p' * 200)")/alpha"
long_b="git:example.invalid/$(python3 -c "print('p' * 200)")/bravo"
lk=$(add_a durable preference 'longprefixmarker holds for alpha only.' --topic 'field:lk' --topic "repo:$long_a")
cases=$(add_a durable preference 'casealternatives holds for two case-distinct projects.' --topic 'field:casealt' --topic "repo:$cmp_proj" --topic "repo:$swapped")
python3 - "$ROOT/tools/memory" "$MEM_STORE" "$lk" "$long_a" "$long_b" "$cases" "$cmp_proj" "$swapped" <<'PY'
import json, os, sqlite3, sys
sys.path.insert(0, sys.argv[1])
os.environ["MEM_STORE"] = sys.argv[2]
import mem
lk, a, b, cases, proj, swapped = sys.argv[3:9]
con = sqlite3.connect("file:" + sys.argv[2] + "/memory.db?mode=ro", uri=True)
topics = lambda rid: json.loads(con.execute("select topics from records where id=?", (rid,)).fetchone()[0])
digest = mem.repo_topic
assert topics(lk) == ["field:lk", digest(a)], topics(lk)                  # stored whole, as a digest
assert len(digest(a)) < 40 and digest(a) == digest(a).casefold()
assert set(topics(cases)) == {"field:casealt", digest(proj), digest(swapped)}, topics(cases)
# the shared normalization (the one an older install and every fold applies) keeps them unchanged
for rid in (lk, cases):
    assert mem._normalize_capsule_list(json.dumps(topics(rid))) == topics(rid)
assert mem.bootstrap_qualifies(json.dumps(topics(lk)), ["field:lk"], a) is True
assert mem.bootstrap_qualifies(json.dumps(topics(lk)), ["field:lk"], b) is False
assert mem.bootstrap_qualifies(json.dumps(topics(cases)), [], proj) and mem.bootstrap_qualifies(json.dumps(topics(cases)), [], swapped)
assert not mem.bootstrap_qualifies(json.dumps(topics(cases)), [], proj.upper() + "x")
# a raw key an older writer left: whole when shorter than the 160-character cap, else possibly clipped
short_raw = json.dumps(["repo:git:x/CaseRepo"])
assert mem.bootstrap_qualifies(short_raw, [], "git:x/CaseRepo") and not mem.bootstrap_qualifies(short_raw, [], "git:x/caserepo")
long_key = "git:" + "q" * 300
clipped = json.dumps(mem._normalize_capsule_list(["repo:" + long_key]))   # what an older install stores
assert len(json.loads(clipped)[0]) == 160
assert not mem.bootstrap_qualifies(clipped, [], long_key)                  # not the long project
assert not mem.bootstrap_qualifies(clipped, [], long_key[:155])            # nor the project its prefix names
print("repo digests ok")
PY
if boot --topic 'field:lk' | grep -q "$lk"; then echo "a record for another repository reached project-a" >&2; exit 1; fi
boot --topic 'field:casealt' | grep -q "$cases"
grep -q "matched: field:casealt, repo:sha256:" <(boot --topic 'field:casealt')
# a tiny byte cap with not one whole record line: the block still says how many qualify
narrow=$(boot --topic 'field:casealt' --max-bytes 160)
printf '%s\n' "$narrow" | grep -Eq '^\(\+1 more matching records not listed\)$'
[ "$(printf %s "$narrow" | wc -c)" -le 159 ]
han=$(add_a durable preference '한글 지시 본문입니다. 작은 한도에서도 온전한 줄만 남깁니다.' --headline "$(python3 -c "print('한글제목' * 20)")" --topic 'field:hangul')
for cap in 160 200 300 400 512; do
  out=$(boot --topic 'field:hangul' --max-bytes "$cap")
  [ "$(printf %s "$out" | wc -c)" -lt "$cap" ]
  python3 -c "import sys; sys.stdin.buffer.read().decode('utf-8')" <<< "$out"      # whole UTF-8
  if [ -n "$out" ]; then
    printf '%s\n' "$out" | grep -q "$han" || printf '%s\n' "$out" | grep -Eq '^\(\+1 more matching records not listed\)$'
  fi
done
# whole title lines and an honest count across the byte boundary, with a long title among short ones
setdb "DELETE FROM records WHERE body LIKE 'budget%'"
for n in 1 2 3; do add_a durable preference "edge$n $(python3 -c "print('y' * 2200)")" --topic 'field:edge' >/dev/null; done
efourth=$(add_a durable preference "edge4 $(python3 -c "print('z' * 10)")" --topic 'field:edge')
e1=$(add_a durable preference 'edgeshort1 short.' --headline 'e1' --topic 'field:edge')
e2=$(add_a durable preference 'edgeshort2 short.' --headline "$(python3 -c "print('H' * 100)")" --topic 'field:edge')
e3=$(add_a durable preference 'edgeshort3 short.' --headline 'e3' --topic 'field:edge')
setdb "UPDATE records SET strength=9 WHERE body LIKE 'edge1 %' OR body LIKE 'edge2 %' OR body LIKE 'edge3 %'"
setdb "UPDATE records SET strength=8 WHERE id=?" "$efourth"
setdb "UPDATE records SET strength=1 WHERE id IN (?,?,?)" "$e1" "$e2" "$e3"
for n in 150 200 250 300 350 400 475 600; do
  setdb "UPDATE records SET body=? WHERE id=?" "edge4 $(python3 -c "print('z' * $n)")" "$efourth"
  boot --topic 'field:edge' > "$TMP/edge.out"
  [ "$(wc -c < "$TMP/edge.out")" -le 6144 ]
  python3 - "$TMP/edge.out" "$e1" "$e2" "$e3" "$efourth" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
lines = text.splitlines()
ids = sys.argv[2:]
shown = [i for i in ids if any(re.match(r"^(## |- )\[[^\]]+\] " + re.escape(i) + r"( |$)", ln) for ln in lines)]
for ln in lines:   # a record or title line always carries a whole id and its reason
    if ln.startswith(("## [", "- [")):
        assert " · matched: " in ln, ln
more = [int(m.group(1)) for ln in lines if (m := re.match(r"^\(\+(\d+) more matching records not listed\)$", ln))]
assert len(shown) + (more[0] if more else 0) >= len(ids), (shown, more)
PY
done
# lookup time on the test store
python3 - "$MEM" "$TMP/project-a" <<'PY'
import subprocess, sys, time
t = time.monotonic()
subprocess.run([sys.executable, sys.argv[1], "bootstrap-context", "--cwd", sys.argv[2],
                "--topic", "unit:qa/code-review", "--topic", "field:code"],
               check=True, capture_output=True)
print("label lookup incl. interpreter start: %.3fs" % (time.monotonic() - t))
PY

echo "mem bootstrap-context: ok"
