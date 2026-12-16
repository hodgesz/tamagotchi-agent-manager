#!/bin/sh
# Blocking Stop hook for Codex (~/.codex/hooks.json, the same format as Claude Code's): when a turn ends on a question,
# the Busy Beaver server shows Yes / No / Other on the beaver and prints your answer as {"decision":"block","reason":...},
# so the same Codex conversation goes on with it. No answer, no lab or any error prints nothing: the turn ends as usual.
# Each run leaves one line in run/codex_hook.log (the time and the fields Codex sent, no content) to check it fires.
DIR="$(cd "$(dirname "$0")" && pwd)"
IN=$(cat)
printf '%s %s\n' "$(date '+%H:%M:%S')" "$(printf '%s' "$IN" | /usr/bin/python3 -c 'import json,sys; d=json.load(sys.stdin); print(sorted(d.keys()), d.get("hook_event_name"))' 2>/dev/null)" >> "$DIR/../run/codex_hook.log"
printf '%s' "$IN" | exec /usr/bin/python3 "$DIR/beaver_hook.py" codex-stop
