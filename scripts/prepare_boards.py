#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["esptool==5.7.0"]
# ///
"""Prepare one ESP32-C3 SuperMini after another over USB, for one site.

SPDX-License-Identifier: Apache-2.0

    uv run scripts/prepare_boards.py config/<site>.txt
    uv run scripts/prepare_boards.py config/<site>.txt --dry-run --once

For each board it writes the firmware (and checks it), joins the site's Wi-Fi,
points syslog at the site's server, and prints the board's name, MAC and
address as one row for your list of devices. Then it waits for the next board.
docs/many-adapters.md has the rest.

What it never does:

* show, log or save the Wi-Fi password. It comes from the connection that
  NetworkManager has saved on this computer, or is typed in, and goes straight
  to the board. It is never an argument, and never in a file.
* touch `ConAllow`. Nobody may connect to a new board's console, and a board
  that already lets somebody in keeps its list.
* write to a board whose flash it doesn't recognise, or choose between two
  boards it hasn't seen. It stops and says so.

Linux only: it finds boards under /dev/serial/by-id, by MAC.
"""
from __future__ import annotations

import argparse
import datetime
import getpass
import glob
import hashlib
import json
import os
import pathlib
import re
import select
import subprocess
import sys
import termios
import time

REPO = pathlib.Path(__file__).resolve().parent.parent

# --- the firmware this writes ------------------------------------------------
# The images are on the branch firmware-<RELEASE> of this repository.
RELEASE = "0.1.3"
FACTORY, SAFEBOOT, APP = "tasmota32c3-uart.factory.bin", "tasmota32c3-safeboot.bin", "tasmota32c3-uart.bin"
# file: (where it goes in the flash, SHA-256 of the file)
IMAGES = {
    FACTORY: (0x0, "11f3d5f3817a000c52c0f292fdb60c41b2c4c487a3d0688749d4ffacdcec72ba"),
    SAFEBOOT: (0x10000, "cc67441e92276a49bf5f6cf6e38db8a18224f2b64041d1b610ea0eed2245150f"),
    APP: (0xE0000, "cd7f55e54b9ca8339c519fac3a8bfdb3e499008bcb48d18f1df1ab865c0b0b36"),
}

# --- how a flash is recognised -----------------------------------------------
# Three short reads: the partition table, and the first 288 bytes at each of
# the two places an application starts. Those 288 bytes hold the SHA-256 of the
# build, so they differ between any two builds. Each is kept here as a SHA-256.
TABLE_AT, TABLE_LEN, HEAD_LEN = 0x8000, 0xC00, 288
READS = ((TABLE_AT, TABLE_LEN), (0x10000, HEAD_LEN), (0xE0000, HEAD_LEN))
OUR_TABLE = "df5164adef86e2e25528e7ff467f688838d319dd4515ba1a2ba41a9d35a4b73f"
# release: (recovery image at 0x10000, firmware at 0xe0000)
OURS = {
    "0.1.0": ("32a60983b767c97f8f699f63a3bc39602bb062e565bae971c239631a30b31565",
              "0d3d51fb0ea14f97328ef0f942ddb5882761debe2a9ab7e99dda9f3dc3980b37"),
    "0.1.1": ("f225ab3640b5d01aa1cf24beaa2b62796ffa5eb1df12c97f6c982328782b74ea",
              "c0dd9f8a0d0cad9a59abdcf3d651857c10a676c35b5a8e30d4fedc7e5118b3aa"),
    "0.1.2": ("22f4ac5a6e81690559b48f9e40d2e4aef1a5e7f11b5615ce8db54fb86063f2fe",
              "b25e0e1610e397bcec4126c29e57661e2a59903b57bf790a5002a83f07685629"),
    "0.1.3": ("2452099738ecfaed10c892366cb33363e29116d38e317ec31e2c3542d48d3037",
              "e41af8be3400fbd71302dfc4036c2c266215e17f913e54abdd9154f12a81d6c7"),
}
# What `Status 2` answers as its Version ends with: "(uart)" on these releases, and
# "(uart-<release>)" on every one since.
UNNUMBERED = ("0.1.0", "0.1.1", "0.1.2")
VERSION = re.compile(r"\(uart(?:-(\d+\.\d+\.\d+))?\)$")
# What a SuperMini comes with: (partition table, application at 0x10000).
AS_SOLD = {
    # Arduino sketch built 2023-02-08 with ESP-IDF v4.4.4, seen on two boards
    ("148b959cbff1c38aa8e1d5c0ba9d612c54997b945e56a63f41223eef650653a1",
     "bccc08596ca8a51d81af22236db589729b158206190cd1a083f8fdb50954a715"),
}

BY_ID = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_*-if00"
MAC_RE = re.compile(r"((?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2})")
WITHHELD = "(a line that could have the password in it was left out)"
# the last line Tasmota's setup() logs: "Project uart - <device name> Version 16.1.0(uart-0.1.3)-..."
BANNER = re.compile(r"\bProject \S+ - .* Version ")
RESTARTED = "(the board restarted)"  # the chip's own first line, which no setting can turn off
# Which images to write by hand, with esptool, to a board this script won't write to.
BY_HAND = (f"A board that had this firmware and has settings to keep, as when an update was interrupted: "
           f"{SAFEBOOT} at 0x10000 and {APP} at 0xe0000, which leave the settings where they are. "
           f"A new or empty board: {FACTORY} at 0, as firmware/README.md says; that one may clear the settings.")
