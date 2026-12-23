# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

"""A burst on the controller/node bus loses no message (1amfwm7py01).

NNG keeps 16 messages per Bus0 socket unless told otherwise and drops the rest
with no error and no log. Two hubs, each on its own event loop, over a real TCP
socket: one end is held busy while the other sends.
"""

import asyncio
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from cuemsengine.comms.NodeCommunications import NodeCommunications
from cuemsengine.comms.NodesHub import (
    ActionType,
    NodeOperation,
    NodesHub,
    OperationType,
)

BURST = 300


def _operation(target) -> NodeOperation:
    return NodeOperation(
        type=OperationType.STATUS,
        action=ActionType.UPDATE,
        sender="burst",
        target=str(target),
        data={},
    )


class HubThread:
    """One NodesHub, started as the engines start it, on a loop of its own."""

    def __init__(self, address, mode):
        self.got = []
        self.ready = threading.Event()
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self._main(address, mode)), daemon=True
        )
        self._thread.start()
        assert self.ready.wait(5)

    async def _main(self, address, mode):
        self.loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        self.hub = NodesHub(address, mode)
        self.hub.set_receive_callbacks(
            {OperationType.STATUS: lambda op: self.got.append(op.target)}
        )
        tasks = [
            asyncio.create_task(self.hub.start()),
            asyncio.create_task(self.hub.start_message_receiver()),
        ]
        while self.hub.connection is None:
            await asyncio.sleep(0.01)
        self.ready.set()
        await self._stop.wait()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def send(self, targets):
        async def queue():
            for target in targets:
                await self.hub.send_operation(_operation(target))

        asyncio.run_coroutine_threadsafe(queue(), self.loop).result(10)

    def hold(self, seconds):
        """Keep this end's loop busy, as a handler that works does."""
        self.loop.call_soon_threadsafe(time.sleep, seconds)

    def close(self):
        self.loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(5)


def _until(condition, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not condition():
        time.sleep(0.02)
    return condition()


@pytest.fixture
def bus():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        address = f"tcp://127.0.0.1:{probe.getsockname()[1]}"
    controller = HubThread(address, NodesHub.Mode.LISTENER)
    node = HubThread(address, NodesHub.Mode.DIALER)
    try:
        # Both directions carry a message before the burst.
        for sender, receiver in ((node, controller), (controller, node)):
            assert _until(
                lambda: sender.send(["hello"]) or time.sleep(0.05) or receiver.got, 10
            )
        time.sleep(0.2)
        controller.got.clear()
        node.got.clear()
        yield SimpleNamespace(controller=controller, node=node)
    finally:
        node.close()
        controller.close()


@pytest.mark.parametrize(
    "sender, receiver", [("node", "controller"), ("controller", "node")]
)
def test_a_burst_to_a_busy_end_arrives_whole_and_in_order(bus, sender, receiver):
    sender, receiver = getattr(bus, sender), getattr(bus, receiver)

    receiver.hold(0.5)
    sender.send(range(BURST))
    _until(lambda: len(receiver.got) >= BURST, 8)

    assert receiver.got == [str(n) for n in range(BURST)]


@pytest.mark.parametrize("end", ["controller", "node"])
def test_both_ends_keep_the_same_large_buffers(bus, end):
    connection = getattr(bus, end).hub.connection

    assert connection.recv_buffer_size == NodesHub.BUS_BUFFER_MESSAGES
    assert connection.send_buffer_size == NodesHub.BUS_BUFFER_MESSAGES


def _pauses(monkeypatch, mode, messages):
    """The sleeps of the receiver's loop over ``messages`` waiting messages."""
    pauses = []

    async def run():
        hub = NodesHub("tcp://127.0.0.1:1", mode)
        got = []
        hub.set_receive_callbacks({OperationType.STATUS: got.append})
        waiting = [_operation(n) for n in range(messages)]

        async def get_operation():
            if not waiting:
                raise asyncio.CancelledError
            return waiting.pop(0)

        async def sleep(seconds):
            pauses.append(seconds)

        hub.get_operation = get_operation
        monkeypatch.setattr("cuemsengine.comms.NodesHub.asyncio.sleep", sleep)
        with pytest.raises(asyncio.CancelledError):
            await hub.start_message_receiver()
        assert len(got) == messages

    asyncio.run(run())
    return pauses


@pytest.mark.parametrize("mode", [NodesHub.Mode.LISTENER, NodesHub.Mode.DIALER])
def test_neither_end_pauses_between_messages(monkeypatch, mode):
    """10 ms after each one is a queue: 1.7 s behind 20 ActionCues."""
    assert _pauses(monkeypatch, mode, 5) == [0] * 5


def test_two_commands_received_back_to_back_run_in_the_order_received():
    """What a node's pause stood in for: its receiver takes the second command
    at once, and the second still does not start before the first has ended,
    however long the first takes."""
    comms = NodeCommunications("tcp://127.0.0.1:1", "node")
    ran, done = [], threading.Event()

    def callback(command, value, address):
        ran.append(("start", command))
        if command == "load":
            time.sleep(0.2)
        ran.append(("end", command))
        if command == "unload":
            done.set()

    comms.set_command_callback(callback)
    waiting = [
        NodeOperation(
            type=OperationType.COMMAND,
            action=ActionType.UPDATE,
            sender="controller",
            target=command,
            data={"value": "", "address": f"/engine/command/{command}"},
        )
        for command in ("load", "unload")
    ]

    async def receive():
        async def get_operation():
            if not waiting:
                raise asyncio.CancelledError
            return waiting.pop(0)

        comms.nng_hub.get_operation = get_operation
        with pytest.raises(asyncio.CancelledError):
            await comms.nng_hub.start_message_receiver()

    asyncio.run(receive())
    assert done.wait(5)
    assert ran == [
        ("start", "load"),
        ("end", "load"),
        ("start", "unload"),
        ("end", "unload"),
    ]
    comms._commands.stop()
