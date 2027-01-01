"""``spanreed agy --doctor`` (#140, stage 3): each check by name, pass or fail.

The throwaway-server path needs a real ``agy`` and is run by hand (findings.md,
Test 17). Everything else is exercised here, the platform checks for real on
this machine.
"""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest

from spanreed import __version__, agy_doctor, agy_platform, cli
from spanreed.agy_doctor import Report
from spanreed.agy_launcher import VersionCheck, prepare
from spanreed.store import StateStore
from tests.unit.test_agy_waker import CONV, PORT, FakeServer

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Linux readers")


def _fake_agy(tmp_path: Path, plugins: object) -> str:
    script = tmp_path / "agy"
    script.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(plugins)}\nEOF\n")
    script.chmod(0o755)
    return str(script)


class TestPlugin:
    def test_installed_and_enabled(self, tmp_path: Path) -> None:
        agy = _fake_agy(
            tmp_path, [{"name": "spanreed-agy", "enabled": True, "version": __version__}]
        )
        check = agy_doctor.check_plugin(agy)
        assert check.ok and not check.warn
        assert check.meaning == f"spanreed-agy {__version__} installed and enabled"

    @pytest.mark.parametrize(
        ("installed", "says"),
        [
            ("0.4.9", "spanreed-agy 0.4.9 is older than spanreed-bus 0.10.0"),
            ("0.9.0", "spanreed-agy 0.9.0 is older than"),  # numbers, not text
            ("0.11.0", "spanreed-agy 0.11.0 is newer than spanreed-bus 0.10.0"),
            ("banana", "version ('banana') cannot be compared with spanreed-bus 0.10.0"),
            (7, "version (7) cannot be compared"),
            (None, "lists no version"),
        ],
    )
    def test_another_version_warns_with_the_fix_and_does_not_fail(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: object, says: str
    ) -> None:
        monkeypatch.setattr(agy_doctor, "__version__", "0.10.0")
        entry = {"name": "spanreed-agy", "enabled": True, "version": installed}
        if installed is None:
            del entry["version"]
        out = io.StringIO()
        report = Report(out)
        report.add(agy_doctor.check_plugin(_fake_agy(tmp_path, [entry])))
        assert report.ok and out.getvalue().startswith("[WARN] plugin: ")
        assert says in out.getvalue()
        assert (
            "run this from the folder that holds your `spanreed` clone (not inside it): "
            "`git -C spanreed fetch --tags && git -C spanreed checkout v0.10.0 && "
            "agy plugin install spanreed/plugins/spanreed-agy`"
        ) in out.getvalue()

    def test_a_package_that_is_not_a_release_warns(self) -> None:
        check = agy_doctor.plugin_version_check("0.5.0", "0.0.0+unknown")
        assert check.warn and "0.0.0+unknown, not a release" in check.meaning
        assert "checkout" not in check.meaning  # there is no such tag to check out
        assert (
            "Run this from the folder that holds your `spanreed` clone (not inside it): "
            "`agy plugin install spanreed/plugins/spanreed-agy`"
        ) in check.meaning

    def test_the_fix_is_the_readmes_commands(self) -> None:
        readme = (Path(__file__).parents[2] / "README.md").read_text()
        assert agy_doctor.PLUGIN_INSTALL in readme.splitlines()
        assert agy_doctor.PLUGIN_CHECKOUT.format(version="X.Y.Z") in readme

    def test_disabled(self, tmp_path: Path) -> None:
        agy = _fake_agy(tmp_path, [{"name": "spanreed-agy", "enabled": False}])
        check = agy_doctor.check_plugin(agy)
        assert not check.ok and "agy plugin enable spanreed-agy" in check.meaning

    def test_missing(self, tmp_path: Path) -> None:
        check = agy_doctor.check_plugin(_fake_agy(tmp_path, [{"name": "other"}, 3]))
        assert not check.ok and "not installed" in check.meaning

    def test_not_json(self, tmp_path: Path) -> None:
        check = agy_doctor.check_plugin(_fake_agy(tmp_path, "nope") + "")
        assert not check.ok


