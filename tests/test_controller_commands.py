# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

"""Tests for ControllerEngine cleanup consolidation and new commands.

Tests _clear_playback_state(), refactored load_project/stop_script,
and new get_project_status/unload_project/handle_editor_command dict returns.
"""

from os import environ
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, PropertyMock, patch

import pytest


def _floor():
    """The GO lead floor (869feynrj step 3): imported lazily, like the engine."""
    from cuemsengine.cues.go_lead import GO_LEAD_FLOOR_MS

    return GO_LEAD_FLOOR_MS


def _standby_cue(cue_id="cue-a"):
    """A lone ``pause`` cue: the standby cue a GO starts, with none behind."""
    return SimpleNamespace(
        id=cue_id, enabled=True, post_go="pause", target=None, _target_object=None
    )


@pytest.fixture(autouse=True)
def set_config_path():
    """Point CUEMS_CONF_PATH at test XML files."""
    test_conf_path = Path(__file__).parent / ".." / "dev" / "test_xml_files"
    environ["CUEMS_CONF_PATH"] = str(test_conf_path)


@pytest.fixture
def controller():
    """Create a minimal ControllerEngine with all heavy deps mocked out."""
    with (
        patch("cuemsengine.core.BaseEngine.ConfigManager") as MockCM,
        patch(
            "cuemsengine.core.BaseEngine.BaseEngine.get_controller_ip",
            return_value="localhost",
        ),
    ):

        mock_cm_instance = MockCM.return_value
        mock_cm_instance.node_conf = {
            "uuid": "test-controller-uuid",
            "mtc_port": "MTC_MIDI_PORT",
        }
        mock_cm_instance.library_path = str(
            Path(__file__).parent / ".." / "dev" / "test_xml_files"
        )
        mock_cm_instance.tmp_path = "/tmp"

        from cuemsengine.ControllerEngine import ControllerEngine

        engine = ControllerEngine(with_mtc=False)

        # Mock communications_thread for _broadcast_status and
        # _forward_command_to_nodes
        engine.communications_thread = Mock()
        engine.communications_thread.broadcast_osc = Mock()
        engine.communications_thread.nng_hub = Mock()

        yield engine

        engine.stop()


# ─── _clear_playback_state ───────────────────────────────────────────────


class TestClearPlaybackState:
    def test_clears_broadcast_timestamps(self, controller):
        controller._cue_broadcast_timestamps = {"cue1": 1.0, "cue2": 2.0}
        controller._clear_playback_state()
        assert controller._cue_broadcast_timestamps == {}

    def test_resets_last_timecode_second(self, controller):
        controller._last_timecode_second = 42
        controller._clear_playback_state()
        assert controller._last_timecode_second == -1

    def test_broadcasts_timecode_zero(self, controller):
        controller._clear_playback_state()
        controller.communications_thread.broadcast_osc.assert_any_call(
            "/engine/status/timecode", 0
        )

    # 1amfwm7k6dv: armed, the standby cue and "stop the timecode" are decided
    # by the load, the STOP or the unload in its hold of _standby_lock;
    # _clear_playback_state, outside the hold, only brings the MTC master to
    # that decision.
    def test_a_stop_sets_armed_no(self, controller):
        controller.set_status("running", "yes")
        controller.set_status("armed", "yes")
        controller.stop_script("stop")
        assert controller.get_status("armed") == "no"

    def test_an_unload_clears_nextcue(self, controller):
        controller.set_status("nextcue", "some-cue-id")
        controller.unload_project(None)
        assert controller.get_status("nextcue") == ""

    def test_stops_timecode_once_a_stop_is_decided(self, controller):
        with patch.object(controller, "stop_timecode") as mock_stop_tc:
            controller._clear_playback_state()
            mock_stop_tc.assert_not_called()
            with controller._standby_lock:
                controller._want_timecode("stop")
            controller._clear_playback_state()
            controller._clear_playback_state()
            mock_stop_tc.assert_called_once()


# ─── stop_script refactored ─────────────────────────────────────────────


