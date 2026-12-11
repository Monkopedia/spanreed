"""The calls the waker and doctor make to agy's server (#140, stage 3)."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, ClassVar

import pytest

from spanreed import agy_api
from spanreed.agy_api import Reply, Server
from tests.unit.test_agy_waker import PORT, FakeServer


class _Handler(BaseHTTPRequestHandler):
    seen: ClassVar[list[tuple[str, dict[str, str], Any]]] = []

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        type(self).seen.append((self.path, dict(self.headers), body))
        if self.path.endswith("/Heartbeat"):
            self._send(200, b'{"lastExtensionHeartbeat": "1"}')
        elif self.path.endswith("/Plain"):
            self._send(404, b"404 page not found")
        else:
            self._send(400, b'{"code": "invalid_argument", "message": "content is required"}')

    def _send(self, status: int, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def http_port() -> Iterator[int]:
    _Handler.seen = []
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


class TestPost:
    def test_a_json_answer_with_connect_headers(self, http_port: int) -> None:
        reply = agy_api.post(http_port, "x/Heartbeat", {"x-codeium-csrf-token": "t"}, {})
        assert reply.status == 200 and reply.body == {"lastExtensionHeartbeat": "1"}
        ((path, headers, body),) = _Handler.seen
        assert path == "/x/Heartbeat" and body == {}
        assert headers["Connect-Protocol-Version"] == "1"
        assert headers["X-Codeium-Csrf-Token"] == "t"

    def test_an_error_status_keeps_its_body(self, http_port: int) -> None:
        reply = agy_api.post(http_port, "x/Send", {}, {"a": 1})
        assert reply.status == 400 and reply.code == "invalid_argument"
        assert reply.message == "content is required"

    def test_a_non_json_body(self, http_port: int) -> None:
        reply = agy_api.post(http_port, "x/Plain", {}, {})
        assert reply.status == 404 and reply.body is None and reply.text == "404 page not found"
        assert reply.code is None and reply.message == "404 page not found"

    def test_no_answer_is_status_0(self) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]  # bound, not listening: refused
            reply = agy_api.post(port, "x/Heartbeat", {}, {})
        assert reply.status == 0 and "no answer" in reply.describe()


class TestProbe:
    def test_agy_1_5_28_passes(self) -> None:
        results = agy_api.probe(Server(PORT, "tok", http=FakeServer()))
        assert results == dict.fromkeys(agy_api.PROBE_CHECKS, "pass")

    def test_a_server_without_token_checks_fails_token_enforced(self) -> None:
        def lax(port: int, path: str, headers: dict[str, str], body: dict[str, Any]) -> Reply:
            return FakeServer()(port, path, {"x-codeium-csrf-token": "any"}, body)

        results = agy_api.probe(Server(PORT, "tok", http=lax))
        assert results["token_enforced"].startswith("expected 401")
        assert results["heartbeat"] == "pass"

    def test_a_renamed_field_is_named(self) -> None:
        fake = FakeServer()

        def renamed(port: int, path: str, headers: dict[str, str], body: dict[str, Any]) -> Reply:
            if body == {"senderId": 0}:
                return Reply(
                    400, {"code": "invalid_argument", "message": "content is required"}, ""
                )
            return fake(port, path, headers, body)

        results = agy_api.probe(Server(PORT, "tok", http=renamed))
        assert "senderId" in results["send_fields"] and "recipient" not in results["send_fields"]

    def test_the_probe_never_sends_content(self) -> None:
        fake = FakeServer()
        agy_api.probe(Server(PORT, "tok", http=fake))
        assert fake.rings() == []


class TestPortsAndStatus:
    def test_find_port_takes_the_one_that_answers(self) -> None:
        assert agy_api.find_port([PORT + 1, PORT], "tok", http=FakeServer()) == (PORT, "")

    def test_find_port_none(self) -> None:
        port, why = agy_api.find_port([PORT + 1], "tok", http=FakeServer())
        assert port is None and why == "no port answered Heartbeat"

    def test_wait_for_port_gives_up_after_its_window(self) -> None:
        now = [0.0]

        def sleep(s: float) -> None:
            now[0] += s

        def none() -> list[int] | None:
            return None

        port, why = agy_api.wait_for_port(
            none, "tok", within_s=2, http=FakeServer(), sleep=sleep, now=lambda: now[0]
        )
        assert port is None and why.startswith("port lookup failed")
        assert now[0] >= 2

    @pytest.mark.parametrize(
        ("body", "want"),
        [
            ({"conversation": {"state": {"runState": "RUN_STATE_IDLE"}}}, "RUN_STATE_IDLE"),
            ({"state": {"runState": "RUN_STATE_RUNNING"}}, "RUN_STATE_RUNNING"),
            ({"conversation": {}}, None),
            ({"conversation": {"state": {"runState": 3}}}, None),
        ],
    )
    def test_run_state(self, body: dict[str, object], want: str | None) -> None:
        assert agy_api.run_state(Reply(200, body, "")) == want

    def test_run_state_of_an_error_is_none(self) -> None:
        assert agy_api.run_state(Reply(500, {"state": {"runState": "RUN_STATE_IDLE"}}, "")) is None