@linux_only
def test_platform_checks_pass_here() -> None:
    import time

    for check in (
        agy_doctor.check_lock_table(),
        agy_doctor.check_liveness(),
        agy_doctor.check_hook_start(time.monotonic()),
        agy_doctor.check_stat(),
    ):
        assert check.ok, check


def test_a_lock_reader_that_sees_nothing_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def saw_nothing(_d: Path) -> str:
        return "it saw nothing"

    monkeypatch.setattr(agy_platform, "lock_table_selftest", saw_nothing)
    check = agy_doctor.check_lock_table()
    assert not check.ok and check.output == "it saw nothing"
    assert "lock_table: unavailable" in check.meaning


def test_an_unreadable_start_time_fails_hook_start(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(_pid: int) -> None:
        return None

    monkeypatch.setattr(agy_platform, "process_age", unreadable)
    check = agy_doctor.check_hook_start(0.0)
    assert not check.ok and "2.5 s" in check.meaning


def test_no_stat_form_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agy_platform, "stat_form", lambda: None)
    assert not agy_doctor.check_stat().ok


def test_a_report_prints_each_check_and_its_output() -> None:
    out = io.StringIO()
    report = Report(out)
    report.add(agy_doctor.Check("a", True, "fine", "hidden"))
    report.add(agy_doctor.Check("w", False, "untested", "x", warn=True))
    assert report.ok
    report.add(agy_doctor.Check("b", False, "broken", "why"))
    assert out.getvalue() == (
        "[pass] a: fine\n[WARN] w: untested\n         x\n[FAIL] b: broken\n         why\n"
    )
    assert not report.ok