class TestStopScriptRefactored:
    def test_stop_when_not_running_returns_none(self, controller):
        controller.set_status("running", "no")
        result = controller.stop_script("stop")
        assert result is None

    def test_stop_calls_clear_playback_state(self, controller):
        controller.set_status("running", "yes")
        with (
            patch.object(controller, "_clear_playback_state") as mock_clear,
            patch.object(controller, "_forward_command_to_nodes"),
        ):
            controller.stop_script("stop")
            mock_clear.assert_called_once()

    def test_stop_sets_running_no(self, controller):
        controller.set_status("running", "yes")
        with patch.object(controller, "_forward_command_to_nodes"):
            controller.stop_script("stop")
        assert controller.get_status("running") == "no"

    def test_stop_nulls_go_offset(self, controller):
        controller.set_status("running", "yes")
        controller.go_offset = 12345
        with patch.object(controller, "_forward_command_to_nodes"):
            controller.stop_script("stop")
        assert controller.go_offset is None

    def test_stop_resets_cue_status_values_to_zero(self, controller):
        controller.set_status("running", "yes")
        controller.cue_status = {"cue1": 50, "cue2": 100, "cue3": 1}
        with patch.object(controller, "_forward_command_to_nodes"):
            controller.stop_script("stop")
        assert all(v == 0 for v in controller.cue_status.values())
        # Keys must be preserved
        assert set(controller.cue_status.keys()) == {"cue1", "cue2", "cue3"}

    def test_stop_forwards_stop_to_nodes(self, controller):
        controller.set_status("running", "yes")
        with patch.object(controller, "_forward_command_to_nodes") as mock_fwd:
            controller.stop_script("stop")
            # 1amfwm7k6dv: the STOP names the standby cue and its load, and
            # carries flags; no script: none of the three.
            mock_fwd.assert_called_once_with(
                "/engine/command/stop",
                "stop",
                extra={"standby": "", "load": None, "flags": {}},
            )

    def test_stop_returns_true(self, controller):
        controller.set_status("running", "yes")
        with patch.object(controller, "_forward_command_to_nodes"):
            result = controller.stop_script("stop")
        assert result is True


# ─── get_project_status ──────────────────────────────────────────────────


UUID_A = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _loaded_script(uuid=UUID_A, unix_name="my_show"):
    """A script mock standing in for a loaded project.

    unix_name is always set explicitly: a bare Mock auto-vivifies the
    attribute into a truthy Mock, so str(...) would yield a repr instead of
    the empty string the code is supposed to produce when it is absent.
    """
    script = Mock()
    script.id = uuid
    script.unix_name = unix_name
    return script


class TestGetProjectStatus:
    def test_returns_none_when_not_running(self, controller):
        controller.set_status("running", "no")
        result = controller.get_project_status(None)
        assert result == {
            "status": "none",
            "project_uuid": "",
            "project_unix_name": "",
        }

    def test_returns_none_when_no_script(self, controller):
        controller.set_status("running", "no")
        controller.script = None
        result = controller.get_project_status(None)
        assert result == {
            "status": "none",
            "project_uuid": "",
            "project_unix_name": "",
        }

    def test_returns_running_with_uuid(self, controller):
        controller.set_status("running", "yes")
        controller.script = _loaded_script()
        result = controller.get_project_status(None)
        assert result == {
            "status": "running",
            "project_uuid": UUID_A,
            "project_unix_name": "my_show",
        }

    def test_loaded_but_not_playing_returns_loaded(self, controller):
        """A loaded, stopped project is 'loaded' — not 'none'.

        This is the whole point of 869dr2kzh: before it, this case was
        indistinguishable from having no project at all, while
        /engine/status/load went on naming the project.
        """
        controller.set_status("running", "no")
        controller.set_status("load", "my_show")
        controller.script = _loaded_script()
        result = controller.get_project_status(None)
        assert result == {
            "status": "loaded",
            "project_uuid": UUID_A,
            "project_unix_name": "my_show",
        }

    def test_script_without_load_status_is_none(self, controller):
        """Window 1: mid-load, the script is gone but `load` may lag."""
        controller.set_status("running", "no")
        controller.set_status("load", "")
        controller.script = _loaded_script()
        result = controller.get_project_status(None)
        assert result["status"] == "none"

    def test_load_status_without_script_is_none(self, controller):
        """Window 2: a failed load leaves no script; never claim 'loaded'."""
        controller.set_status("running", "no")
        controller.set_status("load", "my_show")
        controller.script = None
        result = controller.get_project_status(None)
        assert result == {
            "status": "none",
            "project_uuid": "",
            "project_unix_name": "",
        }

    def test_running_wins_over_loaded(self, controller):
        controller.set_status("running", "yes")
        controller.set_status("load", "my_show")
        controller.script = _loaded_script()
        assert controller.get_project_status(None)["status"] == "running"

    def test_script_without_unix_name_does_not_break_status(self, controller):
        """unix_name is bolted on by load_project, not a CuemsScript field."""
        controller.set_status("running", "no")
        controller.set_status("load", "my_show")
        script = Mock(spec=["id"])
        script.id = UUID_A
        controller.script = script
        result = controller.get_project_status(None)
        assert result == {
            "status": "loaded",
            "project_uuid": UUID_A,
            "project_unix_name": "",
        }

    def test_running_without_script_degrades_to_none(self, controller):
        """A status other than 'none' must always carry a uuid.

        running=yes with no script should be unreachable — load and unload
        both refuse while running — but if it happens, the reply must not
        offer a 'running' the client cannot act on.
        """
        controller.set_status("running", "yes")
        controller.script = None
        result = controller.get_project_status(None)
        assert result == {
            "status": "none",
            "project_uuid": "",
            "project_unix_name": "",
        }

    def test_uuid_is_coerced_to_str(self, controller):
        """CuemsScript.id is a Uuid, and the editor serialises this to JSON."""

        class FakeUuid:
            def __str__(self):
                return UUID_A

        controller.set_status("running", "no")
        controller.set_status("load", "my_show")
        controller.script = _loaded_script(uuid=FakeUuid())
        result = controller.get_project_status(None)
        assert result["project_uuid"] == UUID_A
        assert isinstance(result["project_uuid"], str)


