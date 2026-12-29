# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""Cross-node Auto follow: the node's receive hook (ClickUp 869fc8ytz).

NodeCommunications receives one bus message at a time, in order, and then runs
each command on its own thread, where the command lock decides the order.
The follow messages and the run counter must follow the BUS order, so they are
applied in a synchronous hook, before any command thread is started:

- a 'follow' message is applied there and never reaches the command lock;
- GO records the run counter, STOP and load clear it, there;
- the hook can never stop a GO, a STOP or a load from running: an exception
  in it is logged and the command thread still starts.

Design: cuems-RELATIONS Plans/2026-10-05-engine-cross-node-auto-follow.md §3.5.
"""

import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cuemsengine.comms.NodeCommunications import NodeCommunications
from cuemsengine.comms.NodesHub import ActionType, NodeOperation, OperationType

NODE_UUID = "aaaaaaaa-1111-2222-3333-444444444444"
CONTROLLER_UUID = "bbbbbbbb-1111-2222-3333-444444444444"


@pytest.fixture
def comms(monkeypatch):
    monkeypatch.setattr("cuemsengine.comms.NodeCommunications.NodesHub", MagicMock())
    obj = NodeCommunications(hub_address="tcp://127.0.0.1:0", node_id=NODE_UUID)
    obj.nng_hub.send_operation = AsyncMock()
    obj._command_callback = MagicMock()
    return obj


def _op(name, value, **extra):
    return NodeOperation(
        type=OperationType.COMMAND,
        action=ActionType.UPDATE,
        sender=CONTROLLER_UUID,
        target=name,
        data={"value": value, "address": f"/engine/command/{name}", **extra},
    )


def _ran_on(comms, op):
    """Hand ``op`` to the receiver and return the names of the threads its
    command ran on (1amfwm7k6dv: the receiver queues it for the one command
    thread; it starts no thread per command)."""
    ran = []
    done = threading.Event()

    def callback(*a):
        ran.append(threading.current_thread().name)
        done.set()

    comms._command_callback = MagicMock(side_effect=callback)
    comms._handle_command_operation(op)
    done.wait(1)
    return ran


class TestReceiveHook:
    def test_a_consumed_message_starts_no_command_thread(self, comms):
        comms.set_receive_hook(MagicMock(return_value=True))
        comms._handle_command_operation(_op("follow", {"op": "announce"}))
        comms._command_callback.assert_not_called()
        assert comms._commands._thread is None  # nothing was queued

    def test_the_hook_sees_name_and_value_before_the_thread(self, comms):
        hook = MagicMock(return_value=False)
        comms.set_receive_hook(hook)
        op = _op("go", {"run_seq": 7})
        ran = _ran_on(comms, op)
        # 1amfwm7k6dv: the operation's whole data rides along.
        hook.assert_called_once_with("go", {"run_seq": 7}, sent_ms=None, data=op.data)
        assert ran == ["NNG-Commands"]

    def test_the_hook_gets_the_send_time_beside_the_value(self, comms):
        """D31 (d): a cue_enabled carries the controller's MTC at the send in
        the operation's data, beside the unchanged value string."""
        hook = MagicMock(return_value=False)
        comms.set_receive_hook(hook)
        op = _op("cue_enabled", "uuid-1 0", sent_ms=101234.5)
        ran = _ran_on(comms, op)
        hook.assert_called_once_with(
            "cue_enabled", "uuid-1 0", sent_ms=101234.5, data=op.data
        )
        assert ran == ["NNG-Commands"]

    def test_a_hook_that_raises_never_loses_the_command(self, comms):
        comms.set_receive_hook(MagicMock(side_effect=RuntimeError("boom")))
        with patch("cuemsengine.comms.NodeCommunications.Logger") as log:
            ran = _ran_on(comms, _op("stop", None))
        assert ran == ["NNG-Commands"]
        assert log.error.called

    def test_no_hook_still_runs_the_command(self, comms):
        assert _ran_on(comms, _op("go", None)) == ["NNG-Commands"]


class _Relay:
    def __init__(self):
        self.calls = []

    def begin_run(self, value):
        self.calls.append(("begin_run", value))

    def end_run(self, why):
        self.calls.append(("end_run", why))

    def on_message(self, value):
        self.calls.append(("on_message", value))


class TestNodeEngineHook:
    """NodeEngine._on_command_received, called from the hook. It returns
    True for a message it consumed; anything else (the command's record, or
    None) means the command still runs (1amfwm7k6dv)."""

    def _node(self):
        from cuemsengine.NodeEngine import NodeEngine

        node = object.__new__(NodeEngine)
        node._follow_relay = _Relay()
        node._ui_seq = 0
        return node

    def test_follow_is_consumed(self):
        node = self._node()
        assert node._on_command_received("follow", {"op": "cancel"}) is True
        assert node._follow_relay.calls == [("on_message", {"op": "cancel"})]

    @pytest.mark.parametrize("value", [{"run_seq": 5, "go_mtc_ms": 1.0}, None, "x"])
    def test_go_records_the_run_and_still_runs(self, value):
        node = self._node()
        rec = node._on_command_received("go", value)
        assert rec is not True and (rec.name, rec.value) == ("go", value)
        assert node._follow_relay.calls == [("begin_run", value)]

    @pytest.mark.parametrize("name", ["stop", "load"])
    def test_stop_and_load_end_the_run_and_still_run(self, name):
        node = self._node()
        rec = node._on_command_received(name, None)
        assert rec is not True and rec.name == name
        assert node._follow_relay.calls == [("end_run", name)]

    # cue_enabled is no longer passed through untouched: the hook applies the
    # toggle (chain_pass.ui_toggle, D31 d). Its tests: test_toggles_in_pass.py.
    @pytest.mark.parametrize("name", ["setnextcue", "deploy"])
    def test_other_commands_are_untouched(self, name):
        node = self._node()
        assert node._on_command_received(name, "v") is not True
        assert node._follow_relay.calls == []

    def test_without_a_relay_nothing_is_consumed(self):
        node = self._node()
        node._follow_relay = None
        assert node._on_command_received("follow", {}) is not True


class TestReviewFixes:
    def test_a_follow_handler_that_raises_is_still_consumed(self):
        """MINOR-6: never let a follow message reach the command lock."""
        from cuemsengine.NodeEngine import NodeEngine

        node = object.__new__(NodeEngine)
        node._follow_relay = MagicMock()
        node._follow_relay.on_message.side_effect = RuntimeError("bug")
        with patch("cuemsengine.NodeEngine.Logger") as log:
            assert node._on_command_received("follow", {}) is True
        assert log.error.called

    @pytest.mark.parametrize("name", ["stop", "load"])
    def test_stop_and_load_are_marked_applied_after_they_run(self, name):
        """MINOR-4: the node's own STOP/load has run (or was refused)."""
        from cuemsengine.NodeEngine import NodeEngine

        node = object.__new__(NodeEngine)
        node._command_lock = threading.Lock()
        node._follow_relay = MagicMock()
        node.commands_dict = {name: MagicMock(side_effect=RuntimeError("x"))}
        with pytest.raises(RuntimeError):
            node.run_command(name, None)
        node._follow_relay.stop_applied.assert_called_once()
