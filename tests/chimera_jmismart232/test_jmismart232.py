# SPDX-FileCopyrightText: 2014-present Alexandre Mello
# SPDX-License-Identifier: GPL-2.0-or-later
"""JMIsmart232 in a Manager, talking to a Smart 232 emulator on a pty."""

import os
import random
import select
import sys
import threading
import time
import tty

import pytest
from chimera.controllers.imageserver.imagerequest import ImageRequest
from chimera.core.bus import Bus
from chimera.core.manager import Manager
from chimera.core.site import Site

from chimera_jmismart232.instruments import jmismart232
from chimera_jmismart232.instruments.jmismart232 import JMIsmart232

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a pty")

LOCATION = "/JMIsmart232/focuser"


class Smart232(threading.Thread):
    """Answers p (position) and g<hi><lo> (go to) like the focuser."""

    def __init__(self):
        super().__init__(daemon=True)
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        self.position = 3500
        self.silent = False
        # seconds from a move's ack to its completion byte; None never sends it
        self.done_after = 0.2
        self.received = []
        self._buffer = b""
        self._done = threading.Event()

    def run(self):
        while not self._done.is_set():
            if not select.select([self.master], [], [], 0.05)[0]:
                continue
            self._buffer += os.read(self.master, 64)
            while self._buffer:
                size = 3 if self._buffer[:1] == b"g" else 1
                if len(self._buffer) < size:
                    break
                command, self._buffer = self._buffer[:size], self._buffer[size:]
                self.received.append(command)
                if not self.silent:
                    self._answer(command)

    def _answer(self, command):
        # a real focuser needs a few ms; the driver used to flush after writing
        time.sleep(0.05)
        if command == b"p":
            os.write(self.master, b"p" + self.position.to_bytes(2, "big"))
            return
        self.position = int.from_bytes(command[1:], "big")
        if self.done_after == 0:
            os.write(self.master, b"gc")
            return
        os.write(self.master, b"g")
        if self.done_after is not None:
            time.sleep(self.done_after)
            os.write(self.master, b"c")

    def close(self):
        self._done.set()
        self.join(timeout=5)
        os.close(self.master)
        os.close(self.slave)


@pytest.fixture(autouse=True)
def debug_log_in_tmp(monkeypatch, tmp_path):
    # the driver truncates jmismart-debug.log in the config directory on every __init__
    monkeypatch.setattr(jmismart232, "SYSTEM_CONFIG_DIRECTORY", str(tmp_path))


@pytest.fixture
def smart232():
    emulator = Smart232()
    emulator.start()
    yield emulator
    emulator.close()


@pytest.fixture
def manager():
    bus = Bus(f"tcp://127.0.0.1:{random.randint(20000, 60000)}")
    bus_thread = threading.Thread(target=bus.run_forever, daemon=True)
    bus_thread.start()
    assert bus._bus_started.wait(5)
    manager = Manager(bus, site=Site())
    yield manager
    manager.shutdown()
    bus.shutdown()
    bus_thread.join(timeout=10)


def start(manager, smart232, **config):
    return manager.add_class(
        JMIsmart232,
        "focuser",
        {"device": smart232.path, "open_timeout": 1, "move_timeout": 5} | config,
    )


def instance(manager):
    return manager.resources.get(LOCATION).instance


def moves(smart232):
    return [int.from_bytes(c[1:], "big") for c in smart232.received if c[:1] == b"g"]


def call_within(seconds, function, *args):
    """Return (finished, outcome) without waiting more than `seconds`."""
    outcome = {}

    def target():
        try:
            outcome["result"] = function(*args)
        except Exception as e:
            outcome["error"] = e

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    return not thread.is_alive(), outcome


def test_reads_position_and_metadata(manager, smart232):
    focuser = start(manager, smart232)
    assert focuser["model"] == "JMI Smart 232"
    assert focuser.get_position() == 3500
    cards = {card[0]: card[1] for card in focuser.get_metadata(ImageRequest())}
    assert cards == {"FOCUSER": "JMI Smart 232", "FOCUS": 3500}


def test_moves_track_the_position(manager, smart232):
    focuser = start(manager, smart232)
    focuser.move_to(3600)
    focuser.move_in(100)
    focuser.move_out(50)
    assert focuser.get_position() == 3550
    assert moves(smart232) == [3600, 3500, 3550]


def test_float_positions_move(manager, smart232):
    focuser = start(manager, smart232)
    focuser.move_to(3700.0)
    focuser.move_out(25.0)
    assert focuser.get_position() == 3725
    assert moves(smart232) == [3700, 3725]


def test_out_of_range_is_rejected(manager, smart232):
    focuser = start(manager, smart232)
    for position in (8000, -5):
        with pytest.raises(Exception, match="InvalidFocusPositionException"):
            focuser.move_to(position)
    assert moves(smart232) == []


def test_completion_byte_with_the_ack(manager, smart232):
    # a short move can finish before the ack has left the focuser
    focuser = start(manager, smart232)
    smart232.done_after = 0
    t0 = time.monotonic()
    focuser.move_to(3501)
    assert time.monotonic() - t0 < 4
    assert focuser.get_position() == 3501


def test_unfinished_move_times_out_after_move_timeout(manager, smart232):
    focuser = start(manager, smart232, move_timeout=1)
    smart232.done_after = None
    t0 = time.monotonic()
    with pytest.raises(Exception, match=r"not finished after 1 s"):
        focuser.move_to(3600)
    assert time.monotonic() - t0 < 10


def test_silent_focuser_gives_up_and_releases_the_lock(manager, smart232):
    focuser = start(manager, smart232)
    smart232.silent = True
    t0 = time.monotonic()
    finished, outcome = call_within(15, focuser.get_position)
    # an unbounded retry gets its answer now and lets teardown run
    smart232.silent = False
    assert finished, "get_position was still retrying after 15 s"
    assert time.monotonic() - t0 < 10
    assert "no reply to 3 requests of 1 s each" in str(outcome.get("error"))
    assert smart232.received == [b"p"] * 3
    assert instance(manager).acquire(blocking=False)
    instance(manager).release()
    assert focuser.get_position() == 3500


def test_stop_before_start():
    assert JMIsmart232().__stop__()


def test_stop_closes_the_port(manager, smart232):
    start(manager, smart232)
    assert instance(manager).tty.is_open
    manager.stop(LOCATION)
    assert not instance(manager).tty.is_open