# ─── load_project clears the load status ────────────────────────────────


class TestLoadProjectClearsLoadStatus:
    """`load` must die with self.script, not survive it.

    Until 869dr2kzh, load_project dropped the script before validating the
    new project but never touched `load`, so a failed load left the engine
    holding no project while /engine/status/load still named the previous
    one — a lie the transport bar printed and power-bridge's project_loaded()
    believed.
    """

    def test_failed_config_load_clears_load_status(self, controller):
        controller.set_status("running", "no")
        controller.set_status("load", "previous_show")
        controller.script = _loaded_script(unix_name="previous_show")
        controller.cm.load_project_config.side_effect = Exception("boom")

        with patch.object(controller, "error_to_editor"):
            assert controller.load_project("new_show") is False

        assert controller.get_status("load") == ""
        assert controller.get_project_status(None)["status"] == "none"

    def test_failed_script_read_clears_load_status(self, controller):
        controller.set_status("running", "no")
        controller.set_status("load", "previous_show")
        controller.script = _loaded_script(unix_name="previous_show")

        with (
            patch.object(controller, "read_script", side_effect=Exception("boom")),
            patch.object(controller, "error_to_editor"),
        ):
            assert controller.load_project("new_show") is False

        assert controller.get_status("load") == ""
        assert controller.get_project_status(None)["status"] == "none"

    def test_deploy_only_clears_load_status(self, controller):
        """deploy_only drops the script too, so it must drop the name."""
        controller.set_status("running", "no")
        controller.set_status("load", "previous_show")
        controller.script = _loaded_script(unix_name="previous_show")

        assert controller.load_project("new_show", deploy_only=True) is True

        assert controller.get_status("load") == ""
        assert controller.get_project_status(None)["status"] == "none"

    def test_refused_load_while_running_leaves_load_status_alone(self, controller):
        """The running guard returns before anything is cleared.

        Never auto-stop a running project — and never quietly forget which
        project is playing either.
        """
        controller.set_status("running", "yes")
        controller.set_status("load", "playing_show")

        assert controller.load_project("new_show") is False

        assert controller.get_status("load") == "playing_show"


# ─── unload_project ─────────────────────────────────────────────────────


