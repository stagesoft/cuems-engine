# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""A STOP behind a held JACK client finishes (1amfwm7mmq0, scope 5 / D4 b).

The 19:03 hang on test3: an arm's connect never returned, and the STOP's
disconnect went into the same client and never returned either; the node
never re-armed. With the lock the STOP's JACK calls wait at most T, give up
(one ERROR), and the rest of the kill goes on: SIGKILL, join, done.

The real classes run here (PlayerHandler, AudioMixer, JackConnectionManager)
over the fake JACK of tests/jack_fake.py; only the players are stand-ins.
"""

import threading
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from cuemsengine.players import JackConnectionManager as JCM
from cuemsengine.players.AudioMixer import AudioMixer
from cuemsengine.players.JackConnectionManager import JackConnectionManager
from cuemsengine.players.PlayerHandler import PlayerHandler

from .jack_fake import World, run_within

CLIENT = "cuemsengine.players.JackConnectionManager.jack.Client"
T = 0.3
CUES = (
    "4fdcd2a6-0000-0000-0000-000000000001",
    "4fdcd2a6-0000-0000-0000-000000000002",
    "4fdcd2a6-0000-0000-0000-000000000003",
)


def _name(cue_id):
    return "Audio_Player-" + "".join(cue_id.split("-"))


def _player():
    return SimpleNamespace(p=Mock(), join=Mock())


@pytest.fixture
def world():
    ports = {f"{_name(c)}:outport {i}" for c in CUES for i in (0, 1)}
    ports |= {"0_mixer:input_1", "0_mixer:input_2", "bench:out", "bench:in"}
    edges = {(f"{_name(c)}:outport 0", "0_mixer:input_1") for c in CUES}
    w = World(ports=ports, edges=edges)
    with patch(CLIENT, new=w.client), patch.object(JCM, "LOCK_WAIT_S", T, create=True):
        yield w
    w.release()


def _handler(conn_man):
    mixer = AudioMixer.__new__(AudioMixer)
    threading.Thread.__init__(mixer)
    mixer.conn_man = conn_man
    mixer.audio_outputs = ["system:playback_1", "system:playback_2"]
    mixer.channel_number = 2
    mixer.client_name = "0_mixer"
    ph = object.__new__(PlayerHandler)
    ph._lock = RLock()
    ph._cue_players = {}
    ph._audio_players_by_id = {c: _player() for c in CUES}
    ph._audio_mixer = mixer
    return ph


def test_stop_behind_a_held_client_finishes_within_about_T(world):
    jcm = JackConnectionManager("0_mixer_conn")
    ph = _handler(jcm)
    players = dict(ph._audio_players_by_id)

    world.wedge()
    holder = threading.Thread(
        target=jcm.connect_by_name, args=("bench:out", "bench:in"), daemon=True
    )
    holder.start()
    assert world.wedged.wait(2)
    try:
        with patch("cuemsengine.players.PlayerHandler.START_GATE") as gate:
            gate.fade_wait_s.return_value = 0
            _, took = run_within(ph.kill_all_audio_players, 3 * T + 2)
        assert took < T + 1.0
        for p in players.values():
            p.p.kill.assert_called_once()
        assert ph._audio_players_by_id == {}
        # The waiters marked the hold stuck (the main thread made no call).
        assert jcm._hold is not None and jcm._stuck == jcm._hold[0]
    finally:
        world.release()
    holder.join(2)
    assert world.max_inside == 1
    assert world.after_close == 0
