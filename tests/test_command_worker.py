# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""A node runs the commands it receives one at a time, in the order received
(1amfwm7k6dv, AC3 a, b, d).

Through the node's real receiver, with the first command's turn held while the
rest arrive. Before, each command ran on a thread of its own and whichever got
the command lock first ran first: the order tests are red there. E4 (a GO
counts the toggles received before it) is in test_go_names_its_cue.py.
"""

import logging
import threading
from unittest.mock import MagicMock

import pytest

from cuemsengine.comms import NodeCommunications as node_comms
from cuemsengine.comms.NodeCommunications import NodeCommunications

from . import go_kit as kit


def _show(name="show"):
    def make():
        return kit.Script(*(kit.cue(n) for n in "ABC"), name=name)

    return make


SCRIPTS = {"one": _show("one"), "two": _show("two")}


def _go(name=None, after=None):
    value = {"run_seq": 1, "lead_ms": 80.0}
    if name is not None:
        value["cue"] = kit.cue_id(name)
    if after is not None:
        value["next"] = kit.cue_id(after) if after else ""
    return value


def _load(project, standby="A", token=None):
    return kit.command(
        "load", project, load=token or f"token-{project}", standby=kit.cue_id(standby)
    )


def _received_while_held(node, *operations):
    """The receiver gets every operation while the first one's turn is held;
    then the turn is given. Returns the receiver, closed, when all have run."""
    receiver = kit.Receiver(node)
    receiver.hold(operations[0].target)
    receiver.receive(*operations)
    # Time for a command behind the held one to start, where one can.
    kit.until(lambda: len(receiver.ran) > 1, 0.2)
    receiver.release()
    assert receiver.done()
    receiver.close()
    return receiver


def _loaded(node, project="one"):
    """The node holds ``project``, loaded by a command it received."""
    receiver = kit.Receiver(node)
    receiver.receive(_load(project))
    assert receiver.done()
    receiver.close()
    node.events.clear()
    node.started.clear()


def _ran(receiver):
    return [name for name, _ in receiver.ran]


# ---------------------------------------------------------------------------
# (a) the order
# ---------------------------------------------------------------------------


def test_every_command_runs_on_the_one_command_thread():
    with kit.node(scripts=SCRIPTS) as node:
        receiver = _received_while_held(
            node,
            _load("one"),
            kit.command("setnextcue", kit.cue_id("B")),
            kit.command("go", _go("B", "C")),
            kit.command("stop", "stop", standby=kit.cue_id("A")),
            kit.command("unload", ""),
        )
        assert receiver.ran == [
            (name, "NNG-Commands")
            for name in ("load", "setnextcue", "go", "stop", "unload")
        ]


def test_a_load_then_an_unload_leaves_no_project():
    with kit.node(scripts=SCRIPTS) as node:
        receiver = _received_while_held(node, _load("one"), kit.command("unload", ""))
        assert _ran(receiver) == ["load", "unload"]
        assert node.engine.script is None
        assert node.engine.get_status("load") == ""


def test_an_unload_then_a_load_leaves_the_load():
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node, "one")
        receiver = _received_while_held(node, kit.command("unload", ""), _load("two"))
        assert _ran(receiver) == ["unload", "load"]
        assert node.engine.script.name == "two"
        assert node.engine.get_status("load") == "two"


def test_two_loads_and_a_selection_leave_the_second_load_and_the_selected_cue():
    with kit.node(scripts=SCRIPTS) as node:
        receiver = _received_while_held(
            node, _load("one"), _load("two"), kit.command("setnextcue", kit.cue_id("C"))
        )
        assert _ran(receiver) == ["load", "load", "setnextcue"]
        assert node.engine.script.name == "two"
        assert node.pointer is node.engine.script.find(kit.cue_id("C"))


def test_a_selection_then_a_go_arms_the_cue_and_then_starts_it():
    """Power-bridge's /gocue."""
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node)
        node.handler.find_armed_cue.return_value = False
        receiver = _received_while_held(
            node,
            kit.command("setnextcue", kit.cue_id("C")),
            kit.command("go", _go("C", "")),
        )
        assert _ran(receiver) == ["setnextcue", "go"]
        assert node.events == [("arm", "C"), ("go", "C")]
        assert node.pointer is None