INTERRUPTED_WRITE = ("Interrupted while the firmware was being written. This board is NOT finished and may not "
                     "start: do it again, with --mac if it is in the site's list already. If the script then "
                     "doesn't recognise what is on it, write it by hand. " + BY_HAND)
# every place Tasmota can send its log to, other than USB
LOGS = ("SysLog", "WebLog", "MqttLog", "FileLog")


class Stop(Exception):
    """Something this script must not go past. The message is for the person."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- the site file -----------------------------------------------------------
def read_site(path: pathlib.Path) -> dict[str, str]:
    """`key = value` lines: ssid, loghost, and optionally logport and nm-connection."""
    site = {"logport": "514"}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, eq, value = line.partition("=")
        key, value = key.strip().lower(), value.strip()
        if not eq or key not in ("ssid", "loghost", "logport", "nm-connection") or not value:
            raise Stop(f"{path}, line {number}: expected ssid, loghost, logport or nm-connection, then = and a value")
        if key == "ssid" and re.search(r"(password|wifitest)\d*(?=$|[ ='/])", value, re.IGNORECASE):
            # The firmware leaves what follows these words out of its log and its answers.
            raise Stop(f"{path}, line {number}: a Wi-Fi name with the word 'password' or 'wifitest' in it can't be read "
                       "back from the board, so this script can't check it. Join that network by hand.")
        site[key] = value
    for key in ("ssid", "loghost"):
        if key not in site:
            raise Stop(f"{path}: no {key}")
    # A single character is no host, and to Tasmota `LogHost 1` means "the default".
    if not re.fullmatch(r"[A-Za-z0-9.:-]{2,}", site["loghost"]):
        raise Stop(f"{path}: loghost is not a host name or an address")
    # Tasmota takes `LogPort 1` as "the default", 514. The board answers with the number as it
    # writes it, so a leading zero or a digit outside ASCII would never read back as set.
    if not re.fullmatch(r"[1-9][0-9]{0,4}", site["logport"]) or not 1 < int(site["logport"]) < 65536:
        raise Stop(f"{path}: logport is not a port number from 2 to 65535")
    if (not sendable(site["ssid"]) or len(site["ssid"]) > 32 or set(site["ssid"]) & set('"\\')
            or site["ssid"] in ("0", "1", "?")):  # to Tasmota those three mean: none, the default, tell me
        raise Stop(f"{path}: the ssid can't be sent as one command: it has a ; a quote, a backslash "
                   "or a character outside ASCII, is over 32 characters, or is just 0, 1 or ?")
    if len(site["loghost"]) > 64:
        raise Stop(f"{path}: the loghost is over 64 characters")
    site.setdefault("nm-connection", site["ssid"])
    return site


def sendable(text: str) -> bool:
    """Whether Tasmota takes this whole, as the value of a command on a line of its own.

    Its USB console drops every byte that isn't printable ASCII, and a command
    loses the spaces before its value. A ; is refused as well: a line with one
    is only safe while no Backlog is in front of it. { and } are fine, because
    nothing here is sent through Backlog: see Console.send.
    """
    return bool(text) and text == text.strip() and ";" not in text and text.isascii() and text.isprintable()


def wifi_password(connection: str) -> str:
    """The saved password of a NetworkManager connection, or a typed one. Never shown."""
    password = ""
    for prefix in ([], ["sudo", "-n"]):
        try:
            done = subprocess.run(
                [*prefix, "nmcli", "--show-secrets", "--escape", "no", "--get-values",
                 "802-11-wireless-security.psk", "connection", "show", "id", connection],
                capture_output=True, text=True)
        except FileNotFoundError:
            break
        password = done.stdout.rstrip("\n") if done.returncode == 0 else ""
        if password:
            break
    if not password:
        if not sys.stdin.isatty():
            raise Stop(f"NetworkManager has no saved password for a connection called {connection!r}, "
                       "and there is no terminal to ask at. Save that network on this computer, "
                       "or name the saved one with nm-connection in the site file.")
        password = getpass.getpass(f"No saved connection {connection!r}. Wi-Fi password (not shown): ")
    if not 8 <= len(password) <= 64 or not sendable(password):
        raise Stop("The Wi-Fi password can't be sent: it must be 8 to 64 ASCII characters, "
                   "with no ; and no space at either end.")
    return password


# --- which board ---------------------------------------------------------------
def norm_mac(text: str) -> str:
    return text.replace("-", ":").upper()


def connected() -> dict[str, str]:
    """MAC: port, for every ESP32 with its own USB that is plugged in."""
    found = {}
    for path in sorted(glob.glob(BY_ID)):
        match = MAC_RE.search(os.path.basename(path))
        if match:
            found[norm_mac(match.group(1))] = path
    return found


def check_ignored(listing: pathlib.Path) -> None:
    """Stop if the list of boards would be a file that git could publish from this repository."""
    path = listing.resolve()
    if REPO not in path.parents:
        return
    try:
        answer = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", str(path)]).returncode
    except FileNotFoundError:  # no git, so no commit either
        return
    if answer == 1:  # 0 is ignored; anything else means this isn't a git checkout
        raise Stop(f"The list of boards would be {listing}, which git doesn't ignore, and it holds MAC "
                   "addresses and your Wi-Fi name. Keep the site file in config/, or outside this repository.")


def done_macs(listing: pathlib.Path) -> set[str]:
    if not listing.exists():
        return set()
    return {norm_mac(m.group(1)) for line in listing.read_text().splitlines() if (m := MAC_RE.search(line))}


def choose(boards: dict[str, str], done: set[str], wanted: str | None) -> str | None:
    """The MAC to work on, None if there is nothing to do yet. Stops if it would have to guess."""
    if wanted:
        if wanted not in boards:
            raise Stop(f"No board with MAC {wanted} is connected.")
        return wanted
    new = [mac for mac in boards if mac not in done]
    if len(new) > 1:
        raise Stop(f"{len(new)} boards are connected that this site's list doesn't have: "
                   + ", ".join(new) + ". Leave one plugged in, or pick one with --mac.")
    return new[0] if new else None


# --- what is on the flash ------------------------------------------------------
def classify(table: bytes, low: bytes, high: bytes) -> str:
    """'empty', 'as-sold', one of our releases, or 'unknown'."""
    if all(set(part) == {0xFF} for part in (table, low, high)):
        return "empty"
    prints = (sha256(table), sha256(low), sha256(high))
    if prints[:2] in AS_SOLD:
        return "as-sold"
    if prints[0] == OUR_TABLE:
        for release, (_, app) in OURS.items():
            if prints[2] == app and any(prints[1] == boot for boot, _ in OURS.values()):
                return release
    return "unknown"


def release_of(version: str) -> str | None:
    """The release a `Status 2` Version names, "" if it is this firmware from before it
    named one, None if it isn't this firmware."""
    found = VERSION.search(version)
    return (found.group(1) or "") if found else None


