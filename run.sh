#!/usr/bin/env bash
set -euo pipefail
app_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source_dir="${CONTROL_ROOM_MYCELIUM_SOURCE:-}"
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
    case "${args[i]}" in
        --mycelium-source=*) source_dir="${args[i]#*=}" ;;
        --mycelium-source) source_dir="${args[i+1]:-}" ;;
    esac
done
if [[ -z "$source_dir" ]]; then
    for candidate in "$app_dir/dependencies/mycelium" "$app_dir/../Mycelium" "$HOME/Ninereeds/Mycelium"; do
        if [[ -f "$candidate/mycelium/store.py" ]]; then
            source_dir="$(cd -- "$candidate" && pwd)"
            break
        fi
    done
fi
if [[ -z "$source_dir" ]]; then
    echo 'Set CONTROL_ROOM_MYCELIUM_SOURCE to a checkout containing mycelium/store.py.' >&2
    exit 1
fi
python_bin="${CONTROL_ROOM_PYTHON:-$app_dir/.venv/bin/python}"
if [[ ! -x "$python_bin" && -z "${CONTROL_ROOM_PYTHON:-}" ]]; then
    python_bin="$source_dir/.venv/bin/python"
fi
if [[ ! -x "$python_bin" ]]; then
    python_bin="$(command -v "${CONTROL_ROOM_PYTHON:-python3}")"
fi
export CONTROL_ROOM_MYCELIUM_SOURCE="$source_dir"
exec "$python_bin" -B "$app_dir/personal/host.py" "$@"