class TestUnloadProject:
    def test_rejects_when_running(self, controller):
        controller.set_status("running", "yes")
        with pytest.raises(RuntimeError, match="Cannot unload while running"):
            controller.unload_project(None)

    def test_calls_clear_playback_state(self, controller):
        controller.set_status("running", "no")
        with (
            patch.object(controller, "_clear_playback_state") as mock_clear,
            patch.object(controller, "_forward_command_to_nodes"),
        ):
            controller.unload_project(None)
            mock_clear.assert_called_once()

    def test_calls_reset_script(self, controller):
        controller.set_status("running", "no")
        with (
            patch.object(controller, "reset_script") as mock_reset,
            patch.object(controller, "_forward_command_to_nodes"),
        ):
            controller.unload_project(None)
            mock_reset.assert_called_once()

    def test_clears_cue_status(self, controller):
        controller.set_status("running", "no")
        controller.cue_status = {"cue1": 0, "cue2": 100}
        with patch.object(controller, "_forward_command_to_nodes"):
            controller.unload_project(None)
        assert controller.cue_status == {}

    def test_clears_load_status(self, controller):
        controller.set_status("running", "no")
        controller.set_status("load", "my_project")
        with patch.object(controller, "_forward_command_to_nodes"):
            controller.unload_project(None)
        assert controller.get_status("load") == ""

    def test_forwards_unload_to_nodes(self, controller):
        """Nodes get a real unload, not a STOP: a STOP re-arms the project
        they still hold (869fh8kef)."""
        controller.set_status("running", "no")
        with patch.object(controller, "_forward_command_to_nodes") as mock_fwd:
            controller.unload_project(None)
            mock_fwd.assert_called_once_with("/engine/command/unload", None)

    def test_removes_show_lock(self, controller):
        controller.set_status("running", "no")
        with (
            patch.object(controller, "_forward_command_to_nodes"),
            patch.object(controller, "remove_show_lock_file") as mock_rm,
        ):
            controller.unload_project(None)
            mock_rm.assert_called_once()

    def test_returns_true(self, controller):
        controller.set_status("running", "no")
        with patch.object(controller, "_forward_command_to_nodes"):
            result = controller.unload_project(None)
        assert result is True


# ─── handle_editor_command dict returns ──────────────────────────────────


class TestHandleEditorCommandDictReturn:
    def test_dict_return_passed_as_value(self, controller):
        """
        When command returns a dict, confirm_to_editor gets that dict as value.
        """
        with (
            patch.object(controller, "confirm_to_editor") as mock_confirm,
            patch.object(controller, "set_editor_request"),
        ):
            controller.handle_editor_command("project_status", None, context="ctx")
            mock_confirm.assert_called_once()
            call_kwargs = mock_confirm.call_args
            # value should be a dict, not 'OK'
            assert isinstance(call_kwargs[1]["value"], dict)
            assert call_kwargs[1]["type"] == "project_status"

    def test_bool_return_sends_ok(self, controller):
        """When command returns True (bool), confirm_to_editor gets 'OK'."""
        controller.set_status("running", "no")
        with (
            patch.object(controller, "confirm_to_editor") as mock_confirm,
            patch.object(controller, "set_editor_request"),
            patch.object(controller, "_forward_command_to_nodes"),
        ):
            controller.handle_editor_command("project_unload", None, context="ctx")
            mock_confirm.assert_called_once()
            assert mock_confirm.call_args[1]["value"] == "OK"

    def test_unknown_command_raises(self, controller):
        with pytest.raises(ValueError, match="not recognized"):
            controller.handle_editor_command("nonexistent_command", None)

    def test_project_status_in_command_dict(self, controller):
        """project_status must be in command_dict and callable."""
        with (
            patch.object(controller, "confirm_to_editor"),
            patch.object(controller, "set_editor_request"),
        ):
            # Should not raise
            controller.handle_editor_command("project_status", None)

    def test_project_unload_in_command_dict(self, controller):
        """project_unload must be in command_dict and callable."""
        controller.set_status("running", "no")
        with (
            patch.object(controller, "confirm_to_editor"),
            patch.object(controller, "set_editor_request"),
            patch.object(controller, "_forward_command_to_nodes"),
        ):
            controller.handle_editor_command("project_unload", None)


# ─── go_script GO anchor ─────────────────────────────────────────────────


