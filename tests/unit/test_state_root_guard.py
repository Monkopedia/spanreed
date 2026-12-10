"""The suite-wide guard against the live state root (#150).

``no_default_state_root`` in ``tests/conftest.py`` is what keeps ``make check``
off a developer's live bus. These run small test files under it and check that
it fails the ones that fall back to the default root and passes the rest.
"""

from __future__ import annotations

import pytest

pytest_plugins = ["pytester"]

_CONFTEST = "from tests.conftest import no_default_state_root, state_root, store\n"


def _run(pytester: pytest.Pytester, body: str) -> pytest.RunResult:
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile(body)
    pytester.makeini("[pytest]\nasyncio_default_fixture_loop_scope = function\n")
    return pytester.runpytest_inprocess("-p", "no:cacheprovider")


def test_resolving_the_default_root_fails(pytester: pytest.Pytester) -> None:
    result = _run(
        pytester,
        """
        from spanreed.store import default_state_root

        def test_reads_it():
            default_state_root()
        """,
    )
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*fell back to the default state root*"])


def test_a_swallowed_resolution_still_fails(pytester: pytest.Pytester) -> None:
    """The MCP server's log writer resolves the root inside a bare except."""
    result = _run(
        pytester,
        """
        from spanreed import mcp_server

        def test_logs():
            mcp_server._log("probe")
        """,
    )
    result.assert_outcomes(passed=1, errors=1)


def test_a_child_process_writing_the_default_root_fails(pytester: pytest.Pytester) -> None:
    result = _run(
        pytester,
        """
        import subprocess, sys

        def test_child():
            code = "from spanreed.store import StateStore; StateStore()"
            subprocess.run([sys.executable, "-c", code], check=True)
        """,
    )
    result.assert_outcomes(passed=1, errors=1)


def test_the_fixtures_pass(pytester: pytest.Pytester) -> None:
    result = _run(
        pytester,
        """
        import os
        from spanreed.store import default_state_root

        def test_store(store):
            store.list_agents()

        def test_own_root(monkeypatch, state_root):
            monkeypatch.setenv("SPANREED_STATE_ROOT", str(state_root))
            assert default_state_root() == state_root
        """,
    )
    result.assert_outcomes(passed=2)