def answers_as(release: str) -> str:
    """What the Version of that release ends with."""
    return "(uart)" if release in UNNUMBERED else f"(uart-{release})"


def plan(kind: str, low: bytes) -> list[str]:
    """The image files to write, in order. [] when the fingerprints say the board is up to date.

    The fingerprints are of each image's first 288 bytes only, so [] is not yet
    "nothing to write": flash() then has the chip hash all of both images.
    """
    if kind in ("empty", "as-sold"):
        return [FACTORY]
    if kind == RELEASE and sha256(low) == OURS[RELEASE][0]:
        return []
    if kind in OURS:
        return [SAFEBOOT, APP]  # these two leave the settings where they are
    raise Stop("This board holds something this script doesn't recognise. Nothing was written to it. "
               "If it is meant to become a console adapter, write it by hand. " + BY_HAND)


def open_chip(port: str):
    """esptool's connection to the chip's loader. The port is closed again if that fails."""
    import serial
    from esptool.cmds import detect_chip

    # detect_chip opens a port it is given by name, and leaves it open when it raises
    link = serial.serial_for_url(port, exclusive=True, do_not_open=True)
    link.open()
    try:
        return detect_chip(link)
    except BaseException:
        link.close()
        raise


def flash_size(esp) -> int:
    """The size of the flash in bytes, from esptool's own table of the codes that chips answer with."""
    from esptool.cmds import detect_flash_size
    from esptool.util import flash_size_bytes

    name = detect_flash_size(esp)  # such as "4MB", or None for a code it doesn't know
    if name is None:
        raise Stop(f"esptool doesn't know the size of this flash chip (its ID is {esp.flash_id():#08x}). "
                   "Nothing was written to it.")
    return flash_size_bytes(name)


def blank_md5(size: int) -> str:
    """The MD5 of `size` bytes of 0xFF, without holding them all at once."""
    md5, block = hashlib.md5(), b"\xff" * 65536
    for _ in range(size // len(block)):
        md5.update(block)
    md5.update(block[:size % len(block)])
    return md5.hexdigest()


def not_whole(esp, images: dict[str, bytes]) -> list[str]:
    """Of the two images that keep the settings, those that the flash doesn't hold from end to end.

    The chip hashes (MD5) as many bytes as the image has, from where it goes. A
    write that was cut short leaves the image's first bytes, and so its
    fingerprint, with something else after them. Never the factory image: that
    one is only for a board without our partition table.
    """
    return [name for name in (SAFEBOOT, APP)
            if esp.flash_md5sum(IMAGES[name][0], len(images[name])).lower() != hashlib.md5(images[name]).hexdigest()]


def load_images(folder: pathlib.Path | None) -> dict[str, bytes]:
    """The three image files, checked against the SHA-256 this script was written for."""
    if folder is None:
        folder = REPO / "tmp" / f"firmware-{RELEASE}"
        # by content, not by name: a fetch that was cut short is fetched again
        if not all((folder / name).is_file() and sha256((folder / name).read_bytes()) == want
                   for name, (_, want) in IMAGES.items()):
            print(f"Fetching the firmware-{RELEASE} branch for the images", flush=True)
            folder.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "-C", str(REPO), "fetch", "-q", "origin", f"firmware-{RELEASE}"], check=True)
            for name in IMAGES:
                blob = subprocess.run(["git", "-C", str(REPO), "show", f"FETCH_HEAD:{name}"],
                                      check=True, capture_output=True).stdout
                (folder / name).write_bytes(blob)
    images = {}
    for name, (_, want) in IMAGES.items():
        data = (folder / name).read_bytes()
        if sha256(data) != want:
            raise Stop(f"{folder / name} is not release {RELEASE}: its SHA-256 is {sha256(data)}, not {want}.")
        images[name] = data
    return images


