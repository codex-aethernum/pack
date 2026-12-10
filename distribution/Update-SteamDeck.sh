#!/usr/bin/env bash
set -euo pipefail
payload="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
pack_root="$(cd -- "$payload/.." && pwd -P)"
java="$pack_root/Java/bin/java"
game="$pack_root/Data/instances/CodexAethernum/minecraft"
if [[ ! -x "$java" || ! -d "$game/mods" || ! -f "$payload/updater.jar" ]]; then
  printf '%s\n' 'Распакуй папку Update-CodexAethernum целиком рядом с папками Java, Data и Prism. Прочитай Update-README.txt.' >&2
  exit 1
fi
printf '%s\n' 'Перед продолжением закрой Minecraft и семейный Prism.'
if ! "$java" -cp "$payload/updater.jar" InstallUpdater "$game" "$payload"; then
  printf '%s\n' 'Подключение не завершено. Прочитай сообщение выше и Update-README.txt. Сохрани старый комплект и личные данные; новый полный архив поверх него не распаковывай.' >&2
  exit 1
fi
printf '%s\n' 'Проверка обновлений подключена. Запускай игру прежним ярлыком.'
