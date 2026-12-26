"""Tests for installing declared Paseo plugins and reporting their updates.

The paseo CLI is faked at the subprocess boundary with the JSON shapes the real
CLI (0.22) prints, so no daemon is needed.
"""

# Test names document each case.
# pylint: disable=missing-function-docstring

import json
import types

import pytest

from manage import paseo


def _which(name):
    return f"/bin/{name}"


def _fake(responses):
    """A `run` replying per `paseo` subcommand; records each argv it got."""
    calls = []

    def run(argv, **_):
        calls.append(argv[1:-1])  # drop the exe and the trailing --json
        key = " ".join(argv[1:3])
        code, payload = responses.get(key, (0, {}))
        return types.SimpleNamespace(returncode=code, stdout=json.dumps(payload), stderr="")

    run.calls = calls
    return run


def test_only_plugins_not_configured_are_installed():
    installed = [{"id": "kept", "enabled": False}]
    assert paseo.missing_installs({"kept": "o/kept", "new": "o/new"}, installed) == [
        ["plugin", "install", "o/new", "--id", "new"]
    ]


def test_install_runs_each_missing_plugin():
    run = _fake({"plugin ls": (0, [{"id": "a"}])})
    note = paseo.install_plugins(
        {"a": "o/a", "b": "o/b"}, run=run, which=_which, emit=lambda _: None
    )
    assert run.calls == [["plugin", "ls"], ["plugin", "install", "o/b", "--id", "b"]]
    assert note == "Paseo plugins installed: b"


def test_install_skips_when_the_daemon_is_not_running():
    run = _fake({"plugin ls": (1, {"error": {"code": "DAEMON_NOT_RUNNING"}})})
    note = paseo.install_plugins({"a": "o/a"}, run=run, which=_which, emit=lambda _: None)
    assert "DAEMON_NOT_RUNNING" in note
    assert run.calls == [["plugin", "ls"]]


def test_install_skips_when_paseo_is_absent():
    note = paseo.install_plugins({"a": "o/a"}, run=_fake({}), which=lambda _: None)
    assert "not installed" in note


def test_a_failed_install_raises_after_trying_the_rest():
    run = _fake({
        "plugin ls": (0, []),
        "plugin install": (1, {"error": {"code": "handler_error"}}),
    })
    with pytest.raises(RuntimeError, match="handler_error"):
        paseo.install_plugins({"a": "o/a", "b": "o/b"}, run=run, which=_which, emit=lambda _: None)
    assert len(run.calls) == 3


def test_every_plugin_current_is_ok():
    assert paseo.update_outcome([{"id": "a", "outcome": "current"}]).status == "ok"


def test_pending_updates_need_attention_and_name_the_fix():
    outcome = paseo.update_outcome([
        {"id": "a", "outcome": "current"},
        {"id": "b", "outcome": "update"},
        {"id": "c", "outcome": "failed"},
    ])
    assert outcome.status == "attention"
    assert "b, c (failed)" in outcome.detail
    assert "paseo plugin update --all" in outcome.detail


def test_an_unreachable_daemon_is_partial_not_ok():
    run = _fake({"plugin update": (1, {"error": {"code": "AUTH_REQUIRED"}})})
    outcome = paseo.check_updates(run=run, which=_which)
    assert outcome.status == "partial"
    assert "AUTH_REQUIRED" in outcome.detail