def flash(port: str, mac: str, images: dict[str, bytes], dry_run: bool) -> tuple[str, list[str]]:
    """Look at the board's flash and write what it needs. Returns what was there and what was written."""
    from esptool.cmds import attach_flash, erase_flash, read_flash, reset_chip, run_stub, write_flash

    esp = open_chip(port)
    try:
        if esp.CHIP_NAME != "ESP32-C3":
            raise Stop(f"This is an {esp.CHIP_NAME}, not an ESP32-C3. Nothing was written to it.")
        chip_mac = ":".join(f"{byte:02X}" for byte in esp.read_mac())
        if chip_mac != mac:
            raise Stop("The chip's MAC isn't the one in its USB name. Nothing was written to it.")
        esp = run_stub(esp)
        attach_flash(esp)
        size = flash_size(esp)
        if size < 4 * 1024 * 1024:
            raise Stop("This board has less than 4 MB of flash. Nothing was written to it.")
        table, low, high = (read_flash(esp, at, length, None, no_progress=True) for at, length in READS)
        kind = classify(table, low, high)
        if kind == "empty":
            # Three blank places don't make a blank flash: have the chip hash all of it.
            if esp.flash_md5sum(0, size) != blank_md5(size):
                kind = "unknown"
        print(f"On the board: {describe(kind)}", flush=True)
        files = plan(kind, low)
        if kind == RELEASE and not files:
            files = not_whole(esp, images)
            print("The chip's MD5 of each of the two images: "
                  + ("right" if not files else "wrong for " + ", ".join(files)
                     + ", as after a write that was cut short"), flush=True)
        if files and not dry_run:
            try:
                if files == [FACTORY]:
                    erase_flash(esp)
                # write_flash has the chip hash (MD5) what it wrote, and raises if that differs
                write_flash(esp, [(IMAGES[name][0], images[name]) for name in files])
            except KeyboardInterrupt:
                raise Stop(INTERRUPTED_WRITE) from None
            table, low, high = (read_flash(esp, at, length, None, no_progress=True) for at, length in READS)
            if classify(table, low, high) != RELEASE or not_whole(esp, images):
                raise Stop(f"After writing, the flash doesn't read back as release {RELEASE}.")
        return kind, files
    finally:
        try:
            reset_chip(esp, "hard-reset")
        except Exception as error:  # keep the reason we got here, if there is one
            print(f"The board could not be restarted: {error}", file=sys.stderr)
        finally:
            esp._port.close()


def describe(kind: str) -> str:
    return {"empty": "nothing, the flash is empty",
            "as-sold": "the sketch a SuperMini is sold with",
            "unknown": "something this script doesn't recognise"}.get(kind, f"this firmware, release {kind}")


