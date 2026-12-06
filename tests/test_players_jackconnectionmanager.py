# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

import errno
import random
import threading
import time
from unittest.mock import MagicMock, Mock, patch

import jack
import pytest

from cuemsengine.players import JackConnectionManager as JCM
from cuemsengine.players.JackConnectionManager import JackConnectionManager

from .jack_fake import World, run_within


class TestJackConnectionManager:
    """Test cases for JackConnectionManager class."""

    @pytest.fixture
    def mock_jack_client(self):
        """Mock JACK client for testing."""
        mock_client = Mock()

        # Create mock port objects with name attribute
        mock_port1 = Mock()
        mock_port1.name = "system:playback_1"
        mock_port2 = Mock()
        mock_port2.name = "system:playback_2"
        mock_port3 = Mock()
        mock_port3.name = "system:capture_1"
        mock_port4 = Mock()
        mock_port4.name = "test_client:output_1"

        mock_client.get_ports.return_value = [
            mock_port1,
            mock_port2,
            mock_port3,
            mock_port4,
        ]

        # Create mock connection objects with name attribute
        mock_conn1 = Mock()
        mock_conn1.name = "system:playback_1"
        mock_conn2 = Mock()
        mock_conn2.name = "system:playback_2"

        mock_client.get_all_connections.return_value = [mock_conn1, mock_conn2]
        return mock_client

    @pytest.fixture
    def jack_manager(self, mock_jack_client):
        """Create JackConnectionManager instance for testing."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.return_value = mock_jack_client
            manager = JackConnectionManager("test_client")
            return manager

    def test_jack_connection_manager_initialization(self, mock_jack_client):
        """Test JackConnectionManager initialization."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.return_value = mock_jack_client

            manager = JackConnectionManager("test_client")

            assert manager.client_name == "test_client"
            assert manager._client == mock_jack_client
            mock_client_class.assert_called_once_with(
                "test_client", no_start_server=True
            )

    def test_jack_connection_manager_initialization_with_jack_error(self):
        """Test JackConnectionManager initialization with JACK error."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.side_effect = jack.JackError("JACK server not running")

            manager = JackConnectionManager("test_client")

            assert manager.client_name == "test_client"
            assert manager._client is None

    def test_client_property_reinitializes_on_none(self, mock_jack_client):
        """Test that client property reinitializes when _client is None."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.return_value = mock_jack_client

            manager = JackConnectionManager("test_client")
            manager._client = None  # Simulate client becoming None

            client = manager.client

            assert client == mock_jack_client
            assert (
                mock_client_class.call_count == 2
            )  # Called twice: init and property access

    def test_get_ports_success(self, jack_manager, mock_jack_client):
        """Test getting JACK ports successfully."""
        ports = jack_manager.get_ports()

        expected_ports = [
            "system:playback_1",
            "system:playback_2",
            "system:capture_1",
            "test_client:output_1",
        ]
        assert ports == expected_ports
        mock_jack_client.get_ports.assert_called_once_with(
            name_pattern="", is_audio=True, is_output=None, is_input=None
        )

    def test_get_ports_with_pattern(self, jack_manager, mock_jack_client):
        """Test getting JACK ports with name pattern filter."""
        jack_manager.get_ports(pattern="system.*")

        mock_jack_client.get_ports.assert_called_once_with(
            name_pattern="system.*",
            is_audio=True,
            is_output=None,
            is_input=None,
        )

    def test_get_ports_with_filters(self, jack_manager, mock_jack_client):
        """Test getting JACK ports with audio and direction filters."""
        jack_manager.get_ports(is_audio=True, is_output=True, is_input=False)

        mock_jack_client.get_ports.assert_called_once_with(
            name_pattern="", is_audio=True, is_output=True, is_input=False
        )

    def test_get_ports_jack_error(self, mock_jack_client):
        """Test getting JACK ports with JACK error."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_jack_client.get_ports.side_effect = jack.JackError("Connection lost")
            mock_client_class.return_value = mock_jack_client

            manager = JackConnectionManager("test_client")
            ports = manager.get_ports()

            assert ports == []

    def test_get_ports_unexpected_error(self, mock_jack_client):
        """Test getting JACK ports with unexpected error."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_jack_client.get_ports.side_effect = Exception("Unexpected error")
            mock_client_class.return_value = mock_jack_client

            manager = JackConnectionManager("test_client")
            ports = manager.get_ports()

            assert ports == []

    def test_get_ports_no_client(self):
        """Test getting JACK ports when client is not initialized."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.side_effect = jack.JackError("JACK server not running")

            manager = JackConnectionManager("test_client")
            ports = manager.get_ports()

            assert ports == []

    def test_connect_by_name_success(self, jack_manager, mock_jack_client):
        """Test connecting JACK ports successfully."""
        mock_jack_client.get_all_connections.return_value = []  # Not already connected

        result = jack_manager.connect_by_name("source:output", "dest:input")

        assert result is True
        mock_jack_client.connect.assert_called_once_with("source:output", "dest:input")

    def test_connect_by_name_already_connected(self, jack_manager, mock_jack_client):
        """An edge that already exists (EEXIST, jack.h:992-993) is connected:
        True, and the client is not reset (1amfwm7mmq0 C3). No is_connected
        pre-check: connect itself says so."""
        mock_jack_client.connect.side_effect = jack.JackErrorCode(
            "Connection 'source:output' -> 'dest:input' already exists", errno.EEXIST
        )

        result = jack_manager.connect_by_name("source:output", "dest:input")

        assert result is True
        mock_jack_client.connect.assert_called_once_with("source:output", "dest:input")
        mock_jack_client.close.assert_not_called()

    def test_connect_by_name_jack_error(self, jack_manager, mock_jack_client):
        """Test connecting JACK ports with JACK error."""
        mock_jack_client.get_all_connections.return_value = []  # Not already connected
        mock_jack_client.connect.side_effect = jack.JackError("Port not found")

        result = jack_manager.connect_by_name("source:output", "dest:input")

        assert result is False

    def test_connect_by_name_unexpected_error(self, jack_manager, mock_jack_client):
        """Test connecting JACK ports with unexpected error."""
        mock_jack_client.get_all_connections.return_value = []  # Not already connected
        mock_jack_client.connect.side_effect = Exception("Unexpected error")

        result = jack_manager.connect_by_name("source:output", "dest:input")

        assert result is False

    def test_connect_by_name_no_client(self):
        """Test connecting JACK ports when client is not initialized."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.side_effect = jack.JackError("JACK server not running")

            manager = JackConnectionManager("test_client")
            result = manager.connect_by_name("source:output", "dest:input")

            assert result is False

    # The fixture's ports all exist and test_client:output_1 is connected to
    # system:playback_1 (get_all_connections). disconnect_by_name looks at the
    # edge first (1amfwm7mmq0 scope 4), so these tests disconnect an edge that
    # is there; an absent edge is tested below with the fake JACK.

    def test_disconnect_by_name_success(self, jack_manager, mock_jack_client):
        """Test disconnecting JACK ports successfully."""
        result = jack_manager.disconnect_by_name(
            "test_client:output_1", "system:playback_1"
        )

        assert result is True
        mock_jack_client.disconnect.assert_called_once_with(
            "test_client:output_1", "system:playback_1"
        )

    def test_disconnect_by_name_jack_error(self, jack_manager, mock_jack_client):
        """Test disconnecting JACK ports with JACK error."""
        mock_jack_client.disconnect.side_effect = jack.JackError("Port not found")

        result = jack_manager.disconnect_by_name(
            "test_client:output_1", "system:playback_1"
        )

        assert result is False

    def test_disconnect_by_name_unexpected_error(self, jack_manager, mock_jack_client):
        """Test disconnecting JACK ports with unexpected error."""
        mock_jack_client.disconnect.side_effect = Exception("Unexpected error")

        result = jack_manager.disconnect_by_name(
            "test_client:output_1", "system:playback_1"
        )

        assert result is False

    def test_disconnect_by_name_no_client(self):
        """Test disconnecting JACK ports when client is not initialized."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.side_effect = jack.JackError("JACK server not running")

            manager = JackConnectionManager("test_client")
            result = manager.disconnect_by_name("source:output", "dest:input")

            assert result is False

    def test_get_connections_success(self, jack_manager, mock_jack_client):
        """Test getting connections for a port successfully."""
        connections = jack_manager.get_connections("test_port")

        expected_connections = ["system:playback_1", "system:playback_2"]
        assert connections == expected_connections

        mock_jack_client.get_ports.assert_called_once_with(name_pattern="^test_port$")
        mock_jack_client.get_all_connections.assert_called_once()

    def test_get_connections_port_not_found(self, jack_manager, mock_jack_client):
        """Test getting connections for a port that doesn't exist."""
        mock_jack_client.get_ports.return_value = []  # No ports found

        connections = jack_manager.get_connections("nonexistent_port")

        assert connections == []

    def test_get_connections_jack_error(self, jack_manager, mock_jack_client):
        """Test getting connections with JACK error."""
        mock_jack_client.get_ports.side_effect = jack.JackError("Connection lost")

        connections = jack_manager.get_connections("test_port")

        assert connections == []

    def test_get_connections_unexpected_error(self, jack_manager, mock_jack_client):
        """Test getting connections with unexpected error."""
        mock_jack_client.get_ports.side_effect = Exception("Unexpected error")

        connections = jack_manager.get_connections("test_port")

        assert connections == []

    def test_get_connections_no_client(self):
        """Test getting connections when client is not initialized."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.side_effect = jack.JackError("JACK server not running")

            manager = JackConnectionManager("test_client")
            connections = manager.get_connections("test_port")

            assert connections == []

    def test_is_connected_true(self, jack_manager):
        """Test is_connected returns True when ports are connected."""
        with patch.object(
            jack_manager,
            "get_connections",
            return_value=["dest:input", "other:port"],
        ):
            result = jack_manager.is_connected("source:output", "dest:input")

            assert result is True

    def test_is_connected_false(self, jack_manager):
        """Test is_connected returns False when ports are not connected."""
        with patch.object(
            jack_manager,
            "get_connections",
            return_value=["other:port1", "other:port2"],
        ):
            result = jack_manager.is_connected("source:output", "dest:input")

            assert result is False

    def test_is_connected_no_connections(self, jack_manager):
        """Test is_connected returns False when no connections exist."""
        with patch.object(jack_manager, "get_connections", return_value=[]):
            result = jack_manager.is_connected("source:output", "dest:input")

            assert result is False

    def test_del_cleanup(self, mock_jack_client):
        """Test cleanup on deletion."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.return_value = mock_jack_client

            manager = JackConnectionManager("test_client")
            del manager

            mock_jack_client.close.assert_called_once()

    def test_del_cleanup_with_error(self, mock_jack_client):
        """Test cleanup on deletion with error."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_jack_client.close.side_effect = Exception("Close error")
            mock_client_class.return_value = mock_jack_client

            manager = JackConnectionManager("test_client")
            del manager  # Should not raise exception

            mock_jack_client.close.assert_called_once()

    def test_del_cleanup_no_client(self):
        """Test cleanup on deletion when client is None."""
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.side_effect = jack.JackError("JACK server not running")

            manager = JackConnectionManager("test_client")
            del manager  # Should not raise exception

    def test_integration_workflow(self, mock_jack_client):
        """
        Test a complete workflow: get ports, connect, check connection,
        disconnect.
        """
        with patch(
            "cuemsengine.players.JackConnectionManager.jack.Client"
        ) as mock_client_class:
            mock_client_class.return_value = mock_jack_client

            manager = JackConnectionManager("test_client")

            # Get available ports
            ports = manager.get_ports()
            assert len(ports) == 4

            # Connect two ports
            result = manager.connect_by_name(
                "test_client:output_1", "system:playback_1"
            )
            assert result is True

            # Check if connected
            is_connected = manager.is_connected(
                "test_client:output_1", "system:playback_1"
            )
            assert is_connected is True

            # Disconnect
            result = manager.disconnect_by_name(
                "test_client:output_1", "system:playback_1"
            )
            assert result is True


# ---------------------------------------------------------------------------
# 1amfwm7mmq0: one request at a time on the shared JACK client.
#
# jaen, 2026-12-04: the node-engine died with SIGSEGV when seven audio cues
# armed at once on one AudioMixer's JackConnectionManager. Its jack.Client is
# shared by every thread with no lock: two requests on one client cross their
# replies (C1, and the 19:03 hang on test3), a reset closes the client under
# another thread's call (C2, the SIGSEGV), and an edge that already exists
# (EEXIST) was taken for a dead client and reset it (C3). These tests run the
# manager against tests/jack_fake.py, which counts what libjack would do
# instead of crashing.
# ---------------------------------------------------------------------------

CLIENT = "cuemsengine.players.JackConnectionManager.jack.Client"
OUT = ("pl:out0", "pl:out1")
INP = ("mix:in0", "mix:in1")
BOGUS = ("nobody:out", "nobody:in")


@pytest.fixture
def world():
    w = World(ports=OUT + INP)
    with patch(CLIENT, new=w.client):
        yield w
    w.release()


@pytest.fixture
def short_wait():
    """T = 0.3 s instead of 5 s (the plan's D4 b), so the tests stay fast."""
    with patch.object(JCM, "LOCK_WAIT_S", 0.3, create=True):
        yield 0.3


@pytest.fixture
def log():
    with patch.object(JCM, "Logger") as logger:
        yield logger


def _errors(log):
    return log.error.call_count


class TestOneRequestAtATime:
    def test_threads_never_meet_inside_the_client(self, world):
        """C1 + C2: 8 threads connect, disconnect, query and fail (bogus ports
        drive the reset path); never two inside a client, never a call on a
        closed client, never a client closed twice."""
        world.delay = 0.001
        jcm = JackConnectionManager("jcm_test")
        stop = time.monotonic() + 1.5

        def worker(seed):
            rnd = random.Random(seed)
            while time.monotonic() < stop:
                r = rnd.random()
                src, dst = rnd.choice(OUT), rnd.choice(INP)
                if r < 0.15:
                    src, dst = BOGUS
                if r < 0.45:
                    jcm.connect_by_name(src, dst)
                elif r < 0.7:
                    jcm.disconnect_by_name(src, dst)
                elif r < 0.85:
                    jcm.get_connections(src)
                else:
                    jcm.port_exists(src)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert not any(t.is_alive() for t in threads)
        assert world.max_inside == 1
        assert world.after_close == 0
        assert world.double_close == 0

    def test_an_existing_edge_is_connected_and_resets_nothing(self, world):
        """C3: jaen's 'already exists (17)'. The query misses the edge (a
        graph change pending), connect says EEXIST: that is success."""
        world.edges.add((OUT[0], INP[0]))
        world.stale_edges = True
        jcm = JackConnectionManager("jcm_test")

        assert jcm.connect_by_name(OUT[0], INP[0]) is True
        assert world.ops("close") == []
        assert len(world.clients) == 1

    def test_no_is_connected_query_before_a_connect(self, world):
        """The pre-check is gone: a query sleeps 1.1 periods while a graph
        change is pending (jackd2 WaitGraphChange) and would be serialised
        under the lock for nothing."""
        jcm = JackConnectionManager("jcm_test")
        assert jcm.connect_by_name(OUT[0], INP[0]) is True
        assert world.ops("get_all_connections") == []
        assert world.ops("connect") == [(OUT[0], INP[0])]

    def test_parallel_failures_close_each_client_once(self, world):
        """C2: four threads fail at once on one client. The 18:39 and 19:19
        crashes: jack.Client.close from _reset_client while another thread
        was in it. Each client is closed once, and nothing runs on a closed
        one."""
        world.close_delay = 0.05
        world.delay = 0.01
        jcm = JackConnectionManager("jcm_test")
        barrier = threading.Barrier(4)

        def fail():
            barrier.wait()
            return jcm.connect_by_name(*BOGUS)

        threads = [threading.Thread(target=fail) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert world.double_close == 0
        assert world.after_close == 0
        assert world.max_inside == 1

    def test_a_reset_after_a_real_failure_still_retries(self, world):
        """D3: a dead handle (jackd dropped the client) is still recovered:
        reset, a fresh client, one retry."""
        jcm = JackConnectionManager("jcm_test")

        def dead(client, src, dst):
            raise jack.JackErrorCode("Error connecting (-1)", -1)

        world.connect_hooks.append(dead)
        assert jcm.connect_by_name(OUT[0], INP[0]) is True
        assert len(world.clients) == 2
        assert world.clients[0].closed == 1
        assert (OUT[0], INP[0]) in world.edges


class TestDisconnectWhatIsNotThere:
    """Scope 4: disconnect_player lists a port's edges, then disconnects them
    one by one (AudioMixer.py:645-651). A player that exits in between, or an
    edge another thread removed, must not cost a reset of the shared client."""

    def test_port_gone_is_done_without_a_call(self, world):
        jcm = JackConnectionManager("jcm_test")
        assert jcm.disconnect_by_name("gone:out0", INP[0]) is True
        assert world.ops("disconnect") == []
        assert world.ops("close") == []

    def test_absent_edge_is_done_without_a_call(self, world):
        jcm = JackConnectionManager("jcm_test")
        assert jcm.disconnect_by_name(OUT[0], INP[0]) is True
        assert world.ops("disconnect") == []
        assert world.ops("close") == []

    def test_present_edge_is_disconnected(self, world):
        world.edges.add((OUT[0], INP[0]))
        jcm = JackConnectionManager("jcm_test")
        assert jcm.disconnect_by_name(OUT[0], INP[0]) is True
        assert (OUT[0], INP[0]) not in world.edges

    def test_a_port_name_with_regex_characters_is_matched_literally(self, world):
        """Change review (codex): jack_get_ports takes a regular expression;
        "Player (1):out" must find itself, or its edge is never removed."""
        world.ports |= {"Player (1):out", "a.b:out"}
        world.edges |= {("Player (1):out", INP[0]), ("a.b:out", INP[1])}
        jcm = JackConnectionManager("jcm_test")
        assert jcm.port_exists("Player (1):out") is True
        assert jcm.port_exists("axb:out") is False
        assert jcm.get_connections("Player (1):out") == [INP[0]]
        assert jcm.disconnect_by_name("Player (1):out", INP[0]) is True
        assert jcm.disconnect_by_name("a.b:out", INP[1]) is True
        assert world.edges.isdisjoint({("Player (1):out", INP[0]), ("a.b:out", INP[1])})

    def test_failed_query_is_a_failure_never_done(self, world):
        """The query that cannot tell (crossed reply): the normal failure
        path, reset and one retry; never True."""
        world.edges.add((OUT[0], INP[0]))
        world.query_fails = True
        jcm = JackConnectionManager("jcm_test")
        assert jcm.disconnect_by_name(OUT[0], INP[0]) is False
        assert world.clients[0].closed == 1
        assert (OUT[0], INP[0]) in world.edges


class TestBoundedWait:
    """Scope 5 / D4 b: a call waits for the client at most T, then gives up.
    One ERROR per hold, then fail fast while that hold lasts; nothing is
    reset; calls work again once the holder returns."""

    @staticmethod
    def _hold(world, jcm):
        """A connect stuck inside libjack, on its own thread."""
        world.wedge()
        holder = threading.Thread(
            target=jcm.connect_by_name, args=(OUT[0], INP[0]), daemon=True
        )
        holder.start()
        assert world.wedged.wait(2)
        return holder

    def test_give_up_after_T_then_fail_fast(self, world, short_wait, log):
        jcm = JackConnectionManager("jcm_test")
        holder = self._hold(world, jcm)
        try:
            ok, took = run_within(lambda: (jcm.port_exists(OUT[1]), jcm.busy()), 3)
            assert ok == (False, True)
            assert short_wait * 0.8 <= took < short_wait + 0.5

            ok, took = run_within(
                lambda: (jcm.connect_by_name(OUT[1], INP[1]), jcm.busy()), 3
            )
            assert ok == (False, True)
            assert took < 0.1

            ok, took = run_within(lambda: (jcm.get_connections(OUT[0]), jcm.busy()), 3)
            assert ok == ([], True)
            assert took < 0.1

            assert _errors(log) == 1
            assert world.ops("close") == []
        finally:
            world.release()
        holder.join(2)
        assert not holder.is_alive()
        # The hold has ended: its marker no longer blocks anyone.
        ok, took = run_within(
            lambda: (jcm.connect_by_name(OUT[1], INP[1]), jcm.busy()), 3
        )
        assert ok == (True, False)
        assert took < 0.1
        assert (OUT[1], INP[1]) in world.edges
        assert world.max_inside == 1

    def test_the_holders_nested_retry_ignores_the_marker(self, world, short_wait, log):
        """The holder's first attempt fails slowly (a dead handle); a waiter
        gives up meanwhile and marks the hold stuck. The holder's reset and
        retry are its own nested calls: they go on and succeed."""
        jcm = JackConnectionManager("jcm_test")

        def slow_dead(client, src, dst):
            time.sleep(short_wait + 0.4)
            raise jack.JackErrorCode("Error connecting (-1)", -1)

        world.connect_hooks.append(slow_dead)
        result = {}
        holder = threading.Thread(
            target=lambda: result.setdefault("ok", jcm.connect_by_name(OUT[0], INP[0])),
            daemon=True,
        )
        holder.start()
        time.sleep(0.05)
        ok, _ = run_within(lambda: jcm.port_exists(OUT[1]), 3)
        assert ok is False  # gave up and marked the hold
        holder.join(3)
        assert not holder.is_alive()
        assert result["ok"] is True
        assert (OUT[0], INP[0]) in world.edges
        assert _errors(log) == 1

    def test_an_uncontended_call_does_not_wait(self, world, short_wait):
        jcm = JackConnectionManager("jcm_test")
        ok, took = run_within(
            lambda: (jcm.connect_by_name(OUT[0], INP[0]), jcm.busy()), 3
        )
        assert ok == (True, False)
        assert took < 0.1

    def test_busy_outlives_the_hold_it_gave_up_on(self, world, short_wait, log):
        """Change review (codex): the holder may return between a call giving
        up and its caller asking busy(). The answer belongs to the caller's
        thread: still True until that thread's next call."""
        jcm = JackConnectionManager("jcm_test")
        holder = self._hold(world, jcm)

        def caller():
            first = jcm.port_exists(OUT[1])
            world.release()
            holder.join(2)
            after_release = jcm.busy()
            second = jcm.port_exists(OUT[1])
            return first, after_release, second, jcm.busy()

        try:
            got, _ = run_within(caller, 3)
        finally:
            world.release()
        assert got == (False, True, True, False)

    def test_busy_is_per_thread(self, world, short_wait, log):
        """A thread whose own calls got through is not busy because another
        thread gave up."""
        jcm = JackConnectionManager("jcm_test")
        assert jcm.port_exists(OUT[1]) is True
        holder = self._hold(world, jcm)
        try:
            got, _ = run_within(lambda: (jcm.port_exists(OUT[1]), jcm.busy()), 3)
            assert got == (False, True)
            assert jcm.busy() is False
        finally:
            world.release()


class TestStallKnobAndSlowHold:
    def test_the_stall_knob_holds_the_client_and_warns(self, world, log):
        """AC6 c's rig hook: the connect holds the client (others wait), and
        a hold past SLOW_HOLD_S logs one WARNING with its duration."""
        jcm = JackConnectionManager("jcm_test")
        with (
            patch.object(JCM.test_knobs, "jack_stall_s", side_effect=[0.4, None]),
            patch.object(JCM, "SLOW_HOLD_S", 0.2),
        ):
            holder = threading.Thread(
                target=jcm.connect_by_name, args=(OUT[0], INP[0]), daemon=True
            )
            holder.start()
            time.sleep(0.1)
            ok, took = run_within(lambda: jcm.port_exists(OUT[1]), 3)
            holder.join(2)
        assert ok is True
        assert took >= 0.2
        slow = [c for c in log.warning.call_args_list if "held" in str(c)]
        assert len(slow) == 1
        assert (OUT[0], INP[0]) in world.edges
