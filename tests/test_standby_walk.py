# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""The standby cue a GO leaves: chain_pass.standby_after (1amfwm7k6dv, AC2).

The walk is the engine's own, a loop with no recursion and no count limit. It
must give what the node's pointer walk gave (``_pointer_before`` below, a copy
of NodeEngine._pointer_after as it was, over cuemsutils' get_next_cue) on every
script that walk could finish, and an answer where it could not: a chain that
links back with no ``pause`` (RecursionError) and a chain longer than the
interpreter's stack.
"""

import hashlib
import random
import uuid

import pytest
from cuemsutils.cues import ActionCue, CueList

from cuemsengine.cues import chain_pass

POST_GO = ("pause", "go", "go_at_end")


def _pointer_before(cue):
    """NodeEngine._pointer_after up to 0.1.0rc6-14, word for word."""
    z, walked = cue, 0
    while (
        z is not None
        and getattr(z, "post_go", None) != "pause"
        and getattr(z, "_target_object", None) is not None
        and walked < 1024
    ):
        z = z._target_object
        walked += 1
    if z is None or chain_pass.cue_enabled(z):
        return cue.get_next_cue()
    nxt, walked = getattr(z, "_target_object", None), 0
    while nxt is not None and not chain_pass.cue_enabled(nxt) and walked < 1024:
        nxt = getattr(nxt, "_target_object", None)
        walked += 1
    return nxt


def _id(name):
    """The same id for the same name, in the version 4 form a cue id has."""
    return str(uuid.UUID(bytes=hashlib.md5(name.encode()).digest(), version=4))


def _cue(name, post_go="pause", enabled=True):
    cue = ActionCue({"id": _id(name)})
    cue.name = name
    cue.post_go = post_go
    cue.enabled = enabled
    cue.target = None
    cue._target_object = None
    return cue


def _list(name, contents, post_go="pause", enabled=True):
    cuelist = CueList({"id": _id(name)})
    cuelist.name = name
    cuelist.post_go = post_go
    cuelist.enabled = enabled
    cuelist.contents = list(contents)
    cuelist.target = None
    cuelist._target_object = None
    return cuelist


def _link(cuelist):
    """As a loaded script: an item with no target of its own aims at its next
    sibling, the last of a list at nothing (BaseEngine._link_item)."""
    for index, item in enumerate(cuelist.contents):
        if item._target_object is None and index + 1 < len(cuelist.contents):
            item.target = cuelist.contents[index + 1].id
            item._target_object = cuelist.contents[index + 1]
        if isinstance(item, CueList):
            _link(item)
    return cuelist


def _aim(cue, target):
    cue.target = target.id
    cue._target_object = target


def _flat(cuelist):
    out = []
    for item in cuelist.contents:
        out.append(item)
        if isinstance(item, CueList):
            out.extend(_flat(item))
    return out


def _random_script(rng, serial):
    """A top list with nested CueLists, the three post_go, disabled cues (in
    one script of eight a run of more than 50) and explicit targets that
    only aim forward in the script, so no link leads back."""
    count = [0]
    long_run = [rng.random() < 0.125]

    def name():
        count[0] += 1
        return f"s{serial}-{count[0]}"

    def cue():
        return _cue(name(), rng.choice(POST_GO), rng.random() > 0.25)

    def contents(depth):
        items = []
        for _ in range(rng.randint(1, 5)):
            roll = rng.random()
            if depth < 3 and roll < 0.2:
                items.append(
                    _list(
                        name(),
                        contents(depth + 1),
                        rng.choice(POST_GO),
                        rng.random() > 0.2,
                    )
                )
            elif roll < 0.4 and long_run[0]:
                long_run[0] = False
                items.extend(
                    _cue(name(), rng.choice(POST_GO), False)
                    for _ in range(rng.randint(51, 60))
                )
            else:
                items.append(cue())
        return items

    top = _list(name(), contents(0))
    order = _flat(top)
    for index, item in enumerate(order[:-1]):
        if rng.random() < 0.12:
            _aim(item, rng.choice(order[index + 1 :]))
    return _link(top), order


@pytest.mark.parametrize("seed", range(10))
def test_equal_to_the_node_walk_on_random_scripts(seed):
    """5 000 seeded scripts, 500 a seed; every cue of each is asked about."""
    rng = random.Random(1000 + seed)
    asked = 0
    for serial in range(500):
        _, order = _random_script(rng, f"{seed}-{serial}")
        for cue in order:
            assert chain_pass.standby_after(cue) is _pointer_before(cue), (
                seed,
                serial,
                cue.name,
            )
            asked += 1
    assert asked > 2_500


def _loop_lines(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if "comes back with no pause" in r.getMessage()
    ]


@pytest.mark.parametrize("post_go", ["go", "go_at_end"])
def test_a_chain_that_links_back_gives_the_cue_asked_about(post_go, caplog):
    """D6: another GO starts the loop again. Before: RecursionError."""
    a, b = _cue("a", post_go), _cue("b", post_go)
    _link(_list("top", [a, b]))
    _aim(b, a)
    with pytest.raises(RecursionError):
        _pointer_before(a)
    with caplog.at_level("INFO"):
        assert chain_pass.standby_after(a) is a
    assert len(_loop_lines(caplog)) == 1
    assert chain_pass.standby_after(b) is b


def test_a_long_chain_with_no_pause_gives_its_true_next_cue(caplog):
    """1 500 Auto-continue cues, then a ``pause`` cue, then N."""
    chain = [_cue(f"c{i}", "go") for i in range(1500)]
    z, n = _cue("z"), _cue("n")
    _link(_list("top", chain + [z, n]))
    with pytest.raises(RecursionError):
        _pointer_before(chain[0])
    with caplog.at_level("INFO"):
        assert chain_pass.standby_after(chain[0]) is n
    assert _loop_lines(caplog) == []


def test_a_long_chain_with_no_pause_and_no_end_cue_gives_none():
    chain = [_cue(f"c{i}", "go") for i in range(1500)]
    _link(_list("top", chain))
    assert chain_pass.standby_after(chain[0]) is None


def test_a_pause_cue_with_a_loop_of_disabled_cues_behind_it_gives_none(caplog):
    a = _cue("a")
    off = [_cue(f"off{i}", "go", enabled=False) for i in range(3)]
    _link(_list("top", [a] + off))
    _aim(off[-1], off[0])
    with caplog.at_level("INFO"):
        assert chain_pass.standby_after(a) is None
    assert _loop_lines(caplog) == []


def test_a_disabled_pause_cue_with_a_loop_of_disabled_cues_behind_it_gives_none():
    a = _cue("a", "go")
    z = _cue("z", "pause", enabled=False)
    off = [_cue(f"off{i}", "go", enabled=False) for i in range(3)]
    _link(_list("top", [a, z] + off))
    _aim(off[-1], off[0])
    assert chain_pass.standby_after(a) is None


def test_a_pause_list_whose_contents_link_back_gives_the_cue_asked_about(caplog):
    """Before: RecursionError inside the list's own get_next_cue."""
    x, y = _cue("x", "go"), _cue("y", "go")
    inner = _list("inner", [x, y], "pause")
    a, after = _cue("a", "go"), _cue("after")
    _link(_list("top", [a, inner, after]))
    _aim(y, x)
    with pytest.raises(RecursionError):
        _pointer_before(a)
    with caplog.at_level("INFO"):
        assert chain_pass.standby_after(a) is a
    assert len(_loop_lines(caplog)) == 1


