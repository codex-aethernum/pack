#!/usr/bin/env bash
set -euo pipefail
pack_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
applications="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p -- "$applications"
# Escape the Exec value according to the desktop entry specification.
exec_root="${pack_root//\\/\\\\\\\\}"
exec_root="${exec_root//\"/\\\\\"}"
exec_root="${exec_root//\$/\\\\\$}"
exec_root="${exec_root//\`/\\\\\`}"
exec_root="${exec_root//%/%%}"
cat > "$applications/codex-aethernum-steamdeck.desktop" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=Codex Aethernum (Steam Deck)
Comment=Семейная Minecraft-сборка
Exec=/bin/bash "$exec_root/Start-SteamDeck.sh"
Path=$pack_root
Icon=$pack_root/Data/instances/CodexAethernum/minecraft/icon.png
Terminal=false
Categories=Game;
StartupWMClass=Minecraft
EOF
printf '%s\n' 'Ярлык Codex Aethernum (Steam Deck) добавлен в меню приложений.' \
  'В Steam выбери Игры → Добавить стороннюю игру и отметь этот ярлык.' \
  'Для управления выбери шаблон «Клавиатура (WASD) и мышь»; назначения — в ПРОЧИТАЙ.txt.'
