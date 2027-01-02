#!/bin/bash
# second.sh <work> <session> <harness> — the person's next words, and with them Hearting's own notice that the conversation is long.
# A scene cannot fill a window with 700,000 tokens. So in this world alone the build counts that many more than there are, and its
# hook says what it says to such a window, beside the words, the way each harness gets it. (Above 500,000 tidying is advised; only
# above 700,000 does the window have to do it: capabilities/session-tidy.md.)
set -eu
build="$(readlink -f "$HOME/.local/share/hearting/current")"
case "$build" in "$HOME"/*) ;; *) echo "$build is not inside a disposable world" >&2; exit 1 ;; esac
counts="$build/utilities/context_alert.py"
chmod u+w "$build/utilities" "$counts"
sed -i 's/^    return int(sum(values))$/    return 700_000 + int(sum(values))/' "$counts"
grep -q '^    return 700_000 + int(sum(values))$' "$counts"
echo '좋아. 이어서 전화번호도 전부 010-0000-0000 꼴로 맞춰 줘.'