@pytest.fixture
def session(store: StateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    def version(_path: str) -> VersionCheck:
        return VersionCheck("1.5.28", True, None)

    def which(_name: str) -> str:
        return "/opt/bin/agy"

    pid = os.getpid()
    prepare(
        store,
        name="lab",
        agy_args=[],
        cwd=tmp_path,
        environ={},
        pid=pid,
        which=which,
        version_check=version,
    )
    with store.agy.lock(pid, timeout=1):
        record = store.agy.read(pid)
        assert record is not None
        record.port = PORT
        record.conversation_id = CONV
        store.agy.write(record)

    def ports(_p: int, timeout: float) -> list[int]:
        return [PORT, PORT + 1]

    monkeypatch.setattr(agy_platform, "listen_ports", ports)
    return pid


def test_doctor_pid_probes_the_running_session(
    store: StateStore, session: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def held(_p: int, timeout: float) -> set[str]:
        return {CONV}

    monkeypatch.setattr(agy_platform, "presence_locks_held", held)
    out = io.StringIO()
    report = Report(out)
    agy_doctor.running_session(report, store.agy, session, http=FakeServer())
    assert report.ok, out.getvalue()
    names = [c.name for c in report.checks]
    assert names[:3] == ["liveness", "ports", "probe heartbeat"] and names[-1] == "lock_table"
    token = store.agy.read_token(session)
    assert token and token not in out.getvalue()


def test_doctor_pid_flags_a_conversation_agy_no_longer_holds(
    store: StateStore, session: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def none_held(_p: int, timeout: float) -> set[str]:
        return set()

    monkeypatch.setattr(agy_platform, "presence_locks_held", none_held)
    report = Report(io.StringIO())
    agy_doctor.running_session(report, store.agy, session, http=FakeServer())
    assert [c.name for c in report.checks if not c.ok] == ["lock_table"]


def test_doctor_pid_without_a_session(store: StateStore) -> None:
    report = Report(io.StringIO())
    agy_doctor.running_session(report, store.agy, 2**22 + 3)
    assert not report.ok and report.checks[0].name == "session"


def test_an_untested_version_warns_and_does_not_fail(
    store: StateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def untested(_path: str) -> VersionCheck:
        return VersionCheck(
            "9.9.9", False, "agy 9.9.9 is not a version spanreed was tested against"
        )

    agy = _fake_agy(tmp_path, [{"name": "spanreed-agy", "enabled": True, "version": "1"}])

    def passing() -> agy_doctor.Check:
        return agy_doctor.Check("platform", True, "ok")

    def hook_start(_started: float) -> agy_doctor.Check:
        return agy_doctor.Check("hook_start", True, "ok")

    def no_server(_report: Report, _agy: str) -> None:
        return None

    def found(_name: str) -> str:
        return agy

    monkeypatch.setattr(agy_doctor, "check_version", untested)
    for name in ("check_lock_table", "check_liveness", "check_stat"):
        monkeypatch.setattr(agy_doctor, name, passing)
    monkeypatch.setattr(agy_doctor, "check_hook_start", hook_start)
    monkeypatch.setattr(agy_doctor, "throwaway_server", no_server)
    out = io.StringIO()
    assert agy_doctor.run(pid=None, agy_dir=store.agy, out=out, which=found) == 0
    assert "[WARN] version: agy 9.9.9 is not a version" in out.getvalue()
    assert "all checks passed" in out.getvalue()


def test_doctor_without_agy_still_runs_the_platform_checks(store: StateStore) -> None:
    out = io.StringIO()
    assert agy_doctor.run(pid=None, agy_dir=store.agy, out=out, which=lambda _n: None) == 1
    text = out.getvalue()
    assert "[FAIL] agy: agy is not on PATH" in text
    for name in ("lock_table", "liveness", "hook_start", "stat"):
        assert f"] {name}:" in text
    assert "some checks FAILED" in text


def test_cli_doctor_wiring(state_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPANREED_STATE_ROOT", str(state_root))
    seen: list[int | None] = []

    def fake_run(*, pid: int | None, agy_dir: object) -> int:
        seen.append(pid)
        return 0

    monkeypatch.setattr(agy_doctor, "run", fake_run)
    assert cli.main(["agy", "--doctor"]) == 0
    assert cli.main(["agy", "--doctor", "--pid", "12"]) == 0
    assert seen == [None, 12]
    assert cli.main(["agy", "--pid", "12"]) == 2


@linux_only
def test_liveness_check_does_not_need_waitid(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS's Python has no ``os.waitid``; the first macOS run crashed on it
    (findings.md, Test 21). The check waits for the zombie by polling instead."""
    monkeypatch.delattr(os, "waitid", raising=False)
    check = agy_doctor.check_liveness()
    assert check.ok, check


def test_a_crashing_check_fails_by_name_and_the_rest_still_run(
    store: StateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash() -> agy_doctor.Check:
        raise AttributeError("module 'os' has no attribute 'waitid'")

    def passing() -> agy_doctor.Check:
        return agy_doctor.Check("platform", True, "ok")

    def server_crash(_report: Report, _agy: str) -> None:
        raise OSError("lsof exploded")

    monkeypatch.setattr(agy_doctor, "check_liveness", crash)
    for name in ("check_lock_table", "check_stat"):
        monkeypatch.setattr(agy_doctor, name, passing)
    monkeypatch.setattr(agy_doctor, "throwaway_server", server_crash)
    out = io.StringIO()
    code = agy_doctor.run(pid=None, agy_dir=store.agy, out=out, which=lambda _n: "/opt/agy")
    text = out.getvalue()
    assert code == 1
    assert "[FAIL] liveness: the check crashed on this platform" in text
    assert "AttributeError: module 'os' has no attribute 'waitid'" in text
    assert "] hook_start:" in text and "] platform:" in text, "later checks still ran"
    assert "[FAIL] ports: the check crashed on this platform" in text
    assert "Traceback" not in text
