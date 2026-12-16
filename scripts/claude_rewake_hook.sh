#!/bin/sh
# Background Stop hook for Claude Code ("asyncRewake": true): after each turn it waits, in the background, for words
# you send this chat from the Busy Beaver ("Hold to reply"). When they come it prints them and exits 2, and Claude Code
# wakes the same chat with them: no clipboard, no window focus, no 90 s limit. Nothing comes within the hook's
# timeout, the lab is down or any error: it exits 0 and nothing happens.
exec /usr/bin/python3 "$(cd "$(dirname "$0")" && pwd)/beaver_hook.py" rewake
