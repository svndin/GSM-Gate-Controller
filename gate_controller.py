#!/usr/bin/env python3
"""
@file gate_controller.py
@brief Continuous OsmocomBB call monitor and relay tester.

Features:
- Local OsmocomBB Telnet/VTY connection
- Caller-ID whitelist
- Continuous operation
- Non-blocking 120-second test timer
- Two active-low GPIO relays
- Duplicate-event protection
- Automatic VTY reconnection
- Privacy-preserving logging
- Safe GPIO cleanup

"""

import argparse
import logging
import re
import select
import socket
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
WHITELIST_FILE = BASE_DIR / "allowed_numbers.txt"

VTY_HOST = "127.0.0.1"
VTY_PORT = 4247

OPEN_GPIO = 27
CLOSE_GPIO = 17

PULSE_SECONDS = 0.2
CLOSE_DELAY_SECONDS = 120
COOLDOWN_SECONDS = 60
RECONNECT_SECONDS = 5

PHONE_RE = re.compile(r"^\+[1-9][0-9]{7,14}$")
CALL_RE = re.compile(
    r"Incoming call\s*\(from\s+(\+[1-9][0-9]{7,14})\)"
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def load_whitelist():
    """Load permitted caller IDs without logging their values."""
    if not WHITELIST_FILE.is_file():
        raise FileNotFoundError("Whitelist file is missing")

    allowed = set()

    for number in WHITELIST_FILE.read_text(
        encoding="utf-8"
    ).splitlines():
        number = number.strip()

        if not number or number.startswith("#"):
            continue

        if not PHONE_RE.fullmatch(number):
            raise ValueError("Invalid whitelist entry")

        allowed.add(number)

    if not allowed:
        raise ValueError("Whitelist is empty")

    return allowed


class Relays:
    """Manage two mutually exclusive active-low relay outputs."""

    def __init__(self):
        from gpiozero import OutputDevice

        self.open_output = OutputDevice(
            OPEN_GPIO,
            active_high=False,
            initial_value=False,
        )

        try:
            self.close_output = OutputDevice(
                CLOSE_GPIO,
                active_high=False,
                initial_value=False,
            )
        except Exception:
            self.open_output.off()
            self.open_output.close()
            raise

    def all_off(self):
        """Ensure both relays are deactivated."""
        self.open_output.off()
        self.close_output.off()

    def pulse(self, output):
        """Pulse one relay and release it even on interruption."""
        self.all_off()
        output.on()

        try:
            time.sleep(PULSE_SECONDS)
        finally:
            output.off()

    def open(self):
        """Generate an OPEN test pulse."""
        logging.info("GPIO27: OPEN pulse")
        self.pulse(self.open_output)

    def close_gate(self):
        """Generate a CLOSE test pulse."""
        logging.info("GPIO17: CLOSE pulse")
        self.pulse(self.close_output)

    def cleanup(self):
        """Deactivate and release GPIO outputs."""
        try:
            self.all_off()
        finally:
            self.open_output.close()
            self.close_output.close()


class GateController:
    """Process calls using a non-blocking state machine."""

    READY = "READY"
    WAIT_CLOSE = "WAIT_CLOSE"
    COOLDOWN = "COOLDOWN"

    def __init__(self, whitelist, armed=False):
        self.whitelist = whitelist
        self.armed = armed

        self.state = self.READY
        self.close_deadline = None
        self.cooldown_deadline = None

        self.relays = Relays() if armed else None

        logging.info(
            "Controller started: %s",
            "ISOLATED RELAY TEST" if armed else "DRY RUN",
        )
        logging.info(
            "Whitelist entries: %d",
            len(whitelist),
        )

    def handle_line(self, line):
        """Validate an incoming-call notification."""
        line = ANSI_RE.sub("", line)
        match = CALL_RE.search(line)

        if not match:
            return

        caller = match.group(1)

        if caller not in self.whitelist:
            logging.warning("CALL REJECTED: not whitelisted")
            return

        if self.state != self.READY:
            logging.info(
                "CALL IGNORED: controller state=%s",
                self.state,
            )
            return

        logging.info("CALL ACCEPTED: whitelist match")

        # Transition immediately so duplicate events cannot start
        # a second sequence.
        self.state = self.WAIT_CLOSE

        if self.armed:
            self.relays.open()
        else:
            logging.info("DRY RUN: OPEN pulse suppressed")

        self.close_deadline = (
            time.monotonic() + CLOSE_DELAY_SECONDS
        )

        logging.info(
            "Close test scheduled in %d seconds",
            CLOSE_DELAY_SECONDS,
        )

    def tick(self):
        """Advance timers without blocking the VTY event loop."""
        now = time.monotonic()

        if (
            self.state == self.WAIT_CLOSE
            and self.close_deadline is not None
            and now >= self.close_deadline
        ):
            self.close_deadline = None

            if self.armed:
                self.relays.close_gate()
            else:
                logging.info(
                    "DRY RUN: CLOSE pulse suppressed"
                )

            self.state = self.COOLDOWN
            self.cooldown_deadline = (
                time.monotonic() + COOLDOWN_SECONDS
            )

            logging.info(
                "Sequence completed; cooldown %d seconds",
                COOLDOWN_SECONDS,
            )

        if (
            self.state == self.COOLDOWN
            and self.cooldown_deadline is not None
            and now >= self.cooldown_deadline
        ):
            self.cooldown_deadline = None
            self.state = self.READY

            logging.info("Controller READY")

    def connection_lost(self):
        """Cancel pending actions if the event source disconnects."""
        if self.state == self.WAIT_CLOSE:
            logging.warning(
                "VTY lost: pending CLOSE test cancelled"
            )

        self.close_deadline = None

        if self.relays is not None:
            self.relays.all_off()

        self.state = self.COOLDOWN
        self.cooldown_deadline = (
            time.monotonic() + COOLDOWN_SECONDS
        )

    def cleanup(self):
        """Stop relay outputs safely."""
        if self.relays is not None:
            self.relays.cleanup()


class TelnetReader:
    """Decode text lines from a basic Telnet connection."""

    def __init__(self, sock, callback):
        self.sock = sock
        self.callback = callback
        self.state = "data"
        self.command = None
        self.buffer = bytearray()

    def feed(self, data):
        """Process Telnet data and emit completed text lines."""
        for byte in data:

            if self.state == "data":
                if byte == 255:
                    self.state = "iac"

                elif byte in (10, 13):
                    if self.buffer:
                        line = self.buffer.decode(
                            "utf-8", errors="replace"
                        )
                        self.buffer.clear()
                        self.callback(line)

                elif len(self.buffer) < 2048:
                    self.buffer.append(byte)

                else:
                    self.buffer.clear()

            elif self.state == "iac":
                if byte in (251, 252, 253, 254):
                    self.command = byte
                    self.state = "option"

                elif byte == 250:
                    self.state = "subneg"

                elif byte == 255:
                    self.buffer.append(byte)
                    self.state = "data"

                else:
                    self.state = "data"

            elif self.state == "option":
                # Reject optional Telnet features.
                reply = (
                    254 if self.command in (251, 252)
                    else 252
                )

                self.sock.sendall(
                    bytes((255, reply, byte))
                )

                self.state = "data"

            elif self.state == "subneg":
                if byte == 255:
                    self.state = "subneg_iac"

            elif self.state == "subneg_iac":
                self.state = (
                    "data" if byte == 240 else "subneg"
                )


def run_vty(controller):
    """Continuously monitor OsmocomBB and reconnect as needed."""
    next_connect = 0.0
    sock = None
    reader = None

    try:
        while True:
            controller.tick()

            now = time.monotonic()

            if sock is None:
                if now < next_connect:
                    time.sleep(0.2)
                    continue

                try:
                    logging.info(
                        "Connecting to OsmocomBB %s:%d",
                        VTY_HOST,
                        VTY_PORT,
                    )

                    sock = socket.create_connection(
                        (VTY_HOST, VTY_PORT),
                        timeout=3,
                    )
                    sock.setblocking(False)

                    reader = TelnetReader(
                        sock, controller.handle_line
                    )

                    logging.info("VTY connected")

                except OSError as exc:
                    logging.warning(
                        "VTY unavailable: %s",
                        exc,
                    )
                    if sock is not None:
                        sock.close()
                    sock = None
                    next_connect = (
                        time.monotonic() + RECONNECT_SECONDS
                    )

                continue

            try:
                readable, _, _ = select.select(
                    [sock], [], [], 0.2
                )

                if readable:
                    data = sock.recv(4096)

                    if not data:
                        raise ConnectionError(
                            "VTY disconnected"
                        )

                    reader.feed(data)

            except (OSError, ConnectionError) as exc:
                logging.warning(
                    "VTY connection lost: %s",
                    exc,
                )

                controller.connection_lost()

                sock.close()
                sock = None
                reader = None

                next_connect = (
                    time.monotonic() + RECONNECT_SECONDS
                )

    finally:
        if sock is not None:
            sock.close()


def main():
    """Parse options and run the continuous controller."""
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--arm",
        action="store_true",
        help="Enable isolated GPIO relay testing",
    )

    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read simulated incoming-call events",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    controller = None

    try:
        whitelist = load_whitelist()

        controller = GateController(
            whitelist,
            armed=args.arm,
        )

        if args.stdin:
            import sys

            for line in sys.stdin:
                controller.handle_line(line)

            # For finite test input, report the scheduled action
            # without waiting 120 seconds.
            if controller.state == controller.WAIT_CLOSE:
                logging.info(
                    "STDIN test: sequence scheduled"
                )
        else:
            run_vty(controller)

    except KeyboardInterrupt:
        logging.info("Stopped by user")

    except (OSError, ValueError) as exc:
        logging.error("Controller error: %s", exc)
        raise SystemExit(1)

    finally:
        if controller is not None:
            controller.cleanup()


if __name__ == "__main__":
    main()