# --- talking to Tasmota over USB -----------------------------------------------
class Console:
    """The board's USB serial port, opened so that the board is not reset.

    pyserial would set DTR and RTS as it opens, which an ESP32-C3 takes as a
    reset. A plain open with HUPCL off leaves them alone.
    """

    def __init__(self, port: str, log, secret: str | None = None):
        self.port, self.log, self.secret, self.fd, self.pending = port, log, secret, None, b""
        self.ready = []     # whole lines that have arrived and nobody has taken yet
        self.quiet = False  # while True, nothing the board prints is shown or handed on as text
        self.cut = False    # the next line began while it was quiet, and isn't shown either
        self.started = time.monotonic()  # when the board last restarted, as far as this knows

    def _open(self) -> bool:
        try:
            fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError:
            return False
        try:
            attrs = termios.tcgetattr(fd)
            attrs[0] = attrs[1] = attrs[3] = 0  # raw: no input, output or line processing
            attrs[2] = (attrs[2] | termios.CLOCAL | termios.CREAD | termios.CS8) & ~termios.HUPCL
            attrs[4] = attrs[5] = termios.B115200
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except termios.error:  # it went away again, as it does while the board restarts
            os.close(fd)
            return False
        self.fd = fd
        return True

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def lines(self, seconds: float):
        """Yield the lines that arrive within `seconds`. The port may go away and come back.

        A caller may stop taking lines at any one: the rest stay for the next call.
        """
        end = time.monotonic() + seconds
        while True:
            while self.ready:
                raw = self.ready.pop(0)
                if raw.startswith(b"ESP-ROM:"):
                    self.started = time.monotonic()
                line = self.shown(raw.decode("utf-8", "replace").rstrip("\r"))
                if self.cut:
                    self.cut, line = False, WITHHELD
                self.log(line)
                yield line
            if (left := end - time.monotonic()) <= 0:
                return
            if self.fd is None and not self._open():
                time.sleep(min(0.25, left))
                continue
            try:
                ready, _, _ = select.select([self.fd], [], [], min(0.25, left))
                chunk = os.read(self.fd, 4096) if ready else None
            except BlockingIOError:
                chunk = None
            except OSError:
                chunk = b""
            if chunk == b"":  # the board restarted, or was unplugged
                self.close()
                self.pending = b""
                time.sleep(min(0.25, left))
            elif chunk:
                *whole, self.pending = (self.pending + chunk).split(b"\n")
                self.ready += whole

    def shown(self, line: str) -> str:
        """What may be shown, and handed on, of a line the board printed."""
        if self.quiet:
            return RESTARTED if line.startswith("ESP-ROM:") else WITHHELD
        if self.secret and self.secret in line:
            return WITHHELD
        return line

    def loud(self) -> None:
        """End the quiet. What arrived during it is dropped, and a line that began during it
        stays unshown when its end arrives."""
        self.quiet, self.cut = False, self.cut or bool(self.pending)
        self.ready.clear()

    def send(self, command: str) -> None:
        """Send one command on a line of its own. Never a Backlog.

        Backlog cuts its line at each ; but not while the { and } before it
        don't pair up, so a value with a { in it would swallow the command that
        follows: a password would become part of another setting, and be shown.
        """
        if command.lstrip().lower().startswith("backlog"):
            raise Stop("This script sends each command on its own, not through Backlog. Nothing was sent.")
        end = time.monotonic() + 10
        while self.fd is None and not self._open():
            if time.monotonic() > end:
                raise Stop("The board's USB port has gone away.")
            time.sleep(0.25)
        data = command.encode() + b"\n"
        while data:
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                if time.monotonic() > end:
                    raise Stop("The board's USB port takes no more data.") from None
                select.select([], [self.fd], [], 1)
            except OSError:
                self.close()
                raise Stop("The board's USB port went away while a command was being sent.") from None

    def settle(self, seconds: float = 20.0, after_banner: float = 5.0) -> None:
        """Listen, and send nothing, until Tasmota has started.

        A byte sent before that can leave the USB console deaf: the board prints
        but takes no command, also after it restarts itself. firmware/README.md
        has what was seen.

        Tasmota prints `Info1` once the network is up, which is what was tested.
        A board with no Wi-Fi yet never prints it. For that board this goes by
        the line `Project uart - ... Version ...`: in Tasmota 16.1.0 it is
        the last thing setup() logs before the loop that reads the console
        begins (tasmota.ino), and `after_banner` seconds after it are taken as
        enough. That is from reading the source, not tried on a board without
        Wi-Fi. With neither line, the whole of `seconds` is waited.
        """
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            for line in self.lines(left):
                if "Info1" in line:
                    return
                if BANNER.search(line):
                    end = min(end, time.monotonic() + after_banner)
                    break  # and listen again, for no longer than that
            else:
                return

    def rest(self) -> None:
        """Listen until the board has been up for 11 seconds. For before it is restarted again.

        Tasmota counts the restarts that come within 10 seconds of the one before,
        and from the second one on it starts to reset settings.
        """
        for _ in self.lines(self.started + 11 - time.monotonic()):
            pass

    def usb_restart(self) -> None:
        self.rest()
        self.close()
        usb_restart(self.port)
        wait_for(self.port, 30)
        self.started = time.monotonic()

    def question(self, command: str) -> None:
        """Send a command whose answer is wanted, after taking every line that has arrived already.

        An answer that is still waiting from an earlier command, such as the
        second of two to a question that was sent twice, would otherwise be
        taken for the answer to this one.
        """
        for _ in self.lines(0.05):
            pass
        self.send(command)

    def ask(self, command: str, key: str, seconds: float = 4.0, attempts: int = 3, optional: bool = False):
        """Send a command that has no secret in it, and return the value Tasmota answers under `key`."""
        for _ in range(attempts):
            self.question(command)
            for line in self.lines(seconds):
                value = reply(line, key)
                if value is not None:
                    return value
        if optional:
            return None
        raise Stop(f"The board didn't answer {command!r}.")

    def level(self, name: str, new: str = "") -> str | None:
        """A log level setting, such as SysLog, after setting it if `new` is given.

        None only if the board answered that it has no such command, as Tasmota
        does with {"Command":"Unknown","Input":"FILELOG"}. No answer at all
        stops: silence must never be read as "that log is off".
        """
        command = f"{name} {new}".strip()
        for _ in range(2):
            self.question(command)
            for line in self.lines(2):
                value = reply(line, name)
                if isinstance(value, dict):  # {"2": {"Active": "2"}}
                    value = next(iter(value), None)
                if value is not None:
                    return str(value)
                if reply(line, "Command") == "Unknown" and str(reply(line, "Input")).upper().split(" ")[0] == name.upper():
                    return None
        raise Stop(f"The board didn't answer {command!r}.")


