#!/bin/sh
set -eu
cd /server
# A missing bind mount must never silently create a replacement empty world.
if [ ! -s /world/world/level.dat ]; then
  printf '%s\n' 'Existing world is unavailable; refusing to create a new world.' >&2
  exit 78
fi
touch .ever-started
rm -f .stop-requested
# Holding both ends keeps the console available without an interactive terminal.
test -p console.fifo || mkfifo -m 600 console.fifo
exec 3<>console.fifo
java -Xms1024m -Xmx4096m -XX:ActiveProcessorCount=4 \
  -Daethernum.revision="$AETHERNUM_REVISION" \
  @libraries/net/neoforged/neoforge/21.1.251/unix_args.txt nogui <&3 &
game_pid=$!
trap 'kill -TERM "$game_pid" 2>/dev/null || :; wait "$game_pid" || :; exit 0' TERM INT
set +e
wait "$game_pid"
result=$?
set -e
if [ "$result" -eq 0 ] && [ -f .stop-requested ]; then
  # Keep the container alive after a requested clean stop, so Docker cannot
  # restart Java while the controller verifies the save and takes its backup.
  trap 'exit 0' TERM INT
  while read -r ignored <&3; do :; done
fi
exit "$result"
