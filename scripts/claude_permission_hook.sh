#!/bin/sh
# Blocking PermissionRequest hook for Claude Code: asks the Busy Beaver server and prints its answer, but only an answer
# the lab signed with the shared secret (see beaver_hook.py). No answer, no lab, a forged answer or any error prints
# nothing, so Claude Code shows its normal permission dialog.
exec /usr/bin/python3 "$(cd "$(dirname "$0")" && pwd)/beaver_hook.py" permission
