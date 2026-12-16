# Busy Beaver V1 plan

Hold the beaver, say what you want to eat, and Devin's DevinDash Bot builds the DoorDash cart. The beaver speaks the questions and the total, and the order goes in only after you hold the on-screen confirm target.

## Prototype 1

A dry-run voice order in the browser on the Mac. It covers milestones 0 to 2.

1. Hold the beaver and say "a burrito from somewhere nearby". The caption shows what was heard.
2. The beaver speaks DevinDash's questions, in at most two sentences and three options. You answer by voice. A tap repeats the last thing it said.
3. When there's a cart, the confirm screen shows the item count and total in large type, and the beaver says them out loud.
4. Holding the confirm target for 1.5 s logs `CONFIRM ORDER <total>` as a dry run. Nothing is sent to Devin. Cancel discards the cart.

**Done when:**
- The flow reaches a logged confirm, first from the command line (M1), then by voice in the browser (M2).
- Every money rule has been exercised: cancel by voice and by button, repeat, refusal over $40, an expired 60-second window, a changed total, a duplicate confirm.
- `orders.jsonl` holds every message sent to Devin, every parsed cart and every confirm.

**Saved for later:**
- The device (M3).
- Real orders, "where is my order", the celebration and the README (M4).

## Repo inventory

| Kept | Parked in `parked/` |
|---|---|
| `backend/devin.py`, the v3 client. M0 added `create_session`, `origin` and `parent_session_id`. | `core.py`: the multi-session focus queue, wait clocks and nicknames |
| `backend/server.py`: WebSocket with a shared-secret check. To be rewritten for V1 in M1/M2. | `mock_devin.py`: the 3-session simulator |
| `backend/config.py`, `backend/llm.py`: the `.env` loader and the OpenAI wrapper. Their old fields get trimmed in M1. | `main.py`: the old command line |
| `protocol/device.json`: still the old shape. Rewritten in M1. | `PLAN.md`: the old concept's plan and API notes |
| `docs/preview.html`: the beaver art reference for M3 | |

New in M0:
- `backend/transport.py`, `DevinTransport` with `send(text)` and `replies()`.
- `backend/spike.py`, the test program.
- `backend/tests/`.
- [Synthetic DevinDash chat](docs/devindash-transcript.md) for the total check and latency benchmark.

## Milestone 0 result: the transport works

**Route tried first: the Bot's own chat session, through documented v3 session endpoints.** It passed, so routes 1 to 3, Slack and iMessage were not needed.

- The DevinDash Bot's chat is an ordinary v3 session in the organization (origin `webapp`, title "DevinDash"). Your personal access token can list it, read it and post to it. The work the Bot spins off runs in child sessions whose `parent_session_id` is the Bot's session.
- **Three-turn text test.** A ping, a capabilities question and a final acknowledgement each got a reply in 4 to 6 seconds. The program read each reply within 1.2 seconds of posting, well inside the 10-second target. The messages also appeared in the web chat. This tested messaging only. Building and discarding carts through the API remained unverified at M0.
- **To run it again** (from `backend/`, with `DEVIN_API_KEY` and `DEVIN_ORG_ID` in `backend/.env`):
  ```
  .venv/bin/python spike.py sessions                 # find the "DevinDash" session (no parent)
  .venv/bin/python spike.py chat --session <id>      # type a line, see replies with latency; /quit
  ```

## Milestone 1 result: the relay works on replays (live run pending the Bot rule)

- **Run it** from `backend/`:
  ```
  .venv/bin/python cli.py --replay tests/fixtures/burrito.json    # replayed conversation, no Devin
  .venv/bin/python cli.py                                          # live, on DEVIN_BOT_SESSION_ID (dry run)
  ```
  Type what you'd say. `/tap`, `/hold`, `/cancel` and `/quit` stand in for the screen. In live mode `/hold` and the automatic speech acknowledgement are disabled, so a real confirm only comes from the device's hold.
- **Summarizer:** OpenAI `gpt-6-luna`. In the original test it took 1.6–3.2 s per reply and got the kind and the total right every time.
- **Total check:**
  - The framing asks Devin to end every cart with a line reading exactly `FINAL TOTAL: $<amount>`.
  - The confirm arms only when every such line agrees with the parsed total.
  - This replaced phrase matching, which a newline could bypass.
- **Reviews:** An adversarial review found 11 issues. Eight fixes included tests. A scoped re-check and a second fix round followed. 106 tests pass.
- **Deferred:**
  - To M4, because they only matter for real orders: keeping the checkout lock across a restart, and a rejected checkout that arrives with a replacement cart.
  - To M2: a reply from the previous turn that is first seen during a send can join the new turn.
- **Before the live dry run:** the Bot rule has to be in. Check Settings > General > Instructions > Ordering.

## Findings that shape Milestone 1

1. **The Bot's built-in instructions can allow ordering without asking.** A request like "order my usual" could trigger checkout if it fits the budget and preferences. The proposed standing rule requires the owner's latest message to be exactly `CONFIRM ORDER <total>`, matching the current cart's final total. It applies to every order, including repeats, standing orders and child sessions. Each confirmation works once. Keep the per-order framing message too. **No live cart is built through the relay until this rule is in place.** Until then, M1 runs against synthetic fixtures.
2. **One request gets a fast reply first, then the real one.** A one-line acknowledgement comes within seconds. The real answer comes minutes later: building a cart took 3 to 4 minutes, and discarding it about 2. The Bot also sends each paragraph as a separate message. M1 groups messages, by event id, that arrive after the current request, and the beaver stays in "thinking" until the turn ends.
3. **Turn end.** The Bot session's `status_detail` (`waiting_for_user`) is only a hint. The confirm target stays disabled until a complete cart message has been parsed for this turn.
4. **The Bot session is pinned.** Its id goes in `.env` as `DEVIN_BOT_SESSION_ID`. If the Bot is recycled, the beaver says it lost Devin, any pending approval is dropped, and the new id is pinned again using `spike.py sessions`.
5. **Cart message shape** (see the synthetic chat): an item, a restaurant, a subtotal "including tax and fees, before tip", a suggested tip, and "the total" including the tip. Approval is tied to that cart message's final total including the tip. It is used once, and a later different total cancels it.

## Providers and keys

- Devin: `DEVIN_API_KEY` (your personal access token) and `DEVIN_ORG_ID`, both in `backend/.env`.
- M1 and M2: one small fast LLM, plus speech-to-text and text-to-speech. Defaults are OpenAI (one `OPENAI_API_KEY`). I'll recheck for current low-latency options before M1 and ask before choosing.

## Next

- M1: the relay on the command line, with summaries, the structured record and the money rules.
- M2: the browser voice loop.
- Right after M0: a 20-minute hardware check with the CoreS3-SE over USB-C.
