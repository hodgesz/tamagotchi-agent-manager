# tamagotchi-agent-manager (Busy Beaver fork)

> **Credit:** Built on [Busy Beaver](https://github.com/saharmor/busy-beaver) by **Sahar Mor** (MIT License). All core hardware, desktop, and agent-watcher architecture is Sahar Mor's original work; this fork adds [Antigravity CLI](docs/setup.md#3-connect-your-agents) support (lifecycle hooks, `Stop` replies, `PreToolUse` shell approvals, and daily `AgentDay`/Fed tracking) and tracks upstream updates.

# busy-beaver

Tamagotchi for coding agents.

Busy Beaver is a small screen on your desk, or a small window on your Mac, that keeps an eye on your coding agents.
It shows which Claude Code, Codex and Devin sessions are working, which one needs you and which one just finished,
and says so out loud. You answer a yes/no question with a tap, or hold the screen and speak a reply. A swipe shows
how much of your plans you have used, and DevinDash can order a past DoorDash meal again.

<p align="center">
  <img src="docs/images/lock-screen.png" width="260" alt="The beaver chews a log while two agents work">
  <img src="docs/images/needs-you.png" width="260" alt="The beaver waves when an agent needs you">
  <img src="docs/images/agents.png" width="260" alt="Your agents' chats, each with its project and how long it has run">
</p>

## Set it up with your agent

Plug in the device if you have one and give Claude Code or Codex this prompt:

```text
Set up Busy Beaver from https://github.com/saharmor/busy-beaver on this Mac.
Read README.md and docs/setup.md first, then follow docs/setup.md: flash the firmware to my
M5Stack over USB, install and start the service, and install the hooks for the agents I use.
If I have no device, skip flashing and start the service with ./run.sh desktop.
Ask me before changing anything outside the repo. For my Wi-Fi password and API keys, tell me
what to run and let me type them myself. Never print BEAVER_SECRET or any key.
```

Prefer to do it by hand? Follow [the setup guide](docs/setup.md).

## What you need

**To buy**

- [M5Stack CoreS3 SE](https://www.amazon.com/dp/B0F19Z9H52), the screen
- [M5GO Battery Bottom3](https://shop.m5stack.com/products/m5go-battery-bottom3-for-cores3-only), its battery base

**To install** on a Mac on the same Wi-Fi as the device (2.4 GHz)

- [Python 3.13](https://www.python.org/downloads/), [Node.js 18 or newer](https://nodejs.org/) and
  [PlatformIO](https://platformio.org/install/cli)
- [Claude Code](https://claude.com/claude-code), [Codex](https://developers.openai.com/codex/cli) or both.
  [Devin](https://devin.ai) is optional.

## Try it on your desktop

No device? `./run.sh desktop` puts a small beaver in the corner of your Mac. Click a card to open the chat, or
answer a question right on it. You need only Python 3.13 and Apple's command line tools
([setup](docs/setup.md#desktop-beaver)).

## Without the device

Don't want the hardware but still want to know when an agent finishes? Give Claude Code this prompt. Your Mac will
play one sound when Claude Code finishes a turn and another when it needs you:

```text
Add two hooks to my Claude Code user settings (~/.claude/settings.json).
Keep everything that is already in the file.
- Stop: run afplay /System/Library/Sounds/Glass.aiff
- Notification: run afplay /System/Library/Sounds/Ping.aiff
Then show me the hooks section.
```

## What the device does

- Tap the beaver to see your sessions.
- **Fed** fills as agents use tokens and drains when idle.
- Answer **Yes** or **No**. **Later** sets the question aside.
- Hold **Reply** or a session row and speak. Review the draft, then **Send**, **Redo** or **Delete**.
- Swipe left for **Usage**, and for **DevinDash** once you connect it. Swipe down for sound and volume.

## Safety

Busy Beaver acts on your Mac, so what it can do is limited.

- Only the device's socket is reachable from your network, and only with your secret. Use a Wi-Fi you trust: messages
  are signed, not encrypted.
- A tap on the device or a click on the desktop beaver can approve a permission request and answer a question.
  In away mode approvals are off until you turn them on.
- Starting tasks and real food orders are off until you turn them on.
- If you lose the device, change `BEAVER_SECRET` and the passwords of the Wi-Fi networks it knew.

The details are in [Security](docs/setup.md#7-security).

## License

[MIT](LICENSE). Inter has its [own license](firmware/assets/Inter-LICENSE.txt).