# How Tasmota logs its answer to a command: `RSL: RESULT = {...}`, and while MQTT is
# connected `MQT: stat/<topic>/RESULT = {...}`, with STATUS5 and such for RESULT after
# a Status command. What it sends by itself (tele/.../STATE, INFO1, LWT) is no answer.
# The MQTT form is from Tasmota's source: no board with MQTT has been tried.
ANSWER = re.compile(r"\b(?:RSL: \S+|MQT: \S+/(?:RESULT|STATUS\d*)) = (\{.*)")


def reply(line: str, key: str):
    """The value under `key` if this log line is Tasmota's JSON answer with it, else None."""
    found = ANSWER.search(line)
    if not found:
        return None
    try:
        answer = json.loads(found.group(1))
    except ValueError:
        return None
    if not isinstance(answer, dict):
        return None
    for have, value in answer.items():
        if have.lower() == key.lower():
            return value
    return None


def read_settings(con: Console) -> dict[str, str]:
    net = con.ask("Status 5", "StatusNET")
    syslog = con.level("SysLog") or ""
    return {
        "version": con.ask("Status 2", "StatusFWR").get("Version", ""),
        "hostname": net.get("Hostname", ""),
        "ip": net.get("IPAddress", ""),
        "mac": norm_mac(net.get("Mac", "")),
        "ssid": str(con.ask("SSId1", "SSId1")),
        "loghost": str(con.ask("LogHost", "LogHost")),
        "logport": str(con.ask("LogPort", "LogPort")),
        "syslog": str(syslog),
        "conallow": str(con.ask("ConAllow", "ConAllow")),
    }


def joined(con: Console, seconds: float, required: bool) -> dict[str, str]:
    """The settings, read once the board has an address or the time is up."""
    end = time.monotonic() + seconds
    while True:
        have = read_settings(con)
        if have["ip"] not in ("", "0.0.0.0"):
            return have
        if time.monotonic() > end:
            if not required:
                return have
            raise Stop(f"The board hasn't joined the Wi-Fi after {seconds:.0f} seconds. Its settings were "
                       "written; check the network name and password, and that the network is in range. "
                       "--rejoin sends the password again.")
        for _ in con.lines(3):
            pass


def usb_restart(port: str) -> None:
    """Restart the board through its USB, as after writing. No setting changes.

    Unlike a restart that Tasmota does itself, this one also resets the chip's USB.
    """
    from esptool.cmds import reset_chip

    esp = open_chip(port)
    try:
        reset_chip(esp, "hard-reset")
    finally:
        esp._port.close()


def awake(con: Console) -> str:
    """Tasmota's version, once it has started and answers. For right after a restart."""
    con.settle()
    answer = con.ask("Status 2", "StatusFWR", seconds=3, attempts=3, optional=True)
    if answer is None:
        print("The board doesn't answer over USB; restarting it through USB", flush=True)
        con.usb_restart()
        con.settle()
        answer = con.ask("Status 2", "StatusFWR", seconds=3, attempts=3)
    return answer.get("Version", "")


def by_hand(levels: dict[str, str], in_log: bool = False) -> str:
    """What to tell the person when the logs may have been left off, or the password left in the log."""
    said = []
    if in_log:
        said.append("The log in the board's memory may still hold the line with the password. Unplug the "
                    "board and plug it in again, which empties that log, before anything else is sent to it.")
    if levels:
        said.append("Its logs may still be turned off. To turn them on again, restart the board "
                    "(unplug it and plug it in), then send it: Backlog0 "
                    + "; ".join(f"{name} {was}" for name, was in levels.items()))
    return " ".join(said)


def put_back(con: Console, levels: dict[str, str], restart: bool) -> bool:
    """Turn the logs on again after a failure, after a restart through USB if the log may hold
    the password. True if that was done and the logs are as they were."""
    try:
        con.loud()
        if restart:  # its log may hold the line with the password: only a restart empties it
            con.usb_restart()
            awake(con)
        return all(con.level(name, was) == was for name, was in levels.items())
    except BaseException:  # also a second Ctrl-C: whatever went wrong, the person needs the commands
        return False


