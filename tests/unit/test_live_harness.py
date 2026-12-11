"""The parts of the live suite (tests/live/) that run without a model: the key-leak
guard the live workflow runs before uploading logs, and the usage parsers behind
its cost report. Canned inputs only; the keys below are fakes of the right shape."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.live import harness, leak_guard

FAKE_ANTHROPIC = "sk-ant-api03-" + "A" * 40
FAKE_OPENAI = "sk-proj-" + "b" * 40
FAKE_GOOGLE = "AIza" + "C" * 35


class TestLeakGuard:
    def test_clean_files_pass(self, tmp_path: Path) -> None:
        (tmp_path / "log.txt").write_text("task-0123456789abcdefghijklmnop finished\ndisk-full\n")
        assert leak_guard.scan([tmp_path], {}) == []

    @pytest.mark.parametrize(
        ("text", "what"),
        [
            (FAKE_ANTHROPIC, "Anthropic"),
            (FAKE_OPENAI, "OpenAI"),
            ("sk-" + "x" * 48, "OpenAI"),
            (FAKE_GOOGLE, "Google"),
        ],
    )
    def test_key_shapes_are_found_and_not_printed(
        self, tmp_path: Path, text: str, what: str
    ) -> None:
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "pane.txt").write_text(f"line one\nkey={text}\n")
        found = leak_guard.scan([tmp_path], {})
        assert len(found) == 1
        assert "pane.txt:2" in found[0] and what in found[0]
        assert text not in found[0]

    def test_a_key_value_of_any_shape_is_found(self, tmp_path: Path) -> None:
        (tmp_path / "a.log").write_text("token: plainsecretvalue42\n")
        found = leak_guard.scan([tmp_path], {"GEMINI_API_KEY": "plainsecretvalue42"})
        assert found == [f"{tmp_path / 'a.log'}:1: the value of GEMINI_API_KEY"]

    def test_main_exits_1_on_a_find_and_0_on_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for name in leak_guard.KEY_VARS:
            monkeypatch.delenv(name, raising=False)
        clean, dirty = tmp_path / "clean", tmp_path / "dirty"
        clean.mkdir()
        dirty.mkdir()
        (dirty / "x").write_text(FAKE_ANTHROPIC)
        assert leak_guard.main([str(clean), str(tmp_path / "missing")]) == 0
        assert leak_guard.main([str(dirty)]) == 1
        assert FAKE_ANTHROPIC not in capsys.readouterr().out


class TestUsage:
    def test_claude_transcript_counts_each_message_once(self, tmp_path: Path) -> None:
        usage = {
            "input_tokens": 2,
            "cache_creation_input_tokens": 100,
            "cache_read_input_tokens": 1000,
            "output_tokens": 30,
        }
        lines = [
            {"type": "user", "message": {"content": "hi"}},
            # Claude Code writes one entry per content block, repeating the usage.
            {"type": "assistant", "message": {"id": "m1", "model": "claude-x", "usage": usage}},
            {"type": "assistant", "message": {"id": "m1", "model": "claude-x", "usage": usage}},
            {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
            {"type": "assistant", "message": {"id": "m2", "model": "claude-x", "usage": usage}},
        ]
        path = tmp_path / "t.jsonl"
        path.write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n")
        u = harness.claude_usage(path)
        assert (u.calls, u.turns, u.input, u.cache_write, u.cached_input, u.output) == (
            2,
            1,
            4,
            200,
            2000,
            60,
        )
        assert u.models == {"claude-x"}

    def test_codex_log_takes_the_last_cumulative_total(self) -> None:
        def line(total: int, inp: int, cached: int, out: int) -> str:
            return (
                '[codex-worker] thread/tokenUsage/updated {"tokenUsage": {"total": '
                f'{{"totalTokens": {total}, "inputTokens": {inp}, "cachedInputTokens": {cached}, '
                f'"cacheWriteInputTokens": 5, "outputTokens": {out}, "reasoningOutputTokens": 0}}'
            )

        log = "\n".join(
            [line(10, 8, 0, 2), line(30, 25, 20, 5), "[codex-worker] turn for msg-1 ended x"]
        )
        u = harness.codex_usage(log)
        assert (u.calls, u.turns, u.input, u.cached_input, u.cache_write, u.output) == (
            2,
            1,
            5,
            20,
            5,
            5,
        )

    def test_agy_call_reads_the_inferred_fields_and_tolerates_junk(self) -> None:
        def varint(n: int) -> bytes:
            out = b""
            while True:
                b, n = n & 0x7F, n >> 7
                out += bytes([b | (0x80 if n else 0)])
                if not n:
                    return out

        def field(number: int, value: int | bytes) -> bytes:
            if isinstance(value, int):
                return varint(number << 3) + varint(value)
            return varint(number << 3 | 2) + varint(len(value)) + value

        counts = field(2, 2217) + field(3, 190) + field(5, 7198)
        call = field(4, counts) + field(19, b"gemini-test")
        u = harness.agy_call_usage(field(1, call))
        assert u is not None
        assert (u.input, u.cached_input, u.output, u.calls) == (2217, 7198, 190, 1)
        assert u.models == {"gemini-test"}
        assert harness.agy_call_usage(b"\xff\xff") is None


class TestRequireSwitch:
    """``SPANREED_LIVE_REQUIRE=1`` (set by the live workflow) turns a missing
    prerequisite from a skip, which pytest counts as success, into a failure."""

    def test_without_it_a_missing_key_or_cli_skips(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SPANREED_LIVE_REQUIRE", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        with pytest.raises(pytest.skip.Exception, match="GEMINI_API_KEY is not set"):
            harness.require_key("GEMINI_API_KEY")
        with pytest.raises(pytest.skip.Exception, match="not on PATH"):
            harness.require_cli("spanreed-no-such-cli")

    def test_with_it_a_missing_key_or_cli_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SPANREED_LIVE_REQUIRE", "1")
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        with pytest.raises(pytest.fail.Exception, match="GEMINI_API_KEY is not set"):
            harness.require_key("GEMINI_API_KEY")
        with pytest.raises(pytest.fail.Exception, match="SPANREED_LIVE_REQUIRE=1"):
            harness.require_cli("spanreed-no-such-cli")

    def test_a_present_key_passes_either_way(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SPANREED_LIVE_REQUIRE", "1")
        monkeypatch.setenv("GEMINI_API_KEY", "x")
        harness.require_key("GEMINI_API_KEY")
