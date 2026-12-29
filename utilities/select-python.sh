#!/bin/sh
# Choose the Python that Hearting's own programs run on. Sourced, never executed:
#
#   . "$root/utilities/select-python.sh"
#   [ -z "$HEARTING_PYTHON_ERROR" ] || { echo "hearting: $HEARTING_PYTHON_ERROR" >&2; exit 1; }
#   exec "$HEARTING_PYTHON" ...
#
# The error is a variable, not this file's exit status: dash ends a `set -e` caller on a
# failing sourced file even before `||`.
#
# This is the one place that decides. Hearting needs Python 3.11 or newer, but the first
# python3 on PATH can be older: macOS's own /usr/bin/python3 in an ssh command or an app
# opened from the desktop, or an activated older environment. PATH's python3 is used
# whenever it is new enough, and HEARTING_PYTHON is then just `python3`. Otherwise the first
# new enough Python on PATH or in the usual install folders is exported by its full path, so
# the shell scripts below the caller run on it too (`"${HEARTING_PYTHON:-python3}"`).
#
# PATH itself stays as it is: a worker or experiment started from here must still get the
# python3 its own environment names. HEARTING_PYTHON is a result, not a setting; every
# entrance chooses again.

# A versioned name beside it that is the same file tells the version without starting
# Python (a hook runs several times per tool call). An older name first: one shim program
# can stand behind every version's name, and then only running it tells.
_hearting_python_new_enough() {
  for _hearting_minor in 6 7 8 9 10 11 12 13 14 15 16 17 18 19; do
    [ "$1" -ef "${1%/*}/python3.$_hearting_minor" ] 2>/dev/null || continue
    [ "$_hearting_minor" -lt 11 ] || return 0
    break
  done
  "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' </dev/null >/dev/null 2>&1
}

_hearting_select_python() {
  HEARTING_PYTHON=python3
  HEARTING_PYTHON_ERROR=
  _hearting_first=$(command -v python3 || command -v python || true)
  if [ -n "$_hearting_first" ] && _hearting_python_new_enough "$_hearting_first"; then
    case $_hearting_first in
      */python3) ;;
      *) HEARTING_PYTHON=$_hearting_first; export HEARTING_PYTHON ;;
    esac
    return 0
  fi

  # `python3` before the versioned names: it is the one `python3 -m pip install pyyaml` filled.
  _hearting_dirs=$PATH:${HOME:-}/.local/bin:/opt/homebrew/bin:/usr/local/bin
  _hearting_dirs=$_hearting_dirs:/Library/Frameworks/Python.framework/Versions/Current/bin
  _hearting_dirs=$_hearting_dirs:${HOME:-}/.pyenv/shims:${HOME:-}/anaconda3/bin:${HOME:-}/miniconda3/bin
  _hearting_dirs=$_hearting_dirs:${HOME:-}/miniforge3/bin:/opt/anaconda3/bin:/opt/miniconda3/bin:/usr/bin
  for _hearting_name in python3 python python3.11 python3.12 python3.13 python3.14 python3.15 \
      python3.16 python3.17 python3.18 python3.19; do
    _hearting_rest=$_hearting_dirs:
    while [ -n "$_hearting_rest" ]; do
      _hearting_python=${_hearting_rest%%:*}/$_hearting_name
      _hearting_rest=${_hearting_rest#*:}
      case $_hearting_python in /*) ;; *) continue ;; esac
      [ "$_hearting_python" != "$_hearting_first" ] || continue
      [ -f "$_hearting_python" ] && [ -x "$_hearting_python" ] || continue
      if _hearting_python_new_enough "$_hearting_python"; then
        HEARTING_PYTHON=$_hearting_python
        export HEARTING_PYTHON
        return 0
      fi
    done
  done

  if [ -n "$_hearting_first" ]; then
    _hearting_found=$("$_hearting_first" -V 2>&1 </dev/null || true)
    _hearting_found="$_hearting_first is ${_hearting_found%%
*}"
  else
    _hearting_found="no python3 is on PATH"
  fi
  HEARTING_PYTHON_ERROR="Python 3.11 or newer is required, but $_hearting_found. Install Python 3.11 or newer, or add its folder to PATH."
  return 1
}

_hearting_select_python || :
