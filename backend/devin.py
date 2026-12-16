"""Devin API v3 client. Endpoints confirmed against docs.devin.ai (see PLAN.md)."""
import json
import logging
from dataclasses import dataclass, field

import httpx

log = logging.getLogger("beaver.devin")

WAITING_DETAILS = {"waiting_for_user", "waiting_for_approval"}

SUSPEND_REASONS = {
    "inactivity": "it went inactive",
    "user_request": "it was suspended",
    "usage_limit_exceeded": "its session ran out of quota",
    "out_of_credits": "its session ran out of credits",
    "out_of_quota": "its session ran out of quota",
    "no_quota_allocation": "its session ran out of quota",
    "payment_declined": "payment was declined",
    "org_usage_limit_exceeded": "its session ran out of quota",
    "user_usage_limit_exceeded": "its session ran out of quota",
    "total_session_limit_exceeded": "it hit the session limit",
    "contract_expired": "the contract expired",
    "error": "it hit an error",
}


# Devin puts an idle session to sleep (or you paused it): nothing is wrong and a reply wakes it (Dec 9: a session
# that went inactive showed as "Hit an error").
AT_REST_REASONS = {"inactivity", "user_request"}


def map_state(status: str, detail: str | None) -> str:
    """Session status/status_detail -> beaver state."""
    if status == "suspended" and detail in AT_REST_REASONS:
        return "finished"
    if status in ("suspended", "error"):
        return "error"
    if detail == "finished" or status == "exit":
        return "finished"
    if detail in WAITING_DETAILS:
        return "waiting"
    return "working"


def human_reason(status: str, detail: str | None) -> str:
    if status == "suspended":
        return SUSPEND_REASONS.get(detail or "", "it was suspended")
    if status == "error":
        return "it hit an error"
    return detail or status


@dataclass
class SessionInfo:
    session_id: str
    devin_id: str
    url: str
    title: str
    status: str
    status_detail: str | None
    tags: list[str]
    pull_requests: list[dict]
    created_at: int
    updated_at: int
    origin: str | None = None
    parent_session_id: str | None = None
    child_session_ids: list[str] = field(default_factory=list)

    @property
    def state(self) -> str:
        return map_state(self.status, self.status_detail)

    @property
    def error_reason(self) -> str:
        return human_reason(self.status, self.status_detail)

    @property
    def pr_number(self) -> str | None:
        if not self.pull_requests:
            return None
        url = self.pull_requests[-1].get("pr_url", "")
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        return f"#{tail}" if tail.isdigit() else None


def _response(r: httpx.Response, action: str) -> dict:
    # Dec 15: Devin can echo session contents in errors. Keep the body and the request path out of exceptions.
    if r.status_code >= 400:
        raise RuntimeError(f"Devin API {r.status_code} {action} failed")
    try:
        return r.json()
    except ValueError:
        raise RuntimeError(f"Devin API {r.status_code} invalid JSON") from None