def send_password(con: Console) -> None:
    """Give the board the Wi-Fi password in `con.secret`, so that it is logged nowhere.

    Tasmota writes each command it is given into its log, and that log goes
    wherever SysLog, WebLog, MqttLog and FileLog send it. All are off first, and
    stay off until the restart has emptied the log: turned on sooner, syslog
    would send the line with the password after all, because Tasmota keeps
    its log from the start in memory whatever the levels are, and sends all
    of it when SysLog is turned on (seen on one board). The restart is taken
    from the chip's own ESP-ROM line and nothing else. Every one of the four has
    to answer, with a level or with "no such command", before the password goes.
    """
    levels = {name: con.level(name) for name in LOGS}
    if levels["FileLog"] not in (None, "0"):
        # FileLog can't be put back: 11 to 14 delete the board's log files when they are set
        raise Stop(f"The board writes its log to a file (FileLog {levels['FileLog']}), which this script "
                   "doesn't turn off, because turning it on again can delete the log files. The password "
                   "wasn't sent. Send the board FileLog 0 yourself, run this again, and set FileLog after.")
    was_on = {name: was for name, was in levels.items() if was not in (None, "0")}
    in_log = False  # whether the board's log may hold the line with the password
    try:
        for name in was_on:
            if con.level(name, "0") != "0":
                raise Stop(f"The board didn't turn {name} off, so the password wasn't sent to it.")
        con.rest()  # the board restarts when it gets a password, and it was restarted just now
        # asked once more, and last: nothing but these four answers comes between them and the password
        if any(con.level(name) not in (None, "0") for name in LOGS):
            raise Stop("The board still logs somewhere, so the password wasn't sent to it.")
        con.quiet = in_log = True
        try:
            con.send(f"Password3 {con.secret}")
            print("Sent the Wi-Fi password; the board restarts", flush=True)
            restarted = any(line == RESTARTED for line in con.lines(20))
        finally:
            con.loud()
        if not restarted:
            raise Stop("The board didn't restart after the Wi-Fi password.")
        in_log = False
        awake(con)
        for name, was in was_on.items():
            if con.level(name, was) != was:
                raise Stop(f"The board didn't turn {name} on again.")
    except BaseException as error:
        # Never leave a board with its logs off, or with the password in its log, without
        # saying so, and never call that finished. The log is in the board's memory whatever
        # the levels are, so it is emptied (a restart through USB) also when no log was on.
        if not was_on and not in_log:
            raise
        restart = in_log
        if put_back(con, was_on, restart):
            note = " ".join(
                (["It was restarted through USB, which emptied its log."] if restart else [])
                + (["Its logs were turned on again, as they were."] if was_on else []))
            if isinstance(error, Stop):
                raise Stop(f"{error} {note}") from None
            print(f"\n{note}", file=sys.stderr)
            raise
        what = (str(error) if isinstance(error, Stop) else
                "Interrupted." if isinstance(error, KeyboardInterrupt) else f"{type(error).__name__}: {error}")
        raise Stop(f"{what.replace(con.secret, '(left out)')} {by_hand(was_on, restart)}") from None


def set_ssid(con: Console, ssid: str) -> None:
    """Give the board the Wi-Fi name, in a command of its own, and wait for the restart that follows.

    Tasmota restarts between one and two seconds after an SSID or a Password
    command (restart_flag in support_tasmota.ino), so a second line sent after
    the first could arrive as the board starts, which is when a byte can leave
    USB deaf. Each of the two therefore gets its own restart.
    """
    con.rest()
    con.send(f"SSID1 {ssid}")  # once only: sent again, it could arrive as the board starts
    print("Sent the Wi-Fi name; the board restarts to join", flush=True)
    if not any(line.startswith("ESP-ROM:") for line in con.lines(20)):
        raise Stop("The board didn't restart after the Wi-Fi name.")
    awake(con)


def configure(port: str, site: dict[str, str], rejoin: bool, dry_run: bool, log,
              release: str | None = None) -> dict[str, str]:
    """Join the Wi-Fi and point syslog at the site's server, changing only what differs.

    `release` is what the flash holds: the one this script writes, unless it wrote nothing.
    The firmware that answers has to be that one, as far as its Version tells.
    """
    release = RELEASE if release is None else release
    con = Console(port, log)
    try:
        version = awake(con)  # it has just been restarted
        if release_of(version) is None:
            raise Stop(f"The board answers as Tasmota {version!r}, which isn't this firmware.")
        if not version.endswith(answers_as(release)):
            raise Stop(f"The board answers as Tasmota {version!r}, but its flash holds release {release}, "
                       f"which answers {answers_as(release)}. It may have started its recovery image, "
                       "or another firmware than the one that was read.")
        have = read_settings(con)
        need_wifi = rejoin or have["ssid"] != site["ssid"]
        need_log = (have["loghost"], have["logport"], have["syslog"]) != (site["loghost"], site["logport"], "2")
        if dry_run:
            print("Would " + ("join the Wi-Fi and set syslog" if need_wifi and need_log else
                              "join the Wi-Fi" if need_wifi else
                              "set syslog" if need_log else "change no setting"), flush=True)
            return have if need_wifi else joined(con, 30, required=False)
        if need_wifi:
            con.secret = wifi_password(site["nm-connection"])
            # The password goes first. If anything stops this before the name is
            # set, the next run still sees another name and sends both again.
            send_password(con)
            if have["ssid"] != site["ssid"]:
                set_ssid(con, site["ssid"])
        if need_log:
            con.ask(f"LogHost {site['loghost']}", "LogHost")
            con.ask(f"LogPort {site['logport']}", "LogPort")
            con.level("SysLog", "2")
        have = joined(con, 90, required=True)
        wrong = [key for key, want in (("ssid", site["ssid"]), ("loghost", site["loghost"]),
                                       ("logport", site["logport"]), ("syslog", "2")) if have[key] != want]
        if wrong:
            raise Stop("The board didn't keep these settings: " + ", ".join(wrong))
        return have
    finally:
        con.close()


