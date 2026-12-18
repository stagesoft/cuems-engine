# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

import os
import pwd
import shutil
import signal
import subprocess
from functools import partial
from threading import RLock
from time import monotonic, sleep
from typing import Callable

from cuemsutils.cues import AudioCue
from cuemsutils.cues.Cue import Cue
from cuemsutils.log import Logger

from ..tools.display_conf import is_unplugged
from ..tools.PortHandler import PORT_HANDLER
from .AudioMixer import AudioMixer, MixerClient, start_audio_mixer
from .AudioPlayer import AudioClient, AudioPlayer, start_audio_output
from .DmxPlayer import DmxClient, DmxPlayer, start_dmx_player
from .GradientClient import GradientClient
from .LoopPeriods import LoopPeriodCache
from .Player import Player
from .StartGate import START_GATE
from .VideoCaps import read_videocomposer_caps
from .VideoPlayer import VideoClient, VideoOutput

DEFAULT_MEDIA_FOLDER = "/opt/cuems_library/media/"


def _process_exited(player) -> bool:
    """True once a player's subprocess has exited (killed or crashed).

    False while it runs, and False for a player with no process yet. A
    poll() racing the player's own reader thread can only report a dead
    process as still alive, which the next check corrects.
    """
    process = getattr(player, "p", None)
    return process is not None and process.poll() is not None


