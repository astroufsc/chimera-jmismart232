# SPDX-FileCopyrightText: 2014-present Alexandre Mello
# SPDX-License-Identifier: GPL-2.0-or-later
"""Driver for the JMI Smart Focuser 232 over a serial line."""

import os
import threading
import time

import serial
from chimera.core.constants import SYSTEM_CONFIG_DIRECTORY
from chimera.core.lock import lock
from chimera.instruments.focuser import FocuserBase
from chimera.interfaces.focuser import (
    FocuserAxis,
    FocuserFeature,
    InvalidFocusPositionException,
)

__all__ = ["JMIsmart232"]

# a lost reply is retried, but a silent focuser must not hold the lock forever
POSITION_ATTEMPTS = 3


class JMIsmart232(FocuserBase):
    def __init__(self):
        FocuserBase.__init__(self)

        self.tty = None

        self._supports = {
            FocuserFeature.TEMPERATURE_COMPENSATION: False,
            FocuserFeature.POSITION_FEEDBACK: True,
            FocuserFeature.ENCODER: True,
            FocuserFeature.CONTROLLABLE_X: False,
            FocuserFeature.CONTROLLABLE_Y: False,
            FocuserFeature.CONTROLLABLE_Z: True,
            FocuserFeature.CONTROLLABLE_U: False,
            FocuserFeature.CONTROLLABLE_V: False,
            FocuserFeature.CONTROLLABLE_W: False,
        }

        # debug log
        self._debug_log = None
        try:
            self._debug_log = open(
                os.path.join(SYSTEM_CONFIG_DIRECTORY, "jmismart-debug.log"), "w"
            )
        except OSError as e:
            self.log.warning(f"Could not create JMI debug file ({e})")

    def __start__(self):
        self.open()
        self["model"] = "JMI Smart 232"
        return True

    def __stop__(self):
        self.close()
        return True

    @lock
    def open(self):
        self.tty = serial.Serial(
            self["device"],
            baudrate=9600,  # MUST be 9600 bits
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=None,
            xonxoff=False,
            rtscts=False,
        )

        self.tty.timeout = self["open_timeout"]
        self.tty.reset_input_buffer()
        self.tty.reset_output_buffer()

        self["focuser_model"] = "JMI Smart 232"

        return True

    @lock
    def close(self):
        if self.tty is not None and self.tty.is_open:
            self.tty.close()
            return True

    @lock
    def move_in(self, n, axis=FocuserAxis.Z):
        self._check_axis(axis)

        target = self.get_position() - n

        if self._in_range(target):
            self._set_position(target)
        else:
            raise InvalidFocusPositionException(
                f"{target} is outside focuser boundaries."
            )

    @lock
    def move_out(self, n, axis=FocuserAxis.Z):
        self._check_axis(axis)

        target = self.get_position() + n

        if self._in_range(target):
            self._set_position(target)
        else:
            raise InvalidFocusPositionException(
                f"{target} is outside focuser boundaries."
            )

    @lock
    def move_to(self, position, axis=FocuserAxis.Z):
        self._check_axis(axis)

        if self._in_range(position):
            self._set_position(position)
        else:
            raise InvalidFocusPositionException(
                f"{int(position)} is outside focuser boundaries."
            )

    @lock
    def get_position(self, axis=FocuserAxis.Z):
        self._check_axis(axis)

        self.tty.timeout = self["open_timeout"]

        for _ in range(POSITION_ATTEMPTS):
            self._write(b"p")
            ack = self._read(3)
            if len(ack) == 3:
                return ack[1] * 256 + ack[2]

        raise OSError(
            f"Error getting focuser position (no reply to {POSITION_ATTEMPTS} "
            f"requests of {self['open_timeout']} s each)."
        )

    def get_range(self, axis=FocuserAxis.Z):
        self._check_axis(axis)

        return 0, 6600

    def _set_position(self, n):
        self.log.info(f"Changing focuser to {n}")

        cmd = b"g" + bytes([int(n) // 256, int(n) % 256])

        self.tty.timeout = self["open_timeout"]

        self._write(cmd)

        ack = self._read(1)

        if not ack:
            raise OSError("Error moving the focuser (no reply to the move command).")

        # a full sweep takes at least 30 s; move_timeout must allow for it
        self.tty.timeout = self["move_timeout"]
        ack = self._read(1)  # Move confirmation
        if not ack:
            raise OSError(
                "Error moving the focuser "
                f"(not finished after {self['move_timeout']} s)."
            )

        if ack != b"c":
            raise ValueError("Error moving the focuser (not working).")

    def _in_range(self, n):
        min_pos, max_pos = self.get_range()
        return min_pos <= n <= max_pos

    def _debug(self, msg):
        if self._debug_log:
            self._debug_log.write(
                f"{time.time()} {threading.current_thread().name} {msg}\n"
            )
            self._debug_log.flush()

    def _read(self, n=1):
        if not self.tty.is_open:
            raise OSError("Device not open")

        return self.tty.read(n)

    def _write(self, data):
        if not self.tty.is_open:
            raise OSError("Device not open")

        # flush here, not between a move's ack and its completion byte
        self.tty.reset_input_buffer()
        self.tty.reset_output_buffer()

        self._debug(f"[write] {data!r}")

        return self.tty.write(data)