# --- one board, and the loop -----------------------------------------------------
def wait_for(port: str, seconds: float) -> None:
    end = time.monotonic() + seconds
    while not os.path.exists(port):
        if time.monotonic() > end:
            raise Stop("The board didn't come back on USB after its restart.")
        time.sleep(0.25)
    time.sleep(1.0)


def let_run(port: str, now=time.time, sleep=time.sleep) -> float:
    """Wait until the board has been on USB for 11 seconds, and return how long that took.

    Looking at the flash restarts the board. Tasmota counts a restart within
    10 seconds of the one before, here the plugging in, as the start of a loop
    (`FRC: Some settings have been reset (2)` in its log). Whether a board
    runs Tasmota isn't known before the flash is read, so every board waits.
    """
    try:
        age = now() - os.stat(port).st_ctime  # the port is made when the board appears on USB
    except OSError:
        age = 0.0
    wait = min(11.0, max(1.5, 11.0 - age))  # 1.5: let a port that has just appeared settle
    if wait > 2:
        print(f"Letting the board run for {wait:.0f} seconds before it is restarted", flush=True)
    sleep(wait)
    return wait


def prepare(mac: str, port: str, site: dict[str, str], images: dict[str, bytes], args, listing: pathlib.Path) -> None:
    print(f"\n=== Board {mac} at {datetime.datetime.now().astimezone().isoformat(timespec='seconds')}", flush=True)
    kind, written = flash(port, mac, images, args.dry_run)
    if args.dry_run:
        print("Would write: " + (", ".join(written) if written else "nothing"), flush=True)
        if kind not in OURS:
            return  # nothing on it to ask about its settings
    else:
        print("Wrote and checked: " + (", ".join(written) if written else "nothing, it is up to date"), flush=True)
    wait_for(port, 30)
    show = print if args.verbose else (lambda line: None)
    # after a write the board has to answer as the release written; a dry run wrote nothing
    have = configure(port, site, args.rejoin, args.dry_run, show, kind if args.dry_run else RELEASE)
    if have["mac"] and have["mac"] != mac:
        raise Stop("The board reports another MAC than its USB name has.")
    if have["conallow"].lower() != "none":
        print(f"Note: this board already lets these connect to its console: {have['conallow']}. Left as it is.")
    row = "\t".join((have["hostname"], mac, have["ip"], site["ssid"], f"{RELEASE if not args.dry_run else kind}"))
    print("\nName\tMAC\tAddress\tWi-Fi\tFirmware\n" + row, flush=True)
    if not args.dry_run:
        with listing.open("a") as out:
            out.write(datetime.datetime.now().astimezone().isoformat(timespec="seconds") + "\t" + row + "\n")
        print(f"Added to {listing}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("site", type=pathlib.Path, help="the site's settings, config/<site>.txt")
    parser.add_argument("--mac", type=norm_mac, help="work on this board, also if it is in the site's list already")
    parser.add_argument("--once", action="store_true", help="stop after one board")
    parser.add_argument("--dry-run", action="store_true",
                        help="say what would be done and write nothing. The board still restarts once")
    parser.add_argument("--rejoin", action="store_true", help="send the Wi-Fi settings even if the name is already set")
    parser.add_argument("--firmware", type=pathlib.Path,
                        help=f"a folder with the release {RELEASE} images, instead of fetching the branch")
    parser.add_argument("--verbose", action="store_true", help="show what the board prints (never the password)")
    args = parser.parse_args()
    busy = False  # read by the Ctrl-C branch below, also when that comes before the first board
    try:
        site = read_site(args.site)
        listing = args.site.with_suffix(".boards.tsv")
        check_ignored(listing)
        images = load_images(args.firmware)
        waiting, busy = False, False
        while True:
            busy = False
            boards = connected()
            mac = choose(boards, done_macs(listing), args.mac)
            if mac is None:
                if not waiting:
                    print("\nWaiting for a board that isn't in " + str(listing) + " (Ctrl-C to finish)", flush=True)
                    waiting = True
                time.sleep(1)
                continue
            waiting, busy = False, True
            let_run(boards[mac])
            prepare(mac, boards[mac], site, images, args, listing)
            if args.once or args.mac or args.dry_run:
                return 0
            print("Unplug it and plug in the next one.", flush=True)
    except Stop as stop:
        print(f"\nSTOPPED: {stop}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if busy:  # in the middle of a board: not a clean finish
            print("\nSTOPPED: interrupted while a board was being prepared. That board may not be finished: "
                  "do it again, with --mac if it is in the site's list already.", file=sys.stderr)
            return 2
        print("\nFinished.")
        return 0
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"\nSTOPPED: {error}", file=sys.stderr)
        return 2
    except Exception as error:
        if not type(error).__module__.startswith(("esptool", "serial")):
            raise
        print(f"\nSTOPPED: the chip's loader failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