def test_a_child_aimed_at_a_cue_its_list_also_leads_to_is_no_loop(caplog):
    """The list's contents end on B and the list's own link is B too: B is
    met twice, never while it is still being walked."""
    b = _cue("b")
    x = _cue("x", "go")
    inner = _list("inner", [x], "go")
    a, last = _cue("a", "go"), _cue("last")
    _link(_list("top", [a, inner, b, last]))
    _aim(x, b)
    with caplog.at_level("INFO"):
        assert chain_pass.standby_after(a) is _pointer_before(a)
    assert chain_pass.standby_after(a) is last
    assert _loop_lines(caplog) == []


def test_a_disabled_pause_cue_is_passed_to_the_first_enabled_cue_behind_it():
    """N2, D30: Z disabled; get_next_cue() would walk on through it."""
    a = _cue("a", "go")
    z = _cue("z", "pause", enabled=False)
    off = _cue("off", "go", enabled=False)
    n, last = _cue("n", "go"), _cue("last")
    _link(_list("top", [a, z, off, n, last]))
    assert chain_pass.standby_after(a) is n
    assert chain_pass.standby_after(a) is _pointer_before(a)


def test_first_enabled_is_of_the_lists_own_contents():
    off, inner_first = _cue("off", enabled=False), _cue("in")
    inner = _list("inner", [inner_first])
    top = _link(_list("top", [off, inner]))
    assert chain_pass.first_enabled(top) is inner
    inner.enabled = False
    assert chain_pass.first_enabled(top) is None
    assert chain_pass.first_enabled(None) is None