def test_a_go_then_a_selection_starts_the_standby_cue_and_ends_on_the_selection():
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node)
        receiver = _received_while_held(
            node,
            kit.command("go", _go("A", "B")),
            kit.command("setnextcue", kit.cue_id("C")),
        )
        assert _ran(receiver) == ["go", "setnextcue"]
        assert kit.names(node.started) == ["A"]
        assert node.pointer.name == "C"


def test_two_selections_leave_the_second():
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node)
        receiver = _received_while_held(
            node,
            kit.command("setnextcue", kit.cue_id("C")),
            kit.command("setnextcue", kit.cue_id("B")),
        )
        assert _ran(receiver) == ["setnextcue", "setnextcue"]
        assert node.pointer.name == "B"


def test_a_stop_then_a_selection_leaves_the_selection():
    """The STOP's re-arm puts the pointer on the cue the STOP names; the
    selection received after it comes after it."""
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node)
        receiver = _received_while_held(
            node,
            kit.command("stop", "stop", standby=kit.cue_id("A")),
            kit.command("setnextcue", kit.cue_id("C")),
        )
        assert _ran(receiver) == ["stop", "setnextcue"]
        assert node.pointer.name == "C"


def test_two_gos_start_their_cues_in_order():
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node)
        receiver = _received_while_held(
            node, kit.command("go", _go("A", "B")), kit.command("go", _go("B", "C"))
        )
        assert _ran(receiver) == ["go", "go"]
        assert kit.names(node.started) == ["A", "B"]
        assert node.pointer.name == "C"


def test_player_control_does_not_wait_for_a_load_and_keeps_its_order():
    """Two values of one fader while a load waits for its turn."""
    with kit.node(scripts=SCRIPTS) as node:
        faders = []
        node.engine._handle_player_control_message = lambda address, value: (
            faders.append(value)
        )
        receiver = kit.Receiver(node)
        receiver.hold("load")
        receiver.receive(
            _load("one"),
            kit.command("player_control", 0.25),
            kit.command("player_control", 0.5),
        )
        assert kit.until(lambda: len(faders) == 2)
        assert node.engine.script is None  # the load has not had its turn
        receiver.release()
        assert receiver.done()
        receiver.close()

        assert faders == [0.25, 0.5]
        assert receiver.ran == [
            ("load", "NNG-Commands"),
            ("player_control", "NNG-PlayerControl"),
            ("player_control", "NNG-PlayerControl"),
        ]
        assert node.engine.script.name == "one"


def test_after_a_handler_that_raises_the_next_command_runs(caplog):
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node)
        node.engine.commands_dict["setnextcue"] = MagicMock(
            side_effect=RuntimeError("boom")
        )
        with caplog.at_level(logging.ERROR):
            receiver = _received_while_held(
                node,
                kit.command("setnextcue", kit.cue_id("C")),
                kit.command("go", _go("A", "B")),
            )
        assert _ran(receiver) == ["setnextcue", "go"]
        assert kit.names(node.started) == ["A"]
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == ["Error executing command callback for setnextcue: boom"]


def _bare_comms(callback, hook=None):
    comms = NodeCommunications("tcp://127.0.0.1:1", "node-1")
    comms.set_command_callback(callback)
    if hook is not None:
        comms.set_receive_hook(hook)
    return comms


def test_a_hook_that_raises_costs_one_error_and_the_command_runs_with_no_record(
    caplog,
):
    ran = threading.Event()
    records = []

    def callback(name, value, address):
        records.append((name, node_comms.receive_record()))
        ran.set()

    comms = _bare_comms(callback, MagicMock(side_effect=RuntimeError("boom")))
    with caplog.at_level(logging.ERROR):
        comms._handle_command_operation(kit.command("go", {}))
        assert ran.wait(5)
    comms._commands.stop()
    assert records == [("go", None)]
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == ["Receive hook failed for go: boom"]


