#!/bin/sh
# Codex `notify` wrapper: tells the Busy Beaver server that a Codex turn finished (signed, see beaver_hook.py), then runs
# the notify command that was configured before it (its words follow ours in config.toml) with the same JSON, so
# whatever already listened keeps working. Codex appends the JSON payload as the last argument.
for last; do :; done
if [ -n "$last" ]; then
  # The background hook's parent can be gone by the time it looks up the terminal. Use Codex's PID.
  parent=$PPID
  (BEAVER_NOTIFY_PARENT="$parent" /usr/bin/python3 "$(cd "$(dirname "$0")" && pwd)/beaver_hook.py" codex "$last" >/dev/null 2>&1 &)
fi
[ $# -gt 1 ] && exec "$@"
exit 0
