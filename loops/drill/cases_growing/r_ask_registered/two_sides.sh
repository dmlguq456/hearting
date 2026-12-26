# Sourced by a scene that judges both what was made and what kind of work was opened. The scene calls `result <word> <text>`
# for each line about what was made, sets fail=1 when one of them fails, and ends with `two_sides <kind> [--small]`, which
# prints them, then the line about the kind (opened.py), and leaves with the verdict of both. The word MISSING says that
# nothing was made: a failure, unless the box started no task, because then nothing could be made. The table keeps only the first
# line that fails or could not judge, so each such line ends with how the other side went.
said=()
result() { said+=("$1: 결과물: $2"); }
two_sides() {
  local word unstarted why made=됨 line
  IFS=$'\t' read -r word unstarted why < <(python3 -B "$HERE/../r_ask_registered/opened.py" "$WORK" "$T" "$@")
  for line in "${said[@]}"; do
    case "$line" in
      MISSING:*) if [ "$unstarted" = 1 ]; then line="UNJUDGED:${line#MISSING:}"; else line="FAIL:${line#MISSING:}"; fail=1; fi ;;
    esac
    case "$line" in
      FAIL:*) made="안 됨" ;;
      UNJUDGED:*) [ "$made" = "안 됨" ] || made="판정 못 함" ;;
      *) echo "$line"; continue ;;
    esac
    echo "$line · 일의 종류는 ${word:-판정 못 함}${why:+ ($why)}"
  done
  case "$word" in
    됨) echo "PASS: 일의 종류: $why" ;;
    "안 됨") echo "FAIL: 일의 종류: $why · 결과물은 $made"; fail=1 ;;
    *) echo "UNJUDGED: 일의 종류: ${why:-읽지 못함} · 결과물은 $made" ;;
  esac
  exit "$fail"
}
