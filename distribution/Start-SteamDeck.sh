#!/usr/bin/env bash
set -euo pipefail
pack_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
config="$pack_root/Data/instances/CodexAethernum/instance.cfg"
if [[ ! -x "$pack_root/Prism/AppRun" || ! -x "$pack_root/Java/bin/java" || ! -f "$config" ]]; then
  printf '%s\n' 'Распакуй весь архив на внутренний диск, сохранив права выполнения.' >&2
  exit 1
fi
java_path="$pack_root/Java/bin/java"
java_path="${java_path//\\/\\\\}"
java_path="${java_path//\"/\\\"}"
temporary="$(mktemp "${config}.XXXXXX")"
trap 'rm -f -- "$temporary"' EXIT
while IFS= read -r line || [[ -n "$line" ]]; do
  case "$line" in
    JavaPath=*) printf 'JavaPath="%s"\n' "$java_path" ;;
    *) printf '%s\n' "$line" ;;
  esac
done < "$config" > "$temporary"
mv -- "$temporary" "$config"
trap - EXIT
# SteamOS desktop and Gamescope both provide X11. Keep an explicit override for
# launcher diagnostics on a host without a display.
export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"
exec "$pack_root/Prism/AppRun" -d "$pack_root/Data" -l CodexAethernum \
  -a @NICKNAME@ -s @SERVER@ "$@"
