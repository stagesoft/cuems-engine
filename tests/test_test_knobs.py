# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""The rig-row test knobs are inert without CUEMS_TEST_KNOBS=1 (869ejxng3 K14)."""

import importlib
import threading
from unittest.mock import patch

import pytest

from cuemsengine.tools import test_knobs


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for n in (
        "CUEMS_TEST_KNOBS",
        "CUEMS_TEST_DROP_OSC",
        "CUEMS_TEST_PROBE_BUDGET_S",
        "CUEMS_TEST_FORCE_PERIOD",
        "CUEMS_TEST_JACK_STALL_MS",
        "CUEMS_TEST_DELAY_COMMAND",
    ):
        monkeypatch.delenv(n, raising=False)
    test_knobs.reset_for_tests()
    yield
    test_knobs.reset_for_tests()


def test_inert_without_the_master_switch(monkeypatch):
    monkeypatch.setenv("CUEMS_TEST_DROP_OSC", "/loop:1")
    monkeypatch.setenv("CUEMS_TEST_PROBE_BUDGET_S", "0.5")
    monkeypatch.setenv("CUEMS_TEST_FORCE_PERIOD", "abc:1:2")
    assert not test_knobs.drop_osc("/loop")
    assert test_knobs.probe_budget_s(15.0) == 15.0
    assert test_knobs.forced_period("abcdef") is None


def test_drop_osc_counts_per_path(monkeypatch):
    monkeypatch.setenv("CUEMS_TEST_KNOBS", "1")
    monkeypatch.setenv("CUEMS_TEST_DROP_OSC", "/loop:2,/start_tod:1")
    assert [test_knobs.drop_osc("/loop") for _ in range(3)] == [False, True, False]
    assert test_knobs.drop_osc("/start_tod")
    assert not test_knobs.drop_osc("/start_tod")
    assert not test_knobs.drop_osc("/mtcfollow")
    assert not test_knobs.drop_osc(None)


def test_budget_and_forced_period(monkeypatch):
    monkeypatch.setenv("CUEMS_TEST_KNOBS", "1")
    monkeypatch.setenv("CUEMS_TEST_PROBE_BUDGET_S", "0.25")
    monkeypatch.setenv("CUEMS_TEST_FORCE_PERIOD", "4f2a:96000:48000")
    assert test_knobs.probe_budget_s(15.0) == 0.25
    assert test_knobs.forced_period("4f2a1234") == (96000, 48000)
    assert test_knobs.forced_period("9999") is None
    monkeypatch.setenv("CUEMS_TEST_PROBE_BUDGET_S", "x")
    assert test_knobs.probe_budget_s(15.0) == 15.0


def test_announce_names_the_active_knobs(monkeypatch, caplog):
    monkeypatch.setenv("CUEMS_TEST_KNOBS", "1")
    monkeypatch.setenv("CUEMS_TEST_PROBE_BUDGET_S", "1")
    seen = []
    monkeypatch.setattr(test_knobs.Logger, "warning", lambda m, *a, **k: seen.append(m))
    test_knobs.announce()
    assert len(seen) == 1 and "CUEMS_TEST_PROBE_BUDGET_S=1" in seen[0]
    seen.clear()
    monkeypatch.delenv("CUEMS_TEST_KNOBS")
    test_knobs.announce()
    assert seen == []


def test_jack_stall_waits_for_its_trigger_and_consumes_it(monkeypatch, tmp_path):
    """1amfwm7mmq0 AC6 c: nothing until the trigger file exists; then one
    stall, and the file is gone (the next connect does not stall)."""
    trigger = tmp_path / "stall"
    monkeypatch.setenv("CUEMS_TEST_JACK_STALL_MS", f"20000:{trigger}")
    monkeypatch.setenv("CUEMS_TEST_KNOBS", "1")
    assert test_knobs.jack_stall_s() is None
    trigger.touch()
    assert test_knobs.jack_stall_s() == 20.0
    assert not trigger.exists()
    assert test_knobs.jack_stall_s() is None


def test_jack_stall_is_inert_without_the_master_switch(monkeypatch, tmp_path):
    trigger = tmp_path / "stall"
    trigger.touch()
    monkeypatch.setenv("CUEMS_TEST_JACK_STALL_MS", f"20000:{trigger}")
    assert test_knobs.jack_stall_s() is None
    assert trigger.exists()


@pytest.mark.parametrize("raw", ["x:/tmp/a", "-5:/tmp/a", "500", "500:"])
def test_jack_stall_bad_values_are_ignored(monkeypatch, raw):
    monkeypatch.setenv("CUEMS_TEST_KNOBS", "1")
    monkeypatch.setenv("CUEMS_TEST_JACK_STALL_MS", raw)
    assert test_knobs.jack_stall_s() is None


# ---------------------------------------------------------------------------
# CUEMS_TEST_DELAY_COMMAND (1amfwm7k6dv): a command's turn comes late
# ---------------------------------------------------------------------------


def _run_go(monkeypatch):
    """One GO through NodeEngine.run_command: (sleeps with the command lock's
    state at each, WARNING lines)."""
    NE = importlib.import_module("cuemsengine.NodeEngine")
    node = object.__new__(NE.NodeEngine)
    node._command_lock = threading.Lock()
    node._follow_relay = None
    node.commands_dict = {"go": lambda value: None}
    slept = []
    with (
        patch.object(
            NE,
            "sleep",
            side_effect=lambda s: slept.append((s, node._command_lock.locked())),
        ),
        patch.object(NE, "Logger") as log,
    ):
        assert node.run_command("go", {}) is True
    return slept, [str(c.args[0]) for c in log.warning.call_args_list]


def test_delay_command_is_inert_without_the_master_switch(monkeypatch):
    """AC6: no delay and no line."""
    monkeypatch.setenv("CUEMS_TEST_DELAY_COMMAND", "go:150")
    assert test_knobs.delay_command_ms("go") == 0.0
    assert _run_go(monkeypatch) == ([], [])
    seen = []
    monkeypatch.setattr(test_knobs.Logger, "warning", lambda m, *a, **k: seen.append(m))
    test_knobs.announce()
    assert seen == []


def test_a_delayed_command_sleeps_before_it_asks_for_the_lock(monkeypatch):
    monkeypatch.setenv("CUEMS_TEST_KNOBS", "1")
    monkeypatch.setenv("CUEMS_TEST_DELAY_COMMAND", "go:150")
    slept, warnings = _run_go(monkeypatch)
    assert slept == [(0.15, False)]
    assert warnings == ["TEST KNOB: go waits 150 ms for its turn"]


def test_delay_command_is_for_one_command_and_counts_each(monkeypatch):
    monkeypatch.setenv("CUEMS_TEST_KNOBS", "1")
    monkeypatch.setenv("CUEMS_TEST_DELAY_COMMAND", "stop:80:3")
    assert [test_knobs.delay_command_ms("stop") for _ in range(6)] == [
        0.0,
        0.0,
        80.0,
        0.0,
        0.0,
        80.0,
    ]
    assert test_knobs.delay_command_ms("go") == 0.0
    assert test_knobs.delay_command_ms(None) == 0.0


@pytest.mark.parametrize("raw", ["go", "go:x", "go:100:x", "go:-5", "go:100:0", ""])
def test_delay_command_bad_values_are_ignored(monkeypatch, raw):
    monkeypatch.setenv("CUEMS_TEST_KNOBS", "1")
    monkeypatch.setenv("CUEMS_TEST_DELAY_COMMAND", raw)
    assert test_knobs.delay_command_ms("go") == 0.0
