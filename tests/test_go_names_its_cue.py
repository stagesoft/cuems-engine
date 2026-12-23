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

from cuemsengine.cues.FollowRelay import FollowRelay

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


def test_e2_a_node_that_owns_only_the_first_cue_does_not_start_it_again():
    """A on one node, B and C on another; select B; three GOs. Before: the
    third GO reached the nodes, and the one that owns only A (nothing of
    its own had started, its pointer was none) started A."""
    scripts = {"show": _abc(A={"n1"}, B={"n2"}, C={"n2"})}
    with kit.cluster(scripts, nodes=("n1", "n2"), own_box="n1") as cl:
        cl.load()
        cl.controller._setnextcue_handler(kit.cue_id("B"))
        for _ in range(3):
            cl.controller.go_script(None)
        assert cl.settle()

        assert kit.names(cl.nodes["n1"].started) == []
        assert kit.names(cl.nodes["n2"].started) == ["B", "C"]
        gos = [value for name, value, _ in kit.forwarded(cl.controller) if name == "go"]
        assert [(g.get("cue"), g.get("next")) for g in gos] == [
            (kit.cue_id("B"), kit.cue_id("C")),
            (kit.cue_id("C"), ""),
        ]
        assert cl.controller.get_status("nextcue") == ""
        assert cl.controller.get_status("running") == "yes"


def test_e3_a_toggle_that_crosses_a_go_leaves_one_cue_for_the_next_go():
    """GO at A; B is disabled while that GO is on its way on one node; a
    second GO. Before: the node that handled the GO first pointed at B, the
    other, whose toggle came first, at C, and the second GO started B on
    one and C on the other."""
    scripts = {"show": _abc()}
    with kit.cluster(scripts, nodes=("n1", "n2"), own_box="n1") as cl:
        cl.load()
        cl.receivers["n2"].hold("go")
        cl.controller.go_script(None)
        cl.controller._cue_enabled_handler(f"{kit.cue_id('B')} 0")
        cl.receivers["n2"].release()
        assert cl.settle()
        cl.controller.go_script(None)
        assert cl.settle()

        assert kit.names(cl.nodes["n1"].entries) == ["A", "B"]
        assert kit.names(cl.nodes["n2"].entries) == ["A", "B"]
        assert cl.nodes["n1"].pointer.name == cl.nodes["n2"].pointer.name == "C"
        assert cl.controller.get_status("nextcue") == kit.cue_id("C")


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


@pytest.mark.parametrize("post_go", ["go", "go_at_end"])
def test_e6_a_chain_that_links_back_with_no_pause(post_go, caplog):
    """A -> B -> A. Before: RecursionError in the node's pointer walk, after
    the dispatch. The standby cue stays on the cue just started: another GO
    starts the loop again (D6)."""

    def show():
        a, b = kit.cue("A", post_go), kit.cue("B", post_go)
        script = kit.Script(a, b)
        kit.aim(b, a)
        return script

    with kit.cluster({"show": show}) as cl:
        node = cl.nodes["node-1"]
        cl.load()
        with caplog.at_level(logging.ERROR):
            cl.controller.go_script(None)
            assert cl.settle()
            first = kit.forwarded(cl.controller)[-1]
            cl.controller.go_script(None)
            assert cl.settle()

        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert [r.getMessage() for r in errors] == []
        assert (first[1]["cue"], first[1]["next"]) == (kit.cue_id("A"), kit.cue_id("A"))
        assert node.pointer.name == "A"
        assert kit.names(node.started) == ["A", "A"]
        assert cl.controller.get_status("nextcue") == kit.cue_id("A")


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


def test_a_go_or_a_selection_of_another_load_does_nothing(caplog):
    """A load this node could not make leaves it with the previous script,
    and a duplicated project has the same cue ids: the names alone would
    start the old project's cue."""
    script = _abc()()
    with kit.node(script, pointer=_find(script, "A")) as node:
        node.engine._hold_script("one")
        node.engine.set_status("running", "no")
        with node.log("error") as log:
            _run(node, "go", _go("B", "C"), load="two")
            _run(node, "setnextcue", kit.cue_id("C"), load="two")
        assert [line.split(" ", 1)[0] for line in log.lines()] == ["GO", "setnextcue"]
        assert all("for another load" in line for line in log.lines())
        assert node.started == [] and node.pointer.name == "A"
        assert node.engine.get_status("running") == "no"

        _run(node, "go", _go("B", "C"), load="one")
        assert kit.names(node.started) == ["B"]


def test_a_go_of_another_load_opens_no_follow_run():
    """The receive hook opens the run at the GO's receipt, before the GO is
    refused: left open, an Auto follow relayed from a node that did load
    the project would enter this node's previous one."""
    script = _abc()()
    with kit.node(script, pointer=_find(script, "A")) as node:
        relay = FollowRelay(node.handler, "n1", *(lambda *a: None for _ in range(5)))
        node.engine._follow_relay = relay
        node.engine._hold_script("one")
        stops = relay.stops_received
        _run(node, "go", _go("B", "C"), load="two")
        assert relay.run_seq is None
        assert relay.stops_received == stops  # no STOP to wait for

        _run(node, "go", _go("B", "C"), load="one")
        assert relay.run_seq == 1


def test_a_refused_go_closes_only_the_run_it_opened():
    relay = FollowRelay(None, "n1", *(lambda *a: None for _ in range(5)))
    relay.begin_run({"run_seq": 2})
    relay.refuse_run({"run_seq": 1})
    relay.refuse_run(None)
    assert relay.run_seq == 2
    relay.refuse_run({"run_seq": 2})
    assert relay.run_seq is None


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


def test_a_node_reports_no_next_cue_of_its_own():
    """The controller owns it: a load, a selection, a GO and a STOP send no
    ``nextcue`` status."""
    with kit.cluster({"show": _abc()}) as cl:
        cl.load()
        cl.controller._setnextcue_handler(kit.cue_id("B"))
        cl.controller.go_script(None)
        assert cl.settle()
        cl.controller.stop_script("stop")
        assert cl.settle()
        sent = [op.target for op in cl.nodes["node-1"].sent]
        assert "armed_ready" in sent and "nextcue" not in sent
        assert cl.controller.get_status("nextcue") == kit.cue_id("A")