def test_the_callback_reads_what_the_hook_kept_for_its_own_command():
    """And nothing once the command is over, or on another thread."""
    seen, ran = [], threading.Event()

    def callback(name, value, address):
        seen.append((name, node_comms.receive_record()))
        if name == "stop":
            ran.set()

    comms = _bare_comms(callback, lambda name, value, **beside: f"kept-{name}")
    comms._handle_command_operation(kit.command("go", {}))
    comms._handle_command_operation(kit.command("stop", ""))
    assert ran.wait(5)
    comms._commands.stop()
    assert seen == [("go", "kept-go"), ("stop", "kept-stop")]
    assert node_comms.receive_record() is None


def test_a_command_the_hook_consumes_is_not_queued():
    callback = MagicMock()
    comms = _bare_comms(callback, lambda name, value, **beside: True)
    comms._handle_command_operation(kit.command("follow", {}))
    assert comms._commands._thread is None
    callback.assert_not_called()


def test_after_stop_nothing_queued_starts():
    release, started, ran = threading.Event(), threading.Event(), []

    def callback(name, value, address):
        ran.append(name)
        started.set()
        release.wait(5)

    comms = _bare_comms(callback)
    for name in ("load", "go", "stop"):
        comms._handle_command_operation(kit.command(name, ""))
    comms._handle_command_operation(kit.command("player_control", 0.5))
    assert started.wait(5)
    assert kit.until(lambda: "player_control" in ran)
    comms._commands.stop()
    comms._side.stop()
    comms._handle_command_operation(kit.command("go", ""))
    release.set()
    threads = [comms._commands._thread, comms._side._thread]
    for thread in threads:
        thread.join(5)
    assert not any(thread.is_alive() for thread in threads)
    assert ran == ["load", "player_control"]


def test_a_direct_run_command_runs_inline_and_is_never_overtaken():
    """No receipt, no record: a GO called directly is started though a STOP
    was received before it."""
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node)
        receiver = kit.Receiver(node)
        receiver.receive(kit.command("stop", "stop", standby=kit.cue_id("A")))
        assert receiver.done()
        receiver.close()
        assert node.engine.run_command("go", _go("A", "B")) is True
        assert kit.names(node.started) == ["A"]


def test_the_cancel_knob_injects_on_its_own_thread_with_the_hooks_record():
    """R4's inject does not wait in the command queue: the hook, then the
    handler with that record, on the thread that calls it."""
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node)
        seen = []
        handle = node.engine._handle_nng_command

        def spy(name, value, address=None, rec=None):
            seen.append((name, rec.name, rec.seq, threading.current_thread().name))
            return handle(name, value, address, rec=rec)

        node.engine._handle_nng_command = spy
        node.engine._test_inject("go", _go("A", "B"))
        assert seen == [
            ("go", "go", node.engine._rx_seq, threading.current_thread().name)
        ]
        assert kit.names(node.started) == ["A"]


# ---------------------------------------------------------------------------
# (b) D4: a GO overtaken by the end of its run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "end",
    [
        kit.command("stop", "stop", standby=kit.cue_id("A")),
        _load("two"),
        kit.command("unload", ""),
    ],
    ids=["stop", "load", "unload"],
)
def test_a_go_is_not_started_when_its_run_was_ended_before_its_turn(end):
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node)
        before = node.pointer
        receiver = kit.Receiver(node)
        receiver.hold("go")
        seen = {}

        def at_the_go(value):
            # What the GO's own handler finds and leaves, before the end's turn.
            with node.log() as log:
                go(value)
                seen["warnings"] = log.lines()
            seen["pointer"] = node.pointer
            seen["running"] = node.engine.get_status("running")

        go = node.engine.commands_dict["go"]
        node.engine.commands_dict["go"] = at_the_go
        receiver.receive(kit.command("go", _go("A", "B")), end)
        receiver.release()
        assert receiver.done()
        receiver.close()

        assert _ran(receiver) == ["go", end.target]
        assert node.started == [] and node.entries == []
        assert seen["warnings"] == [
            "GO not started: a STOP, a load or an unload was received after it"
        ]
        assert seen["pointer"] is before
        assert seen["running"] != "yes"
        node.handler.go.assert_not_called()


