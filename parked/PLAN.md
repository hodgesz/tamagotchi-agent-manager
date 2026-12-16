# Busy Beaver — Plan

## Confirmed Devin API (v3), from docs.devin.ai/llms.txt

Base URL `https://api.devin.ai`. Auth `Authorization: Bearer cog_...`
(service-user API key or PAT; tokens start with `cog_`). Org-scoped paths
need `DEVIN_ORG_ID` (`org-...`, found in Settings > Devin API).

| Need | Endpoint | Notes |
|---|---|---|
| List sessions | `GET /v3/organizations/{org}/sessions` | Paginated: `items`, `end_cursor`, `has_next_page`. Query filters: `first` (max 200, default 100), `after`, `tags`, `session_ids`, `updated_after`, `is_archived`, ... |
| Get session | `GET /v3/organizations/{org}/sessions/{devin_id}` | `devin_id` = session id with `devin-` prefix |
| Session messages | `GET .../sessions/{devin_id}/messages?first=&after=` | Chronological, paginated. Item: `{event_id, source: "devin"|"user", message, created_at, origin, username}`. Devin's latest message = last item with `source=="devin"` — confirmed available |
| Send message | `POST .../sessions/{devin_id}/messages` body `{"message": "..."}` | Returns SessionResponse. Requires `ManageOrgSessions` |
| Session tags | `GET/POST/PUT .../sessions/{devin_id}/tags` | Exists if we ever want the backend to tag sessions itself |

Permissions: list/get/messages need `ViewOrgSessions`; send needs
`ManageOrgSessions` — the standard **Member** service-user role covers both.

`SessionResponse` fields used: `session_id`, `url`, `title`, `status`
(`new|claimed|running|exit|error|suspended|resuming`), `status_detail`
(`working|waiting_for_user|waiting_for_approval|finished|inactivity|
user_request|usage_limit_exceeded|out_of_credits|out_of_quota|
no_quota_allocation|payment_declined|org_usage_limit_exceeded|
user_usage_limit_exceeded|total_session_limit_exceeded|contract_expired|
error`), `tags`, `pull_requests[{pr_url, pr_state}]`, `created_at`,
`updated_at`.

## Status mapping (brief → API)

- **working**  = `status` in (new, claimed, running, resuming) + `status_detail` working or null
- **waiting**  = `status` running + `status_detail` in (waiting_for_user, waiting_for_approval)
- **finished** = `status_detail` finished, or `status` exit
- **error**    = `status` suspended or error; keep `status_detail` as the reason

## Differences / decisions vs the brief

1. `docs/preview.html` defines the behavior and visual design.
2. The list endpoint's OpenAPI renders its filter object as a single `qs`
   query param; the wire format is ambiguous from docs. Plan: fetch pages and
   **filter client-side** (tag `beaver`, running) — we only track ≤4 sessions.
   Verify param format live before relying on server-side filters.
3. The session building this project can't be identified via the API →
   `DEVIN_EXCLUDE_SESSION_IDS` env var (comma-separated session ids) to
   exclude it manually.
4. Providers (behind small interfaces, keys from `.env`): **OpenAI for all
   three** — LLM `gpt-6-luna` with `reasoning_effort=none`
   (nicknames, question condensing, utterance classification), STT `gpt-4o-mini-transcribe`, TTS `gpt-4o-mini-tts` —
   one key total, ~1s STT and ~1s TTS, inside the 2s budget. The interfaces allow
   other speech providers if latency demands.
5. `pull_requests[]` has `pr_url` but no bare number — parse the trailing
   `/pull/N` from the URL for "PR #N" announcements.
6. `waits.jsonl` lives in `backend/` and is gitignored.
7. Two dev affordances beyond the brief: `BEAVER_MOCK_DEVIN=1` runs a
   simulated 3-session Devin (mirrors the preview demo) so the backend is
   runnable with zero keys — including a heuristic LLM fallback when
   `OPENAI_API_KEY` is absent; `OPEN_BROWSER=0` disables the eyes-mode
   browser open for headless testing.
8. A waiting session keeps its wait clock even after we send an answer
   until the API reflects the change; if Devin's latest message id changes
   while still `waiting_*`, it's treated as a fresh question (fresh clock,
   re-asked) — this is how follow-up questions surface.

## Keys needed in `.env` (gitignored)

- `DEVIN_API_KEY` — service-user key, Member role
- `DEVIN_ORG_ID` — `org-...`
- `OPENAI_API_KEY` — LLM now; STT+TTS in milestone 2
- `BEAVER_SECRET` — shared secret for client WS/HTTP auth (any string)
- `DEVIN_EXCLUDE_SESSION_IDS` — optional, ids never to track

## Milestones

1. Backend, no audio: poll 3s, track ≤4 `beaver`-tagged running sessions
   (fallback: most recent running), nickname+tag via LLM, waiting detection +
   condensed question + voice/eyes mode, wait clocks → `waits.jsonl`, mood +
   stages, focus/skip/go-back/roll-call rules, utterance classifier,
   command-line stdin to type utterances, prints every state change.
2. Browser client on the shared WS+HTTP protocol, full voice loop.
3. CoreS3-SE firmware (PlatformIO, M5Unified), pixel beaver from preview.html.
4. Hardening: reconnects, spoken API errors, fast-stage demo flag, README.
