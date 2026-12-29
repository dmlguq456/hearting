#!/bin/sh
set -eu
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "${HEARTING_PYTHON:-python3}" "$script_dir/model_config.py" "$@"
