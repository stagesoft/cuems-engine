# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""The controller owns the standby cue and every GO names the cue it starts
(1amfwm7k6dv, AC1): the cases E1 to E6 of the plan's Problem, and what a node
does with the names a GO carries.

Before, each node kept its own pointer and ran each command on a thread of its
own, so two nodes could start different cues at one GO: E1 to E6 are red there,
each for the reason its test says.
"""

import logging

import pytest

from . import go_kit as kit


def _abc(**owners):
    """A, B, C, each a ``pause`` cue; ``owners``: {name: nodes it is local to}."""

    def make():
        return kit.Script(*(kit.cue(n, owners=owners.get(n)) for n in "ABC"))

    return make


def _find(script, name):
    return script.find(kit.cue_id(name))


def _go(name=None, after=None, **beside):
    """A GO's value: ``cue`` and ``next`` as the controller names them."""
    value = {"run_seq": 1, "lead_ms": 80.0}
    if name is not None:
        value["cue"] = kit.cue_id(name)
    if after is not None:
        value["next"] = kit.cue_id(after) if after else ""
    value.update(beside)
    return value


# ---------------------------------------------------------------------------
# E1 to E6
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("named", [True, False])
def test_e1_a_selection_then_a_go_starts_the_selected_cue(named):
    """Power-bridge's /gocue: ``setnextcue C``, then GO. Before: with the
    selection's thread slow the GO's ran first, started A and then the
    pointer moved to C. ``named`` False: a GO as an older controller sends
    it, where the order alone decides."""
    script = _abc()()
    with kit.node(script, pointer=_find(script, "A")) as node:
        receiver = kit.Receiver(node)
        receiver.hold("setnextcue")
        receiver.receive(
            kit.command("setnextcue", kit.cue_id("C")),
            kit.command("go", _go("C", "") if named else _go()),
        )
        kit.until(lambda: node.started, 0.3)  # the GO's chance to overtake
        receiver.release()
        assert receiver.done()
        receiver.close()

        assert kit.names(node.started) == ["C"]
        assert node.pointer is None
        assert [name for name, _ in receiver.ran] == ["setnextcue", "go"]


def test_e4_a_go_counts_only_the_toggles_received_before_it():
    """GO, toggle, GO, all received before the first GO's turn. Before: the
    node kept one count for "the toggles before the last GO received", so
    the first GO's pass counted the toggle as sent before it."""
    script = _abc()()
    with kit.node(script, pointer=_find(script, "A")) as node:
        receiver = kit.Receiver(node)
        receiver.hold("go")
        receiver.receive(
            kit.command("go", _go("A", "B")),
            kit.command("cue_enabled", f"{kit.cue_id('C')} 0", sent_ms=9_990.0),
            kit.command("go", _go("B", "")),
        )
        receiver.release()
        assert receiver.done()
        receiver.close()

        assert kit.names(node.entries) == ["A", "B"]
        assert node.roots == [0, 1]


def test_e5_a_go_overtaken_by_a_stop_starts_nothing():
    """D4. GO, then STOP, the GO's turn late. Before: the STOP's thread ran
    first and the GO then started its cue, after the STOP, on this node
    alone."""
    script = _abc()()
    with kit.node(script, pointer=_find(script, "A")) as node:
        node.engine.set_status("running", "no")
        receiver = kit.Receiver(node)
        receiver.hold("go")
        with node.log() as log:
            receiver.receive(
                kit.command("go", _go("A", "B")),
                kit.command("stop", "stop", standby=kit.cue_id("A")),
            )
            kit.until(lambda: ("stop", "NNG-Commands") in receiver.ran, 0.3)
            receiver.release()
            assert receiver.done()
        receiver.close()

        assert kit.names(node.started) == []
        assert node.engine.get_status("running") != "yes"
        assert node.pointer.name == "A"
        assert [line for line in log.lines() if line.startswith("GO not started")] == [
            "GO not started: a STOP, a load or an unload was received after it"
        ]
        assert [name for name, _ in receiver.ran] == ["go", "stop"]


# ---------------------------------------------------------------------------
# the name
# ---------------------------------------------------------------------------


def _run(node, name, value, **beside):
    """One command at the node, as its receiver hands it on: the hook, then
    the handler with the hook's record."""
    data = {"value": value, **beside}
    rec = node.engine._on_command_received(name, value, data=data)
    assert rec is not True
    node.engine._handle_nng_command(name, value, rec=rec)


def test_a_node_whose_pointer_is_elsewhere_starts_the_named_cue():
    """It missed a selection: its own pointer is still A."""
    script = _abc()()
    with kit.node(script, pointer=_find(script, "A")) as node:
        _run(node, "go", _go("B", "C"))
        assert kit.names(node.started) == ["B"]
        assert node.pointer.name == "C"


def test_a_go_that_names_a_cue_the_node_does_not_hold_starts_nothing():
    script = _abc()()
    with kit.node(script, pointer=_find(script, "A")) as node:
        node.engine.set_status("running", "no")
        with node.log("error") as log:
            _run(node, "go", _go("Z", "C"))
        assert log.lines() == [
            f"GO names cue {kit.cue_id('Z')}, which is not in the loaded script: "
            "nothing started on this node"
        ]
        assert node.started == [] and node.entries == []
        assert node.pointer.name == "A"
        assert node.engine.get_status("running") == "no"
        node.handler.stop_all_cues.assert_not_called()


def test_a_go_with_a_cue_and_no_next_walks_to_the_next_cue_itself():
    script = kit.Script(kit.cue("A", "go"), kit.cue("B"), kit.cue("C"))
    with kit.node(script, pointer=_find(script, "C")) as node:
        _run(node, "go", _go("A"))
        assert kit.names(node.entries) == ["A"]
        assert node.pointer.name == "C"


def test_a_go_that_names_no_next_cue_leaves_none():
    script = _abc()()
    with kit.node(script, pointer=_find(script, "A")) as node:
        _run(node, "go", _go("A", ""))
        assert node.pointer is None


def test_a_go_that_names_a_next_cue_the_node_does_not_hold_leaves_none():
    script = _abc()()
    with kit.node(script, pointer=_find(script, "A")) as node:
        with node.log("error") as log:
            _run(node, "go", _go("A", "Z"))
        assert kit.names(node.started) == ["A"]
        assert node.pointer is None
        assert len(log.lines()) == 1 and "names the next cue" in log.lines()[0]


def test_a_go_with_no_cue_starts_the_nodes_own_pointer():
    """An older controller: the node's pointer, and its own walk."""
    script = _abc()()
    with kit.node(script, pointer=_find(script, "B")) as node:
        _run(node, "go", {"run_seq": 1, "lead_ms": 80.0})
        assert kit.names(node.started) == ["B"]
        assert node.pointer.name == "C"