def _positive_int(value) -> bool:
    """A stored dimension or size is usable: a positive int (not a bool)."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


# ---------------------------
# Orphan sweeps (869evtdf7)
# ---------------------------
# Killing the players a previous engine left behind is hygiene, not a
# precondition: nothing here may raise into the caller. An exception from the
# audioplayer sweep used to abort a project load half-way through its teardown
# (old project torn down, new one never armed), and one from the mixer sweep
# left the node without a mixer.

#
# The sweeps list only processes of the engine's own user (as the node-engine
# unit's own `pkill -u cuems` does): JACK is a per-user server, so another
# user's process cannot hold a client name on ours, and killing it would only
# get EPERM. The audioplayer pattern is a POSIX ERE (pgrep -f matches it
# against the space-joined cmdline) anchored on argv[0], whose basename must
# be exactly the binary: the engine spawns players with argv[0] = the
# configured path, and a `tail -f …/cuems-audioplayer.log` must not be killed.
# The mixer pattern was already narrowed (869cwpkz4); its install name varies.
AUDIOPLAYER_ORPHAN_PATTERN = r"^([^ ]*/)?cuems-audioplayer( |$)"
MIXER_ORPHAN_PATTERN = "jack-volume -c"

# Basenames the orphan cleanups (these sweeps and the node-engine unit's
# ExecStartPre/ExecStopPost pkill, cuems-common) recognise, per settings.xml
# key. A configured binary with any other name escapes every cleanup.
ORPHAN_BINARY_NAMES = {
    "audioplayer": ("cuems-audioplayer",),
    "audiomixer": ("jack-volume", "cuems-jack-volume"),
    "dmxplayer": ("cuems-dmxplayer",),
}


def check_orphan_binary_names(node_conf: dict) -> list[str]:
    """Warn about configured player binaries the orphan cleanups cannot see.

    Returns the settings keys whose path basename is not a known name. A
    missing key is skipped: not every node configures every player.
    """
    unknown = []
    for key, names in ORPHAN_BINARY_NAMES.items():
        entry = node_conf.get(key) if isinstance(node_conf, dict) else None
        path = entry.get("path") if isinstance(entry, dict) else None
        if not path:
            continue
        base = os.path.basename(str(path))
        if base not in names:
            unknown.append(key)
            Logger.warning(
                f"{key}.path basename '{base}' is not one the orphan cleanup "
                f"knows ({', '.join(names)}): orphaned {key} processes from an "
                f"earlier engine run will not be cleaned up"
            )
    return unknown


def _orphan_pids(pattern: str, label: str) -> list[int]:
    """PIDs of our own user whose command line matches `pattern`
    (pgrep -u <euid> -f). Never raises.

    pgrep exits 1 when nothing matches: the normal case, silent. Any other
    non-zero exit (bad option or pattern, fatal error) is logged, so a sweep
    that stops working says so instead of going inert.
    """
    try:
        result = subprocess.run(
            ["pgrep", "-u", str(os.geteuid()), "-f", pattern],
            capture_output=True,
            text=True,
        )
    except Exception as e:
        Logger.warning(f"Orphan {label} sweep skipped: cannot run pgrep: {e!r}")
        return []
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        Logger.warning(
            f"Orphan {label} sweep skipped: pgrep failed with rc "
            f"{result.returncode}: {(result.stderr or '').strip()}"
        )
        return []
    pids = []
    for line in (result.stdout or "").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            pids.append(int(line))
        except ValueError:
            Logger.warning(f"Orphan {label} sweep: ignoring pgrep line {line!r}")
    return pids


def _pid_owner(pid: int) -> str:
    """Owner of `pid` as "name(uid)", plus the effective user when it
    differs; "?" when it cannot be read (the process may be gone)."""

    def name(uid: int) -> str:
        try:
            return f"{pwd.getpwuid(uid).pw_name}({uid})"
        except Exception:
            return f"({uid})"

    try:
        with open(f"/proc/{pid}/status") as status:
            for line in status:
                if line.startswith("Uid:"):
                    real, effective = (int(x) for x in line.split()[1:3])
                    owner = name(real)
                    if effective != real:
                        owner += f", euid {name(effective)}"
                    return owner
    except Exception:
        pass
    return "?"


def _kill_orphan(pid: int, label: str) -> None:
    """SIGKILL an orphaned `label` process. Never raises: an orphan the
    engine cannot signal is reported and left alone."""
    Logger.warning(f"Killing orphaned {label} process {pid}")
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # already gone
    except PermissionError:
        Logger.warning(
            f"Cannot kill orphaned {label} process {pid} (owner "
            f"{_pid_owner(pid)}): not permitted. Leaving it; if it holds a "
            f"JACK client name, a cue may stay silent"
        )
    except Exception as e:
        Logger.warning(f"Cannot kill orphaned {label} process {pid}: {e!r}")


class PlayerHandler:
    """
    This class is responsible for handling and generating player objects.

    It is a singleton class, so it will
    only be instantiated once.

    Holds a list of armed cues and provides methods to use them.
    """

    _instance: "PlayerHandler | None" = None

    # Instance attributes (declared for IDE/type checker support)
    _audio_output_generator: partial | None
    _audio_mixer: AudioMixer | None
    _audio_mixer_client: MixerClient | None
    _cue_players: dict[Cue, Player]
    _audio_players_by_id: dict[str, AudioPlayer]
    _dmx_player: DmxPlayer | None
    _dmx_player_client: DmxClient | None
    _player_endpoints_generator: partial | None
    _video_client: VideoClient | None
    _gradient_client: GradientClient | None
    _video_outputs: dict[str, VideoOutput]
    _audio_outputs: dict[str, dict]
    _loaded_layer_ids: set[str]
    _outputs_map: dict | None
    _lock: RLock
    _media_folder: str
    _node_uuid: str | None
    _media_dims_cache: dict
    _unrouted_warned: set

    def __new__(cls, *args, **kwargs):
        """Singleton pattern: Ensure only one instance is created"""
        if not cls._instance:
            cls._instance = super(PlayerHandler, cls).__new__(cls)

            cls._instance._audio_output_generator = None
            cls._instance._audio_mixer = None
            cls._instance._audio_mixer_client = None
            cls._instance._cue_players = {}
            cls._instance._audio_players_by_id = {}
            cls._instance._dmx_player = None
            cls._instance._dmx_player_client = None
            cls._instance._player_endpoints_generator = None
            cls._instance._video_client = None
            cls._instance._gradient_client = None
            cls._instance._video_outputs = {}
            cls._instance._audio_outputs = {}
            cls._instance._loaded_layer_ids = set()
            cls._instance._outputs_map = None
            cls._instance._lock = RLock()
            cls._instance._media_folder = DEFAULT_MEDIA_FOLDER
            cls._instance._node_uuid = None
            cls._instance._media_dims_cache = {}
            # Files whose stored dimensions were missing or stale, already
            # warned about once (cue_media_dimensions).
            cls._instance._media_dims_warned = set()
            # (cue id, output name) pairs whose "output not driven" error was
            # already logged in this load (869fgq3xv); cleared at each load.
            cls._instance._unrouted_warned = set()
            # Loop periods probed on this node (869ejxng3 D14): on disk, never
            # cleared on unload; the sidecar from the editor comes first.
            cls._instance._loop_period_cache = LoopPeriodCache()
            # The videocomposer's caps file tokens (869ejxng3 §4.2), read at
            # start and at every load (refresh_video_caps).
            cls._instance._video_caps = frozenset()
        return cls._instance

    # ---------------------------
    # Players List Management
    # ---------------------------

    def store_cue_player(self, cue: Cue, player: Player):
        """Stores a cue player"""
        with self._lock:
            self._cue_players[cue] = player

    def get_cue_player(self, cue: Cue) -> Player:
        """Gets a cue player"""
        with self._lock:
            return self._cue_players[cue]

    def audio_player(self, cue: Cue) -> AudioPlayer | None:
        """The cue's running audio player, or None (no player, not an audio
        player, or not started yet). Its ``caps`` and ``loop_ack`` are what the
        cuems-audioplayer announced on stdout (869ejxng3, plan §4.2)."""
        try:
            player = self.get_cue_player(cue)
        except (KeyError, TypeError):
            return None
        if not isinstance(player, AudioPlayer) or not player.ready.is_set():
            return None
        return player

    def live_audio_players(self) -> list[tuple]:
        """(cue, player, osc client) of every audio player whose process
        has not exited: the player table STOP walks to send its
        /cancelstart (869feynrj D10, S0-4), independent of the armed list."""
        with self._lock:
            return [
                (cue, player, getattr(cue, "_osc", None))
                for cue, player in self._cue_players.items()
                if isinstance(player, AudioPlayer) and not _process_exited(player)
            ]

    @property
    def loop_period_cache(self) -> LoopPeriodCache:
        return self._loop_period_cache

    def dmx_can_cancel(self) -> bool:
        """D25 (1amfwm7jnqf): can the dmxplayer cancel a scene it was already
        sent? No dmxplayer can today (it takes /quit /check /stoponlost
        /mtcfollow /blackout /frame /fade_time /mtc_time /start_offset only);
        ClickUp 1amfwm7jwnf defines the message. Until then a scene sent 5 s
        ahead fires, with a WARNING."""
        return False

    def cancel_dmx_scene(self, cue) -> None:
        """The cancel of a scene already sent (1amfwm7jwnf); nothing to send
        while dmx_can_cancel() is False."""
        return None

    @property
    def video_caps(self) -> frozenset:
        """What the running videocomposer can do (its caps file, §4.2)."""
        return self._video_caps

    def refresh_video_caps(self) -> frozenset:
        """Re-read the videocomposer's caps file (at start and every load)."""
        self._video_caps = read_videocomposer_caps()
        return self._video_caps

    def remove_cue_player(self, cue: Cue):
        """Removes a cue player"""
        osc_client = None
        cue_id = str(cue.id)
        with self._lock:
            try:
                player = self._cue_players.pop(cue)
            except KeyError:
                # Try to find by ID in _audio_players_by_id
                player = self._audio_players_by_id.pop(cue_id, None)
                if player is None:
                    Logger.debug(f"Cue player not found for cue {cue.id}")
                    return

            # Also remove from ID-based tracking
            self._audio_players_by_id.pop(cue_id, None)

            # 869feynrj §4.3, S0-7: the player is going away and can no longer
            # answer a /cancelstart: close its open records first, so the
            # watchdog never raises a false ERROR for it.
            START_GATE.close_records(player, f"cue {cue_id} released")

            # Save OSC client reference before clearing
            osc_client = getattr(cue, "_osc", None)
            cue._osc = None
        if isinstance(player, AudioPlayer):
            killed = self._kill_audio_player(player, osc_client, cue_id)
            # Free port AFTER process is dead to prevent concurrent arm
            # from getting a port the OS still has bound (Bug 2 fix).
            # Skip if kill failed — process still holds the port.
            if killed:
                PORT_HANDLER.remove_ports(cue)

    def reset_all(self):
        """Complete reset of PlayerHandler for testing"""
        Logger.debug("Performing complete PlayerHandler reset")
        self.reset_video_layers()
        self._video_outputs = {}
        self._cue_players = {}
        self._outputs_map = None
        with self._lock:
            self._loaded_layer_ids.clear()
            self._media_dims_cache = {}
            self._media_dims_warned = set()
            self._unrouted_warned = set()

    # ---------------------------
    # Audio Player Management
    # ---------------------------

    def set_audio_output_generator(self, path: str, args: str):
        """Sets the audio player generator"""
        Logger.info(f"Setting audio output generator to {path} {args}")
        self._audio_output_generator = partial[tuple[AudioPlayer, AudioClient]](
            start_audio_output, path=path, args=args
        )

    def set_audio_outputs(self, audio_outputs: dict[str, dict]) -> None:
        """Store audio output configs keyed by <id>."""
        self._audio_outputs = audio_outputs

    def resolve_audio_port(self, output_id: str) -> str | None:
        """Resolve an output <id> to its JACK port name (mapped_to)."""
        output = self._audio_outputs.get(output_id)
        if output:
            return output.get("mapped_to")
        return None

    def start_audio_mixer(
        self,
        audio_outputs: list,
        port: int,
        mixer_id: str,
        path: str = None,
        args: str | None = None,
    ) -> tuple[AudioMixer, MixerClient]:
        """Starts the audio mixer for this node.

        Args:
            audio_outputs: List of audio output configurations
            port: OSC port for jack-volume communication
            node_uuid: Unique identifier for this mixer node
            path: Optional path to jack-volume binary

        Returns:
            Tuple containing the AudioMixer and MixerClient instances
        """
        Logger.info(f"Starting audio mixer {mixer_id}")
        # Clean up any surviving jack-volume from a prior engine lifetime so the
        # new mixer binds "0_mixer" cleanly (avoids the JackNameNotUnique rename
        # that would leave the engine addressing a disconnected zombie).
        self.kill_orphaned_mixer_processes()
        self._audio_mixer, self._audio_mixer_client = start_audio_mixer(
            audio_outputs=audio_outputs,
            port=port,
            mixer_id=mixer_id,
            path=path,
            args=args,
        )
        return self._audio_mixer, self._audio_mixer_client

    def get_audio_mixer(self) -> AudioMixer:
        """Returns the audio mixer instance."""
        return self._audio_mixer

    def get_audio_mixer_client(self) -> MixerClient:
        """Returns the audio mixer client instance."""
        return self._audio_mixer_client

    def _kill_audio_player(
        self, player: AudioPlayer, osc_client: AudioClient, cue_id: str
    ) -> bool:
        """Helper method to kill an audio player process.

        The order is critical: disconnect JACK ports first, THEN send /quit.
        If /quit is sent first the player destroys its JACK client immediately,
        and subsequent disconnect calls hit non-existent ports which can
        corrupt
        JACK's shared-memory semaphore registry.

        Returns:
            True if the process was successfully killed (or was already dead),
            False if the process could not be killed (still alive after
            timeout).
        """
        if player is None:
            return True

        # 0. A /cancelstart sent to this player is fading it out (STOP, D10;
        #    the other stops of a playing cue, D12): the disconnect is the
        #    first hard cut, so it waits transit + one period + fade_ms +
        #    margin after that send (869feynrj §4.3, review 4 m4). Nothing to
        #    wait for when no cancel was sent (older players, idle ones).
        wait_s = START_GATE.fade_wait_s(player)
        if wait_s > 0:
            sleep(wait_s)
        START_GATE.close_records(player, f"cue {cue_id} killed")

        # 1. Disconnect player from the mixer BEFORE destroying its JACK client
        if self._audio_mixer is not None:
            try:
                uuid_slug = "".join(cue_id.split("-"))
                player_name = f"Audio_Player-{uuid_slug}"
                self._audio_mixer.disconnect_player(player_name)
                Logger.debug(f"Disconnected {player_name} from mixer")
            except Exception as e:
                Logger.warning(f"Failed to disconnect audio player from mixer: {e}")

        # 2. Send /quit OSC command to gracefully stop the player
        if osc_client is not None:
            try:
                osc_client.set_value("/quit", True)
                Logger.debug(f"Sent /quit command to audio player for cue {cue_id}")
            except Exception as e:
                Logger.warning(f"Failed to send /quit to audio player: {e}")

            # Free the random OSC local port back into the pool
            local_port = getattr(osc_client, "local_port", None)
            if local_port is not None:
                PORT_HANDLER.remove_random_port(local_port)

        # 3. Kill the subprocess and wait for the OS to release its resources.
        #    SIGKILL is near-instant; 1s timeout handles edge cases (D state).
        process_dead = True
        try:
            if player.p is not None:
                player.p.kill()
                player.p.wait(timeout=1.0)
                Logger.debug(f"Killed audio player subprocess for cue {cue_id}")
        except subprocess.TimeoutExpired:
            Logger.error(
                f"Audio player process for cue {cue_id} did not die after"
                f"SIGKILL — port may still be bound"
            )
            process_dead = False
        except Exception as e:
            Logger.warning(f"Failed to kill audio player subprocess: {e}")

        # Wait for thread to finish
        try:
            player.join(timeout=0.5)
        except Exception as e:
            Logger.warning(f"Failed to join audio player thread: {e}")

        # 4. Verify JACK has removed the dead client's ports.
        #    wait() reaps the process, which triggers JACK to unregister the
        #    client. Poll briefly to confirm ports are gone before returning.
        if process_dead and self._audio_mixer is not None:
            uuid_slug = "".join(cue_id.split("-"))
            player_name = f"Audio_Player-{uuid_slug}"
            for _ in range(10):
                if not self._audio_mixer.conn_man.port_exists(
                    f"{player_name}:outport 0"
                ):
                    break
                sleep(0.1)
            else:
                Logger.warning(f"JACK client {player_name} still has ports after kill")

        return process_dead

    def kill_all_audio_players(self):
        """Kill ALL tracked audio players - used during project cleanup"""
        with self._lock:
            players_to_kill = list(self._audio_players_by_id.items())
            self._audio_players_by_id.clear()
            # 869feynrj S0-7: every player here is about to die; its open
            # cancel records close now, not when its turn in the kill loop
            # comes (each kill can take up to ~1 s).
            for _, player in players_to_kill:
                START_GATE.close_records(player, "kill_all_audio_players")

            # Also clear audio players from _cue_players, saving the OSC
            # client so _kill_audio_player can free the random port.
            cue_players_to_remove = []
            for cue, player in self._cue_players.items():
                if isinstance(player, AudioPlayer):
                    START_GATE.close_records(player, "kill_all_audio_players")
                    osc_client = getattr(cue, "_osc", None)
                    cue._osc = None
                    cue_players_to_remove.append((cue, player, osc_client))
            for cue, player, osc_client in cue_players_to_remove:
                self._cue_players.pop(cue, None)
                players_to_kill.append((str(cue.id), player, osc_client))

        Logger.info(f"Killing {len(players_to_kill)} audio players during cleanup")
        for entry in players_to_kill:
            if len(entry) == 3:
                cue_id, player, osc_client = entry
            else:
                cue_id, player = entry
                osc_client = None
            self._kill_audio_player(player, osc_client, cue_id)

    def cleanup_zombie_jack_clients(self) -> int:
        """Scan for JACK Audio_Player clients whose processes have died.

        Enumerates all JACK ports matching Audio_Player-* and cross-references
        with tracked players in _audio_players_by_id. Unmatched ports are
        zombies left by crashed processes — disconnect them from the mixer.

        Called on project load to clear stale state from previous runs. Like
        the orphan sweeps it is hygiene, so it never raises into the load
        (869evtdf7): a JACK error skips the cleanup with a warning, and audio
        cues then fail loudly at their own arm.

        Returns:
            Number of zombie clients found and cleaned up.
        """
        if self._audio_mixer is None:
            return 0

        try:
            all_ports = self._audio_mixer.conn_man.get_ports(
                pattern="Audio_Player-.*", is_audio=True, is_output=True
            )
        except Exception as e:
            Logger.warning(
                f"JACK not reachable, zombie JACK client cleanup skipped: {e!r}"
            )
            return 0
        if not all_ports:
            return 0

        # Extract unique client names from port names (e.g.
        # "Audio_Player-abc123:outport 0" → "Audio_Player-abc123")
        jack_clients = set()
        for port_name in all_ports:
            client_name = port_name.split(":")[0]
            jack_clients.add(client_name)

        # Build set of tracked player client names
        with self._lock:
            tracked_slugs = set()
            for cue_id in self._audio_players_by_id:
                slug = "".join(cue_id.split("-"))
                tracked_slugs.add(f"Audio_Player-{slug}")

        zombies = jack_clients - tracked_slugs
        if not zombies:
            return 0

        Logger.warning(f"Found {len(zombies)} zombie JACK audio clients: {zombies}")
        for client_name in zombies:
            try:
                self._audio_mixer.disconnect_player(client_name)
                Logger.info(f"Disconnected zombie JACK client {client_name}")
            except Exception as e:
                Logger.warning(f"Failed to disconnect zombie {client_name}: {e}")

        return len(zombies)

    def kill_orphaned_audio_processes(self):
        """Kill cuems-audioplayer OS processes not tracked by this engine.

        On engine restart, previously spawned audioplayer processes survive
        because they are independent subprocesses. The new engine has no
        reference to them, so they steal JACK client names and cause silence.

        Runs in the middle of a project load, so it never raises (869evtdf7).
        """
        pids = _orphan_pids(AUDIOPLAYER_ORPHAN_PATTERN, "audioplayer")
        if not pids:
            return

        tracked_pids = set()
        with self._lock:
            for player in self._audio_players_by_id.values():
                if player and player.p:
                    tracked_pids.add(player.p.pid)

        for pid in pids:
            if pid not in tracked_pids:
                _kill_orphan(pid, "audioplayer")

    def kill_orphaned_mixer_processes(self):
        """Kill jack-volume mixer processes not tracked by this engine.

        Mirrors kill_orphaned_audio_processes for the mixer. On a node-engine
        restart the previous jack-volume survives as an independent subprocess
        and keeps the "0_mixer" JACK client name; a freshly spawned jack-volume
        then hits JackNameNotUnique and is renamed by JACK, ending up a
        disconnected zombie while the engine still addresses "0_mixer" (the
        orphan) — every restart also leaks another zombie. Kill any survivor
        first so the new mixer binds "0_mixer" cleanly.

        Match "jack-volume -c" (the binary invoked with its client-name flag)
        rather than the bare word, so an operator's `tail -f .../jack-volume.log`
        or a grep isn't caught and killed. Covers both the plain and
        "cuems-jack-volume" install names.

        Never raises (869evtdf7): an orphan it cannot kill used to stop the
        mixer from starting, leaving every audio cue on the node silent.
        """
        pids = _orphan_pids(MIXER_ORPHAN_PATTERN, "jack-volume mixer")
        if not pids:
            return

        tracked_pid = None
        if self._audio_mixer is not None and getattr(self._audio_mixer, "p", None):
            tracked_pid = self._audio_mixer.p.pid

        for pid in pids:
            if pid != tracked_pid:
                _kill_orphan(pid, "jack-volume mixer")

    # ---------------------------
    # Audio Cue Management
    # ---------------------------

    def new_audio_output(self, cue: AudioCue) -> None:
        """Creates a new audio output for the given cue

        The player is stored in the player handler and the osc client is
        assigned to the cue.
        After creating the player, it will be automatically connected to the
        audio mixer if one exists.

        Args:
            cue: The cue to create the audio output for

        Returns:
            None
        """
        Logger.debug(f"Creating new audio output for cue {cue.id}")
        if self._audio_output_generator is None:
            raise ValueError("Audio output generator not set")

        # Kill any existing player for this cue before spawning a new one.
        # This prevents orphaned audioplayer processes when a cue is re-armed
        # without being disarmed first (the old process would keep running,
        # holding its JACK client and OSC port, while its reference is silently
        # overwritten in _audio_players_by_id).
        cue_id = str(cue.id)
        with self._lock:
            existing_player = self._audio_players_by_id.pop(cue_id, None)
            self._cue_players.pop(cue, None)
        if existing_player is not None:
            Logger.warning(
                f"Killing existing audio player for cue {cue_id} before re-arm"
            )
            # 869feynrj S0-7: the third site that drops a player.
            START_GATE.close_records(existing_player, f"cue {cue_id} re-armed")
            # Save and clear OSC client so loop_audioCue stops sending to the
            # dying player (it will hit AttributeError, caught by its blanket
            # except AttributeError handler and exit silently).
            existing_osc = getattr(cue, "_osc", None)
            cue._osc = None
            killed = self._kill_audio_player(existing_player, existing_osc, cue_id)
            # Free assigned port AFTER process is dead to avoid Bug 2's race.
            # Skip if kill failed — process still holds the port.
            if killed:
                PORT_HANDLER.remove_ports(cue)

        ports = PORT_HANDLER.assign_ports(["audio_output"], cue)
        player, client = self._audio_output_generator(
            port=ports["audio_output"],
            media=self.media_path(cue.media["file_name"]),
            uuid=str(cue.id),
        )
        cue._osc = client
        self.set_player_endpoints(cue)
        self.store_cue_player(cue, player)

        # Also track by cue ID string for cleanup when cue object is lost
        with self._lock:
            self._audio_players_by_id[str(cue.id)] = player

        # Connect the player to the audio mixer if available
        if self._audio_mixer is not None:
            uuid_slug = "".join(str(cue.id).split("-"))
            player_name = f"Audio_Player-{uuid_slug}"

            # Resolve each output_name to its JACK port via the ID in the
            # mappings.
            # output_name format: "{node_uuid}_{output_id}" (e.g.
            # "a3811d78-..._6")
            # resolve_audio_port maps the numeric ID → JACK port name (e.g.
            # "usb_audio:playback_1")
            selected_outputs = []
            for output in getattr(cue, "outputs", []):
                raw = output.get("output_name", "")
                output_id = raw[37:] if len(raw) > 37 else None  # strip "{uuid}_"
                if output_id is not None:
                    jack_port = self.resolve_audio_port(output_id)
                    if jack_port:
                        selected_outputs.append(jack_port)
                    else:
                        Logger.warning(
                            f'Cannot resolve audio output ID "{output_id}" to'
                            f"a JACK port"
                        )

            if not selected_outputs:
                Logger.warning(
                    f"No valid audio outputs resolved for cue {cue.id},"
                    f"skipping mixer connection"
                )
            else:
                Logger.info(f"Connecting {player_name} to outputs: {selected_outputs}")
                ready = getattr(player, "ready", None)
                if ready is None:
                    # Every Player has one. Without it the wiring would fall
                    # back to port presence and the doubled-audio race (869fcvz85)
                    # would come back unnoticed.
                    Logger.warning(
                        f"Audio player {player_name} has no ready event - wiring "
                        "on port presence (the auto-connect race is possible)"
                    )
                connected = self._audio_mixer.connect_player_to_outputs(
                    player_name=player_name,
                    player_output_prefix="outport",
                    selected_outputs=selected_outputs,
                    # A STOP/load may kill this player while we wait for its
                    # ports; they will never register then. Stop waiting as
                    # soon as the process is gone instead of holding this
                    # cue's arm for the full ~15 s (869f9wqpn).
                    should_abort=lambda: _process_exited(player),
                    # Wire only once the player reports itself started: its
                    # ports exist earlier, before RtAudio's auto-connect,
                    # which an earlier wiring would leave in place (869fbyjzx).
                    ready=ready,
                )
                if connected is False:
                    # Route to the mixer failed: the cue would show armed/green
                    # in the UI but produce no sound. Surface it loudly rather
                    # than proceeding silently. (Not raised on purpose: aborting
                    # the arm here could disrupt an in-progress GO chain.)
                    Logger.error(
                        f"Audio cue {cue.id} failed to route {player_name} to the mixer"
                        " - it will be SILENT despite showing armed status "
                        "(player ports may not have registered in time, or "
                        "mixer inputs are missing)."
                    )

    # ---------------------------
    # DMX Player Management
    # ---------------------------

    def start_dmx_player(
        self, port: int, node_uuid: str, path: str, args: str | None = None
    ) -> tuple[DmxPlayer, DmxClient]:
        """Starts the DMX player for this node.

        Args:
            port: OSC port for dmxplayer communication
            node_uuid: Unique identifier for this player node
            path: Path to cuems-dmxplayer binary

        Returns:
            Tuple containing the DmxPlayer and DmxClient instances
        """
        Logger.info(f"Starting DMX player for node {node_uuid}")
        self._dmx_player, self._dmx_player_client = start_dmx_player(
            port=port, node_uuid=node_uuid, path=path, args=args
        )
        return self._dmx_player, self._dmx_player_client

    def get_dmx_player(self) -> DmxPlayer:
        """Returns the DMX player instance."""
        return self._dmx_player

    def get_dmx_player_client(self) -> DmxClient:
        """Returns the DMX player client instance."""
        return self._dmx_player_client

    # def set_dmx_output_generator(cls, path: str, args: str):
    #     """Sets the dmx player generator"""
    #     cls._dmx_output_generator = partial(start_dmx_output, path, args)

    # def new_dmx_output(cls, cue: DmxCue) -> None:
    #     """Creates a new audio output for the given cue

    # The player is stored in the player handler and the osc client is
    # assigned to the cue.

    #     Args:
    #         cue: The cue to create the dmx output for

    #     Returns:
    #         None
    #     """
    #     if cls._dmx_output_generator is None:
    #         raise ValueError("Audio output generator not set")
    #     ports = PORT_HANDLER.assign_ports(['dmx_output'], cue)
    #     player, client = cls._dmx_output_generator(
    #         ports['dmx_output'],
    #         cue.media['file_name']
    #     )
    #     cue._osc = client
    #     cls.store_cue_player(cue, player)

    # ---------------------------
    # Video Player Management
    # ---------------------------

    def get_video_client(self) -> VideoClient:
        """Returns the video client instance."""
        return self._video_client

    def set_video_client(self, port: int) -> None:
        """Sets the video client for this node."""
        Logger.info(f"Setting video client for node {self._node_uuid}")
        self._video_client = VideoClient(player_port=port)

    def get_gradient_client(self) -> GradientClient | None:
        """
        Returns the GradientClient instance, or None if not yet initialised.
        """
        return self._gradient_client

    def set_gradient_client(self, port: int, node_name: str) -> None:
        """Construct (or replace) the GradientClient for this node.

        node_name must match gradient-motiond's own --node-name (defaults to
        the OS hostname; see node-identity-contract.md in cuems-common) —
        NOT the node's UUID, which the daemon's node_name filter will never
        match, silently dropping every message.

        Safe to call multiple times: any new call replaces the prior client.
        PyOscClient is fire-and-forget UDP with no held resources, so no
        teardown of the prior client is needed.
        """
        self._gradient_client = GradientClient(
            host="127.0.0.1",
            port=port,
            node_name=node_name,
        )
        Logger.info(f"GradientClient: bound to 127.0.0.1:{port} node_name={node_name}")

    def start_video_outputs(
        self,
        output_names: dict[str, dict[str, any]],
        canvas_override: tuple[int, int] | None = None,
    ) -> None:
        """Ensures that the all the required video output exist.

        ``canvas_override`` is an optional ``(width, height)`` carrying the
        engine reader's authoritative canvas size — set when display.conf
        has a ``canvas_size=`` global key. When provided, it must be >=
        the per-region bounding box (we validate as defense in depth — the
        reader already validates, but a stale caller could pass garbage).
        When ``None``, fall back to bbox computed from the output regions.
        """
        Logger.info(f"Checking & starting video outputs for {output_names} ")
        bbox_w, bbox_h = 0, 0
        for cfg in output_names.values():
            region = cfg.get("canvas_region") or {}
            right = region.get("x", 0) + region.get("width", 1920)
            bottom = region.get("y", 0) + region.get("height", 1080)
            bbox_w = max(bbox_w, right)
            bbox_h = max(bbox_h, bottom)
        if canvas_override is not None:
            cw, ch = canvas_override
            if cw < bbox_w or ch < bbox_h:
                raise ValueError(
                    f"canvas_override {cw}x{ch} is smaller than the"
                    f"per-output "
                    f"bounding box {bbox_w}x{bbox_h}; monitors would be"
                    f"cropped"
                )
            canvas_w, canvas_h = cw, ch
        else:
            canvas_w, canvas_h = bbox_w, bbox_h
        Logger.info(f"Canvas: {canvas_w}x{canvas_h} (bbox={bbox_w}x{bbox_h})")
        for output_name, output_config in output_names.items():
            output_config["canvas_width"] = canvas_w
            output_config["canvas_height"] = canvas_h
            video_output = VideoOutput(**output_config)
            video_output.apply_config(self._video_client)
            self._video_outputs[output_name] = video_output

    def get_video_output(self, output_name: str) -> VideoOutput:
        """Returns the VideoOutput object for a given output name."""
        return self._video_outputs[output_name]

    def _resolve_canvas_dimensions(self) -> tuple[int, int]:
        """Return the node's canvas (width, height) in pixels.

        All alias VideoOutputs on a node share the same canvas totals,
        written by start_video_outputs. Raises if no aliases exist yet —
        custom outputs have no independent canvas dimensions.
        """
        for vo in self._video_outputs.values():
            return vo.canvas_width, vo.canvas_height
        raise RuntimeError(
            "Cannot resolve canvas dimensions: no named video outputs "
            "are registered. Custom outputs require at least one alias "
            "on the same node."
        )

    def make_custom_video_output(self, cue_output) -> VideoOutput:
        """Build a VideoOutput for a per-cue custom region.

        cue_output is a dict-like VideoCueOutput with a canvas_region
        holding normalized floats in [0, 1]. Converts to pixel integers
        so VideoOutput.get_layer_placement / get_layer_scale work the
        same way they do for alias outputs.
        """
        region_norm = cue_output["canvas_region"]
        canvas_w, canvas_h = self._resolve_canvas_dimensions()
        region_px = {
            "x": int(region_norm["x"] * canvas_w),
            "width": int(region_norm["width"] * canvas_w),
            "height": int(region_norm["height"] * canvas_h),
        }
        # The area comes from the UI, measured from the TOP of the canvas. The
        # videocomposer samples an output's canvas_region.y from the BOTTOM,
        # and get_layer_placement follows it, so convert here. Do not flip the
        # sign in get_layer_placement instead: alias outputs of different
        # heights side by side (a 4K next to a 1080p) depend on it.
        top = int(region_norm["y"] * canvas_h)
        region_px["y"] = canvas_h - top - region_px["height"]
        return VideoOutput(
            name=cue_output.get("output_name", "custom"),
            canvas_region=region_px,
            canvas_width=canvas_w,
            canvas_height=canvas_h,
            width=region_px["width"],
            height=region_px["height"],
        )

    def resolve_video_output_for_cue(self, cue, output_name: str) -> VideoOutput:
        """Resolve an output_name suffix to a VideoOutput.

        For alias suffixes (<int>) looks up the cached VideoOutput.
        For custom suffixes (custom_<n>) synthesizes a VideoOutput from
        the matching VideoCueOutput's inline canvas_region.
        """
        if output_name.startswith("custom_"):
            full = f"{self._node_uuid}_{output_name}"
            cue_output = next(
                (o for o in cue.outputs if o.get("output_name") == full),
                None,
            )
            if cue_output is None:
                raise KeyError(f"No VideoCueOutput match for {full}")
            return self.make_custom_video_output(cue_output)
        return self._video_outputs[output_name]

    def partition_cue_outputs(
        self, cue, output_names: list
    ) -> tuple[list[tuple[int, str, VideoOutput]], list[tuple[str, str]]]:
        """Split a video cue's outputs into the ones this node drives and the
        ones it doesn't (869fgq3xv).

        Returns ``(routed, unrouted)``: ``routed`` holds ``(index, output_name,
        VideoOutput)`` with the output's position in ``output_names`` (layer
        ids are built from it), ``unrouted`` holds ``(output_name, reason)``.

        An output is unrouted when it does not resolve: an alias this node
        dropped at start (no region in display.conf, DISPLAY_MISMATCH), a
        custom region with no VideoCueOutput, no canvas at all. Anything else
        the resolver raises (a malformed custom region, cue.outputs None) is
        unrouted too, with its traceback: with no resolved output there is no
        right place to paint the layer, and the videocomposer's default
        placement is the whole canvas, i.e. the other screens.

        The one function behind both the arm and the load-time preflight, so
        the two can never disagree. Never raises.
        """
        routed, unrouted = [], []
        for index, output_name in enumerate(output_names):
            try:
                output = self.resolve_video_output_for_cue(cue, output_name)
            except (KeyError, RuntimeError) as e:
                unrouted.append((output_name, f"{type(e).__name__}: {e}"))
                continue
            except Exception as e:
                Logger.exception(
                    f'Unexpected error resolving output "{output_name}" of video'
                    f" cue {cue.id}; treated as not driven by this node"
                )
                unrouted.append((output_name, f"unexpected {type(e).__name__}: {e}"))
                continue
            routed.append((index, output_name, output))
        return routed, unrouted

    def driven_video_outputs(self) -> list[str]:
        """The outputs this node drives, as ``id=connector``, for log lines."""
        return [
            f"{name}={getattr(output, 'mapped_to', '?')}"
            for name, output in sorted(self._video_outputs.items())
        ]

    @staticmethod
    def unplugged_outputs(
        routed: list[tuple[int, str, VideoOutput]],
    ) -> list[tuple[str, str]]:
        """Of a cue's ``routed`` outputs (see partition_cue_outputs), the ones
        with no screen connected right now, as ``(output_name, connector)``.
        A custom area has no connector of its own and is left out. The cue
        still plays there: for a warning only."""
        return [
            (name, output.mapped_to)
            for _, name, output in routed
            if not name.startswith("custom_") and is_unplugged(output.mapped_to)
        ]

    def first_unrouted_report(self, cue_id, output_name) -> bool:
        """True the first time a (cue, output) is reported unrouted in this
        load, so the arm logs it at ERROR once and every re-arm (STOP, loop,
        enable, go() fallback) at DEBUG."""
        key = (str(cue_id), output_name)
        with self._lock:
            if key in self._unrouted_warned:
                return False
            self._unrouted_warned.add(key)
            return True

    def reset_unrouted_warnings(self) -> None:
        """Forget which unrouted outputs were reported (called at each load)."""
        with self._lock:
            self._unrouted_warned = set()

    def register_layer(self, layer_id: str) -> None:
        """Track a layer as active in the videocomposer."""
        with self._lock:
            self._loaded_layer_ids.add(layer_id)

    def is_layer_registered(self, layer_id: str) -> bool:
        """True while the layer is tracked as loaded in the videocomposer.

        reset_videocomposer / reset_video_layers / quit_videocomposer clear
        the tracking together with the layers' endpoints.
        """
        with self._lock:
            return layer_id in self._loaded_layer_ids

    def deregister_layer(self, layer_id: str) -> None:
        """Remove a layer from active tracking."""
        with self._lock:
            self._loaded_layer_ids.discard(layer_id)

    def reset_videocomposer(self):
        """
        Send atomic reset to videocomposer (removes all layers + resets
        master).
        """
        Logger.debug("Sending atomic reset to videocomposer")
        if self._video_client is not None:
            try:
                self._video_client.set_value("/videocomposer/reset", None)
            except Exception as e:
                Logger.warning(f"Error sending reset to videocomposer: {e}")
            # Remove all layer endpoints from the OSC client
            with self._lock:
                for layer_id in list(self._loaded_layer_ids):
                    try:
                        self._video_client.remove_layer_endpoints(layer_id)
                    except Exception as e:
                        Logger.debug(f"Error removing layer endpoints {layer_id}: {e}")
        with self._lock:
            self._loaded_layer_ids.clear()

    def reset_video_layers(self):
        """
        Unload all tracked video layers (video blackout). Legacy per-layer
        method.
        """
        Logger.debug("Resetting video layers")
        with self._lock:
            if self._video_client is None:
                self._loaded_layer_ids.clear()
                return
            for layer_id in list(self._loaded_layer_ids):
                try:
                    self._video_client.set_value(
                        "/videocomposer/layer/unload", layer_id
                    )
                    self._video_client.remove_layer_endpoints(layer_id)
                except Exception as e:
                    Logger.debug(f"Error unloading layer {layer_id}: {e}")
            self._loaded_layer_ids.clear()

    def quit_videocomposer(self):
        """Quits the videocomposer process."""
        Logger.debug("Quitting videocomposer")
        if self._video_client is not None:
            try:
                self._video_client.set_value("/videocomposer/quit", None)
            except Exception as e:
                Logger.debug(f"Error sending quit to videocomposer: {e}")
        self._video_client = None
        self._video_outputs = {}
        with self._lock:
            self._loaded_layer_ids.clear()

    # ---------------------------
    # Helper functions
    # ---------------------------

    def set_player_endpoints_generator(self, func: Callable, *args, **kwargs):
        """Sets the player endpoints generator"""
        Logger.info(f"Setting player endpoints generator to {func}")
        self._player_endpoints_generator = partial(func, *args, **kwargs)

    def set_player_endpoints(self, cue: Cue) -> None:
        """Sets the player endpoints for a given cue"""
        if self._player_endpoints_generator is None:
            raise ValueError("Player endpoints generator not set")
        try:
            self._player_endpoints_generator(cue)
        except Exception as e:
            Logger.error(f"Error setting player endpoints for cue {cue.id}: {e}")

    def set_outputs_map(self, outputs_map: dict):
        """Set the outputs map for the player handler"""
        self._outputs_map = outputs_map

    def get_cue_output_name(self, cue: Cue) -> str | None:
        """Get the output name for a given cue from the outputs map.

        Args:
            cue: The cue to get the output name for

        Returns:
            The output name for the given cue or None if the cue is not found
            in the outputs map

        Raises:
            AttributeError: If the outputs map is not set
        """
        if self._outputs_map is None:
            Logger.error("Outputs map not set")
            raise AttributeError("Outputs map not set")
        outputs = self._outputs_map.get(cue.id, None)
        # outputs_map stores lists, but callers expect a single string
        if isinstance(outputs, list) and len(outputs) > 0:
            return outputs[0]
        return outputs

    def get_all_cue_output_names(self, cue: Cue) -> list:
        """Get all output names for a given cue from the outputs map.

        Args:
            cue: The cue to get the output names for

        Returns:
            List of output names for the given cue, or empty list if not found

        Raises:
            AttributeError: If the outputs map is not set
        """
        if self._outputs_map is None:
            Logger.error("Outputs map not set")
            raise AttributeError("Outputs map not set")
        outputs = self._outputs_map.get(cue.id, None)
        if isinstance(outputs, list):
            return outputs
        elif outputs:
            return [outputs]
        return []

    def add_media_folder(self, path: str):
        """Adds a media folder to the player handler"""
        path = path.split("/")
        if path[-1] != "media":
            path.append("media")
        self._media_folder = "/" + "/".join(path)
        if self._media_folder[0:2] == "//":
            self._media_folder = self._media_folder[1:]

    def media_path(self, file_name: str) -> str:
        """Returns the media path for a given file name"""
        return self._media_folder + "/" + file_name

    def cue_media_dimensions(self, cue) -> tuple[int | None, int | None]:
        """(width, height) px of a video cue's media, as stored in the project.

        The editor stores ``pixel_width`` / ``pixel_height`` and the file's
        ``file_size`` in the cue's ``Media`` when the file is uploaded, as it
        stores the duration, so arming a video cue needs no ``ffprobe``: a
        cue selection arms the selected chain under the command lock, and a
        GO sent right after it waited for the probes (869fat84r).

        Falls back to :meth:`media_dimensions` (the probe), warning once per
        file, when the values are missing or invalid (a project saved before
        they existed, or by an older editor), or when ``file_size`` differs
        from this node's copy of the file (replaced under the same name).
        Read with ``.get()``: projects are parsed without ``Media``'s
        setters, and an older cuemsutils has none for these keys.
        """
        media = cue.media
        file_name = media["file_name"]
        width, height = media.get("pixel_width"), media.get("pixel_height")
        if not (_positive_int(width) and _positive_int(height)):
            self._warn_media_dims_once(
                ("missing", file_name),
                f"No stored dimensions for {file_name} in the project; probing it, "
                "which delays the first arm of this file. A current editor stores "
                "them when the project is saved.",
            )
            return self.media_dimensions(file_name)
        stored_size = media.get("file_size")
        if _positive_int(stored_size):
            try:
                actual_size = os.stat(self.media_path(file_name)).st_size
            except OSError:
                # A missing file is reported by the layer load, not here.
                actual_size = None
            if actual_size is not None and actual_size != stored_size:
                self._warn_media_dims_once(
                    ("size", file_name, stored_size, actual_size),
                    f"Stored dimensions of {file_name} do not match the file on this "
                    f"node (file_size {stored_size} in the project, {actual_size} on "
                    "disk): it was replaced or not synced; probing it.",
                )
                return self.media_dimensions(file_name)
        return (width, height)

    def _warn_media_dims_once(self, key: tuple, message: str) -> None:
        with self._lock:
            if key in self._media_dims_warned:
                return
            self._media_dims_warned.add(key)
        Logger.warning(message)

    def media_dimensions(self, file_name: str) -> tuple[int | None, int | None]:
        """Return (width, height) px of the media's first video stream via
        ffprobe, cached by (path, st_mtime). Returns (None, None) on any
        failure (ffprobe missing/error/timeout, non-video media, file gone),
        in which case callers fall back to the legacy region-ratio scale.
        """
        file_path = self.media_path(file_name)
        try:
            key = (file_path, os.stat(file_path).st_mtime)
        except OSError:
            return (None, None)
        with self._lock:
            if key in self._media_dims_cache:
                return self._media_dims_cache[key]
        # Probe OUTSIDE the lock so a slow ffprobe never blocks other arms.
        # Two cues with the same file may both miss and both probe: a benign
        # double-probe (NOT a real race) — leave it, do not "fix" with a lock
        # held across the subprocess.
        dims: tuple[int | None, int | None] = (None, None)
        ffprobe = shutil.which("ffprobe")
        if ffprobe:
            t0 = monotonic()
            try:
                out = subprocess.run(
                    [
                        ffprobe,
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-show_entries",
                        "stream=width,height",
                        "-of",
                        "csv=p=0",
                        file_path,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=5,
                    text=True,
                )
                parts = out.stdout.strip().split(",")
                if out.returncode == 0 and len(parts) == 2:
                    w, h = int(parts[0]), int(parts[1])
                    if w > 0 and h > 0:
                        dims = (w, h)
            except (subprocess.TimeoutExpired, ValueError, OSError) as e:
                Logger.warning(f"ffprobe failed for {file_path}: {e}")
            Logger.debug(f"ffprobe {file_path} -> {dims} in {monotonic() - t0:.3f}s")
        else:
            Logger.warning("ffprobe not found; video layers use legacy region scale")
        with self._lock:
            self._media_dims_cache[key] = dims
        return dims

    def add_node_uuid(self, uuid: str):
        """Adds a node uuid to the player handler"""
        self._node_uuid = uuid

    @property
    def node_uuid(self) -> str | None:
        """Public read-only accessor for the node uuid."""
        return self._node_uuid


# ---------------------------
# Singleton
# ---------------------------

PLAYER_HANDLER = PlayerHandler()