class TestGoScriptAnchor:
    """go_script must ship the controller's own GO instant to nodes, instead
    of letting each node read its own MTC whenever it happens to execute the
    command.

    Badajoz, 2026-09-25: node02's setnextcue pre-arm held _command_lock for
    ~500ms; by the time its go() ran, its own MTC read ~520ms later than the
    other two boxes', so it anchored its whole Auto-continue chain late.
    MTC-following cannot correct a wrong anchor -- only sharing one fixes it.
    """

    def _armed(self, controller):
        controller.set_status("armed", "yes")
        controller.script = Mock()
        # 1amfwm7k6dv: a GO starts the controller's standby cue and names it.
        controller._standby = _standby_cue()
        controller._load_token = "load-1"

    def test_does_not_forward_when_not_armed(self, controller):
        controller.set_status("armed", "no")
        controller.script = Mock()
        with patch.object(controller, "_forward_command_to_nodes") as mock_fwd:
            controller.go_script(None)
            mock_fwd.assert_not_called()

    def test_does_not_forward_when_no_script(self, controller):
        controller.set_status("armed", "yes")
        controller.script = None
        with patch.object(controller, "_forward_command_to_nodes") as mock_fwd:
            controller.go_script(None)
            mock_fwd.assert_not_called()

    def test_forwards_go_mtc_ms_when_mtc_present(self, controller):
        """869feynrj §4.5b-d, D11: the anchor is led -- MTC + L (the floor
        here: no node reported a latency) ceiled to the next 40 ms frame --
        and lead_ms rides along."""
        from cuemsengine.cues.go_lead import GO_LEAD_FLOOR_MS, ceil_frame

        self._armed(controller)
        controller.mtc_listener = Mock()
        controller.mtc_listener.main_tc.milliseconds_exact = 79240.0
        controller.mtc_listener.interpolated_ms.return_value = 79241.0
        controller.mtc_listener.is_receiving.return_value = True
        with patch.object(controller, "_forward_command_to_nodes") as mock_fwd:
            controller.go_script(None)
            mock_fwd.assert_called_once_with(
                "/engine/command/go",
                {
                    "go_mtc_ms": ceil_frame(79241.0 + GO_LEAD_FLOOR_MS),
                    "lead_ms": GO_LEAD_FLOOR_MS,
                    "run_seq": controller._run_seq,
                    "cue": "cue-a",
                    "next": "",
                },
                extra={"load": "load-1"},
            )

    def test_forwards_only_run_seq_when_mtc_listener_is_none(self, controller):
        """The `controller` fixture builds with_mtc=False -- mtc_listener is
        None, the only reachable no-MTC case in production (go_script already
        refuses unless armed=="yes", and MTC runs by the time a project can be
        armed).

        The GO value is always a dict now (869fc8ytz): it carries the run
        counter that cross-node follows are checked against. The caller's
        own value is dropped -- nodes never read it; they only read the
        anchor, and fall back to their own MTC when it is absent."""
        self._armed(controller)
        assert controller.mtc_listener is None
        with patch.object(controller, "_forward_command_to_nodes") as mock_fwd:
            controller.go_script("complex_test")
            mock_fwd.assert_called_once_with(
                "/engine/command/go",
                {
                    "run_seq": controller._run_seq,
                    "lead_ms": _floor(),
                    "cue": "cue-a",
                    "next": "",
                },
                extra={"load": "load-1"},
            )

    def test_forwards_only_run_seq_for_none_value_without_mtc(self, controller):
        self._armed(controller)
        assert controller.mtc_listener is None
        with patch.object(controller, "_forward_command_to_nodes") as mock_fwd:
            controller.go_script(None)
            mock_fwd.assert_called_once_with(
                "/engine/command/go",
                {
                    "run_seq": controller._run_seq,
                    "lead_ms": _floor(),
                    "cue": "cue-a",
                    "next": "",
                },
                extra={"load": "load-1"},
            )

    def test_forwards_original_value_when_controller_mtc_is_dead(self, controller):
        """test2, 2026-09-25: the controller's listener never opened a port
        (python-rtmidi missing from a bad build), read 0.0 at GO, and every
        node accepted 0.0 as the anchor -- 4.48s late. A listener that is
        present but not receiving must not be trusted: send the GO without
        an anchor, so each node falls back to its own MTC (pre-fix
        behaviour). The run counter still goes out (869fc8ytz)."""
        self._armed(controller)
        controller.mtc_listener = Mock()
        controller.mtc_listener.main_tc.milliseconds_exact = 0.0
        controller.mtc_listener.is_receiving.return_value = False
        with patch.object(controller, "_forward_command_to_nodes") as mock_fwd:
            controller.go_script(None)
            mock_fwd.assert_called_once_with(
                "/engine/command/go",
                {
                    "run_seq": controller._run_seq,
                    "lead_ms": _floor(),
                    "cue": "cue-a",
                    "next": "",
                },
                extra={"load": "load-1"},
            )
