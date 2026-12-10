#!/usr/bin/env bash
set -euo pipefail
pack_root="${AETHERNUM_ROOT:-$HOME/Games/CodexAethernum}"
launcher="$pack_root/downloads/squashfs-root/AppRun"
profile="$pack_root/runtime/prism-linux"
export QT_QPA_PLATFORM=wayland
export QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1
command=("$launcher" -d "$profile" -l CodexAethernum)
[[ -z "${AETHERNUM_NICKNAME:-}" ]] || command+=(-a "$AETHERNUM_NICKNAME")
[[ -z "${AETHERNUM_SERVER:-}" ]] || command+=(-s "$AETHERNUM_SERVER")
if [[ ! -x "$launcher" || ! -f "$profile/instances/CodexAethernum/instance.cfg" ]]; then
  printf '%s\n' 'The local Aethernum client must be installed before launch.' >&2
  exit 1
fi
# This host keeps its existing Xwayland socket under X0_. Alias it only for
# this launcher and its game process; the shared desktop socket stays intact.
if [[ ! -S /tmp/.X11-unix/X0 && -S /tmp/.X11-unix/X0_ ]]; then
  exec bwrap --bind / / --dev-bind /dev /dev --tmpfs /tmp/.X11-unix \
    --ro-bind /tmp/.X11-unix/X0_ /tmp/.X11-unix/X0 -- "${command[@]}"
fi
exec "${command[@]}"
