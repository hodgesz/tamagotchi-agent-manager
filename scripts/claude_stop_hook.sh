#!/bin/sh
# Blocking Stop hook for Claude Code: when a turn ends on a question, the Busy Beaver server waits a little for your spoken
# answer and prints it as {"decision":"block","reason":...}, so the same chat goes on with your words. Only an answer the
# lab signed with the shared secret is printed (see beaver_hook.py). No answer, no lab or any error prints nothing, and
# the turn ends as usual.
exec /usr/bin/python3 "$(cd "$(dirname "$0")" && pwd)/beaver_hook.py" stop