def test_a_go_received_after_the_stop_is_started():
    with kit.node(scripts=SCRIPTS) as node:
        _loaded(node)
        receiver = _received_while_held(
            node,
            kit.command("stop", "stop", standby=kit.cue_id("A")),
            kit.command("go", _go("A", "B")),
        )
        assert _ran(receiver) == ["stop", "go"]
        assert kit.names(node.started) == ["A"]


# ---------------------------------------------------------------------------
# (d) the standby cue a load or a STOP names
# ---------------------------------------------------------------------------


def _chain(**cues):
    """A (go), B (go), C (pause), D (pause); ``cues``: {name: enabled}."""

    def make():
        return kit.Script(
            kit.cue("A", "go", cues.get("A", True)),
            kit.cue("B", "go", cues.get("B", True)),
            kit.cue("C", "pause", cues.get("C", True)),
            kit.cue("D", "pause", cues.get("D", True)),
        )

    return make


def _named(node, command, **beside):
    """The node handles a load or a STOP that names its standby cue (or
    carries no ``standby``); returns what it armed for it."""
    if command == "stop":
        _loaded(node, "show")
        node.handler._arm_ahead.reset_mock()
        operation = kit.command("stop", "stop", **beside)
    else:
        operation = kit.command("load", "show", load="token", **beside)
    receiver = kit.Receiver(node)
    with node.log("error") as log:
        receiver.receive(operation)
        assert receiver.done()
    receiver.close()
    armed = [what for kind, what in node.events if kind == "arm"]
    # The script's own list is armed first, then what the standby cue asks.
    assert armed[0] == "show-top"
    return armed[1:], log.lines()


COMMANDS = pytest.mark.parametrize("command", ["load", "stop"])


@COMMANDS
def test_a_named_enabled_cue_is_the_pointer_and_is_armed(command):
    with kit.node(scripts={"show": _chain()}) as node:
        armed, errors = _named(node, command, standby=kit.cue_id("C"))
        assert node.pointer.name == "C"
        assert armed == ["C"] and errors == []
        assert node.handler._arm_ahead.call_args.args[0].name == "C"


@COMMANDS
def test_a_named_disabled_go_cue_arms_the_first_enabled_cue_of_its_chain(command):
    with kit.node(scripts={"show": _chain(A=False)}) as node:
        armed, errors = _named(node, command, standby=kit.cue_id("A"))
        assert node.pointer.name == "A"
        assert armed == ["B"] and errors == []


@COMMANDS
def test_a_named_disabled_pause_cue_arms_nothing(command):
    with kit.node(scripts={"show": _chain(C=False)}) as node:
        armed, errors = _named(node, command, standby=kit.cue_id("C"))
        assert node.pointer.name == "C"
        assert armed == [] and errors == []
        node.handler._arm_ahead.assert_not_called()


@COMMANDS
def test_a_command_that_names_no_standby_cue_leaves_none(command):
    with kit.node(scripts={"show": _chain()}) as node:
        armed, errors = _named(node, command, standby="")
        assert node.pointer is None
        assert armed == [] and errors == []


@COMMANDS
def test_a_command_with_no_standby_key_uses_the_nodes_first_enabled_cue(command):
    """An older controller."""
    with kit.node(scripts={"show": _chain(A=False)}) as node:
        armed, errors = _named(node, command)
        assert node.pointer.name == "B"
        assert armed == ["B"] and errors == []


@COMMANDS
def test_an_unknown_standby_cue_costs_one_error_and_the_nodes_own_first(command):
    with kit.node(scripts={"show": _chain()}) as node:
        armed, errors = _named(node, command, standby=kit.cue_id("Z"))
        assert node.pointer.name == "A"
        assert armed == ["A"]
        assert errors == [
            f"{command} names the standby cue {kit.cue_id('Z')}, which is not in "
            "the script: this node's own first enabled cue is used"
        ]
