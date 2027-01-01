"""``agy``'s language server, over loopback HTTP: the calls the waker and doctor make.

Undocumented internals of ``agy`` (architecture.md, "What is documented and
what is not"). Every call has a 3 s timeout. The token is sent in a header and
never logged.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from spanreed.protocol import Status

HTTP_TIMEOUT_S = 3.0
LS = "exa.language_server_pb.LanguageServerService"
CONVERSATIONS = "product.v1.ConversationService"
SEND_FIELDS = ("recipient", "content", "senderId", "displayTitle")
PROBE_CHECKS = ("heartbeat", "token_enforced", "send_method", "send_fields", "get_conversation")
RUN_STATES: dict[str, Status] = {
    "RUN_STATE_RUNNING": "working",
    "RUN_STATE_CANCELLING": "working",
    "RUN_STATE_IDLE": "idle",
}


@dataclass(frozen=True)
class Reply:
    """An HTTP answer. ``status`` 0 means no answer (refused, reset, timed out)."""

    status: int
    body: dict[str, object] | None
    """The JSON object answered, or ``None`` if the answer was not one."""
    text: str

    @property
    def code(self) -> str | None:
        code = self.body.get("code") if self.body is not None else None
        return code if isinstance(code, str) else None

    @property
    def message(self) -> str:
        message = self.body.get("message") if self.body is not None else None
        return message if isinstance(message, str) else self.text

    def describe(self) -> str:
        if self.status == 0:
            return f"no answer ({self.text})"
        return f"HTTP {self.status} {self.text[:200]}"

    def kind(self) -> str:
        """What sort of answer this is, the same for every failure of one sort: the
        status and Connect code, or the transport error. Not the message, which
        carries a per-request error id."""
        if self.status == 0:
            return f"no answer ({self.text})"
        return f"HTTP {self.status} {self.code}"


PostFn = Callable[[int, str, dict[str, str], dict[str, Any]], Reply]


def post(port: int, path: str, headers: dict[str, str], body: dict[str, Any]) -> Reply:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/{path}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            **headers,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            raw = resp.read().decode(errors="replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        status = exc.code
    except (OSError, ValueError) as exc:
        return Reply(0, None, type(exc).__name__)
    try:
        parsed: object = json.loads(raw) if raw.strip() else None
    except ValueError:
        parsed = None
    answer = cast("dict[str, object]", parsed) if isinstance(parsed, dict) else None
    return Reply(status, answer, raw.strip())


class Server:
    """One ``agy`` server: its HTTP port and the session's token."""

    def __init__(self, port: int, token: str, *, http: PostFn = post) -> None:
        self.port = port
        self._token = token
        self._post = http

    def heartbeat(self, *, with_token: bool = True) -> Reply:
        headers = {"x-codeium-csrf-token": self._token} if with_token else {}
        return self._post(self.port, f"{LS}/Heartbeat", headers, {})

    def send_agent_message(self, body: dict[str, Any]) -> Reply:
        return self._post(
            self.port, f"{LS}/SendAgentMessage", {"x-codeium-csrf-token": self._token}, body
        )

    def get_conversation(self, conversation_id: str) -> Reply:
        return self._post(
            self.port,
            f"{CONVERSATIONS}/GetConversation",
            {"x-antigravity-csrf-token": self._token},
            {"conversationId": conversation_id},
        )

    def ring(self, conversation_id: str, agent_id: str, doorbell: str) -> Reply:
        return self.send_agent_message(
            {
                "recipient": conversation_id,
                "content": doorbell,
                "senderId": "spanreed",
                "displayTitle": f"spanreed: mail for {agent_id}",
            }
        )


def run_state(reply: Reply) -> str | None:
    """``RUN_STATE_*`` from a GetConversation answer, or ``None`` if it has none."""
    if reply.status != 200 or reply.body is None:
        return None
    body = reply.body
    for holder in (body, body.get("conversation")):
        if isinstance(holder, dict):
            state = cast("dict[str, object]", holder).get("state")
            if isinstance(state, dict):
                value = cast("dict[str, object]", state).get("runState")
                if isinstance(value, str):
                    return value
    return None


def heartbeat_ok(reply: Reply) -> bool:
    return reply.status == 200 and reply.body is not None and "lastExtensionHeartbeat" in reply.body


def find_port(
    ports: list[int],
    token: str,
    *,
    http: PostFn = post,
) -> tuple[int | None, str]:
    """The one port that answers Heartbeat with our token: ``(port, "")``, or
    ``(None, reason)``. More than one is refused, never guessed."""
    good = [p for p in ports if heartbeat_ok(Server(p, token, http=http).heartbeat())]
    if len(good) == 1:
        return good[0], ""
    if not good:
        return None, "no port answered Heartbeat"
    return None, f"more than one port answered Heartbeat ({good}); not guessing"


def probe(server: Server) -> dict[str, str]:
    """The behavioural probe (architecture.md, "Version policy"). Each check is
    ``pass`` or the reason it failed. Matches status, Connect code and field
    name, never a whole message, which carries a per-request error id."""
    results: dict[str, str] = {}

    r = server.heartbeat()
    results["heartbeat"] = (
        "pass"
        if heartbeat_ok(r)
        else f"expected 200 with lastExtensionHeartbeat, got {r.describe()}"
    )

    r = server.heartbeat(with_token=False)
    results["token_enforced"] = (
        "pass"
        if r.status == 401 and r.code == "unauthenticated"
        else f"expected 401 unauthenticated without a token, got {r.describe()}"
    )

    r = server.send_agent_message({})
    results["send_method"] = (
        "pass"
        if r.status == 400 and r.code == "invalid_argument" and "content is required" in r.message
        else f"expected 400 invalid_argument 'content is required', got {r.describe()}"
    )

    failures: list[str] = []
    for name in SEND_FIELDS:
        r = server.send_agent_message({name: 0})
        if not (r.status == 400 and f"string field {name}" in r.message):
            failures.append(f"{name}: {r.describe()}")
    results["send_fields"] = (
        "pass" if not failures else "expected 400 naming each field; " + "; ".join(failures)
    )

    r = server.get_conversation(str(uuid.uuid4()))
    results["get_conversation"] = (
        "pass"
        if r.status == 404 and r.code == "not_found"
        else f"expected 404 not_found, got {r.describe()}"
    )
    return results


def wait_for_port(
    list_ports: Callable[[], list[int] | None],
    token: str,
    *,
    within_s: float = 15.0,
    http: PostFn = post,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
) -> tuple[int | None, str]:
    """Look for the HTTP port for up to ``within_s``: ``agy`` may not be listening yet."""
    deadline = now() + within_s
    reason = "no port answered Heartbeat"
    while True:
        ports = list_ports()
        if ports is None:
            reason = "port lookup failed: the listening sockets could not be read"
        else:
            port, reason = find_port(ports, token, http=http)
            if port is not None or reason.startswith("more than one"):
                return port, reason
        if now() >= deadline:
            return None, reason
        sleep(0.5)
