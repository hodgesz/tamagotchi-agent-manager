#!/bin/sh
# Forwards one Claude Code hook event to the local Busy Beaver server, signed (see beaver_hook.py).
# It prints nothing and always exits 0, so it can never block or change a Claude session.
exec /usr/bin/python3 "$(cd "$(dirname "$0")" && pwd)/beaver_hook.py" claude