class DevinClient:
    def __init__(self, base_url: str, api_key: str, org_id: str):
        self._org = org_id
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=15.0,
        )
        self._qs_style: str | None = None  # learned: "flat" or "qs"

    async def close(self):
        await self._http.aclose()

    def _devin_id(self, session_id: str) -> str:
        return session_id if session_id.startswith("devin-") else f"devin-{session_id}"

    async def _get(self, path: str, params: dict | None = None, *, incremental: bool = False) -> dict:
        r = await self._http.get(path, params=params)
        if incremental and r.status_code == 429:
            # Preserve Retry-After and skip the query-encoding probe.
            raise httpx.HTTPStatusError("Devin API 429 rate limited", request=r.request, response=r)
        return _response(r, "read")

    async def list_sessions(self, first: int = 100) -> list[SessionInfo]:
        """Fetch the first page of org sessions. Filters are applied client-side."""
        sessions, _, _ = await self.session_page(first, incremental=False)
        return sessions

    async def session_page(
        self, first: int = 100, after: str | None = None, *, incremental: bool = True,
    ) -> tuple[list[SessionInfo], str | None, bool]:
        """Fetch one org page. Incremental discovery must stop immediately on a 429."""
        path = f"/v3/organizations/{self._org}/sessions"
        want = {"first": first}
        if after:
            want["after"] = after
        if self._qs_style == "qs":
            data = await self._get(path, {"qs": json.dumps(want)}, incremental=incremental)
        elif self._qs_style == "flat":
            data = await self._get(path, want, incremental=incremental)
        else:
            try:
                data = await self._get(path, want, incremental=incremental)
                self._qs_style = "flat"
            except RuntimeError:
                data = await self._get(path, {"qs": json.dumps(want)}, incremental=incremental)
                self._qs_style = "qs"
                log.info("sessions endpoint wants the qs= JSON form")
        sessions = [self._parse(item) for item in data.get("items", [])]
        return sessions, data.get("end_cursor"), bool(data.get("has_next_page"))

    async def create_session(
        self,
        prompt: str,
        title: str | None = None,
        tags: list[str] | None = None,
        max_acu_limit: int | None = None,
    ) -> SessionInfo:
        body: dict[str, str | list[str] | int] = {"prompt": prompt}
        if title is not None:
            body["title"] = title
        if tags is not None:
            body["tags"] = tags
        if max_acu_limit is not None:
            body["max_acu_limit"] = max_acu_limit
        r = await self._http.post(f"/v3/organizations/{self._org}/sessions", json=body)
        return self._parse(_response(r, "create_session"))

    async def get_session(self, session_id: str, *, incremental: bool = False) -> SessionInfo:
        data = await self._get(
            f"/v3/organizations/{self._org}/sessions/{self._devin_id(session_id)}", incremental=incremental,
        )
        return self._parse(data)

    async def message_page(
        self, session_id: str, after: str | None = None, *, incremental: bool = True,
    ) -> tuple[list[dict], str | None, bool]:
        """One chronological page and the cursor for the next incremental read."""
        path = (
            f"/v3/organizations/{self._org}/sessions/"
            f"{self._devin_id(session_id)}/messages"
        )
        params = {"first": 200}
        if after:
            params["after"] = after
        data = await self._get(path, params, incremental=incremental)
        return data.get("items", []), data.get("end_cursor"), bool(data.get("has_next_page"))

    async def list_messages(self, session_id: str, max_pages: int = 5) -> list[dict]:
        """All messages, chronological. Each: {event_id, source, message, created_at}."""
        items, after = [], None
        cursors = set()
        for _ in range(max_pages):
            page, after, has_more = await self.message_page(session_id, after, incremental=False)
            items.extend(page)
            if not has_more:
                break
            if not after or after in cursors:
                raise ValueError("Devin messages cursor did not advance")
            cursors.add(after)
        return items

    async def latest_devin_message(self, session_id: str) -> dict | None:
        for msg in reversed(await self.list_messages(session_id, max_pages=2)):
            if msg.get("source") == "devin":
                return msg
        return None

    async def send_message(self, session_id: str, text: str) -> dict:
        path = (
            f"/v3/organizations/{self._org}/sessions/"
            f"{self._devin_id(session_id)}/messages"
        )
        r = await self._http.post(path, json={"message": text})
        return _response(r, "send_message")

    def _parse(self, d: dict) -> SessionInfo:
        sid = d["session_id"]
        return SessionInfo(
            session_id=sid,
            devin_id=self._devin_id(sid),
            url=d.get("url", ""),
            title=d.get("title") or "(untitled session)",
            status=d.get("status", ""),
            status_detail=d.get("status_detail"),
            tags=d.get("tags") or [],
            pull_requests=d.get("pull_requests") or [],
            created_at=d.get("created_at", 0),
            updated_at=d.get("updated_at", 0),
            origin=d.get("origin"),
            parent_session_id=d.get("parent_session_id"),
            child_session_ids=d.get("child_session_ids") or [],
        )
