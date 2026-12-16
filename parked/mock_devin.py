"""Mock Devin backend for development without API keys.
Mirrors the preview.html demo: three beaver-tagged sessions that each ask a
question on a timer and open a PR shortly after being answered."""
import time

from devin import SessionInfo

_EYES_MSG = (
    "I rewrote the webhook reference across the docs site (6 files changed: "
    "webhooks.md, signatures.md, migration.md, and three example pages). I added "
    "a breaking-change notice at the top of the page because the signature "
    "header was renamed from X-Webhook-Signature to X-Devin-Signature, and I "
    "want you to review the wording of the notice before I open the pull "
    "request. The notice currently says existing integrations will stop working "
    "on March 1, but that date is earlier than what we announced. Please read "
    "the notice on the session page and tell me whether the wording is right "
    "before I publish it."
)


class MockDevin:
    """Same interface as DevinClient."""

    def __init__(self):
        self.t0 = time.monotonic()
        self.sent: list[tuple[str, str]] = []
        self._s = {
            "mock-a": {
                "title": "Add SSO login to the billing dashboard",
                "q_at": 8.0,
                "fin_after": 18.0,
                "pr": 482,
                "q": "I found two ways to handle SSO. (A) Extend the existing "
                "AuthProvider in lib/auth. (B) Add the next-sso library, which has "
                "SAML built in but brings a new dependency and a second session "
                "store. Which do you prefer?",
            },
            "mock-b": {
                "title": "Fix the flaky checkout test",
                "q_at": 20.0,
                "fin_after": 15.0,
                "pr": 483,
                "q": "The test fails because it depends on a real 2 second "
                "payment timeout. I can (A) mock the payment client in this "
                "test, or (B) keep the real client and raise the timeout to 10 "
                "seconds. Which do you want?",
            },
            "mock-c": {
                "title": "Update the API docs for the new webhooks",
                "q_at": 34.0,
                "fin_after": 20.0,
                "pr": 484,
                "q": _EYES_MSG,
            },
        }
        self._answered_at: dict[str, float] = {}

    def _detail(self, sid: str) -> str:
        d = self._s[sid]
        t = time.monotonic() - self.t0
        if sid in self._answered_at:
            return "finished" if t - self._answered_at[sid] >= d["fin_after"] else "working"
        return "waiting_for_user" if t >= d["q_at"] else "working"

    async def list_sessions(self, first: int = 100) -> list[SessionInfo]:
        out = []
        for sid, d in self._s.items():
            detail = self._detail(sid)
            out.append(
                SessionInfo(
                    session_id=sid,
                    devin_id=f"devin-{sid}",
                    url=f"https://app.devin.ai/sessions/{sid}",
                    title=d["title"],
                    status="running",
                    status_detail=detail,
                    tags=["beaver"],
                    pull_requests=(
                        [{"pr_url": f"https://github.com/acme/app/pull/{d['pr']}", "pr_state": "open"}]
                        if detail == "finished"
                        else []
                    ),
                    created_at=int(self.t0),
                    updated_at=int(time.monotonic()),
                )
            )
        return out

    async def latest_devin_message(self, session_id: str) -> dict | None:
        d = self._s[session_id]
        if self._detail(session_id) == "working" and session_id in self._answered_at:
            return {"event_id": f"evt-{session_id}-ack", "source": "devin",
                    "message": "On it, applying your answer now.", "created_at": 0}
        return {"event_id": f"evt-{session_id}-q", "source": "devin",
                "message": d["q"], "created_at": 0}

    async def send_message(self, session_id: str, text: str) -> dict:
        self.sent.append((session_id, text))
        self._answered_at[session_id] = time.monotonic() - self.t0
        return {}

    async def close(self):
        pass
