"""The parts of prepare_boards.py that need no board.

SPDX-License-Identifier: Apache-2.0

    uv run --no-project --with pytest pytest scripts/tests
"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import prepare_boards as pb  # noqa: E402

MAC_A, MAC_B = "02:00:00:00:00:0A", "02:00:00:00:00:0B"


def site_file(tmp_path, text):
    path = tmp_path / "site.txt"
    path.write_text(text)
    return path


def test_site_file_defaults(tmp_path):
    site = pb.read_site(site_file(tmp_path, "# a comment\nssid = example-net\nloghost = 192.0.2.10\n"))
    assert site == {"ssid": "example-net", "loghost": "192.0.2.10", "logport": "514", "nm-connection": "example-net"}


@pytest.mark.parametrize("text", [
    "ssid = example-net\n",                                   # no loghost
    "ssid = a;b\nloghost = 192.0.2.10\n",                     # would split a Backlog line
    "ssid = 0\nloghost = 192.0.2.10\n",                       # to Tasmota: no name at all
    "ssid = example-net\nloghost = 192.0.2.10; Reset 1\n",    # a command smuggled in
    "ssid = example-net\nloghost = 192.0.2.10\nlogport = 0\n",
    "ssid = example-net\nloghost = 192.0.2.10\npassword = x\n",  # passwords don't go in files
    'ssid = say "hi"\nloghost = 192.0.2.10\n',               # would break the board's JSON answer
    "ssid = " + "x" * 33 + "\nloghost = 192.0.2.10\n",
    "ssid = example-net\nloghost = 1\n",                     # to Tasmota: the default host
    "ssid = example-net\nloghost = 192.0.2.10\nlogport = 1\n",  # to Tasmota: the default port
    "ssid = example-net\nloghost = 192.0.2.10\nlogport = 0514\n",   # the board answers 514
    "ssid = example-net\nloghost = 192.0.2.10\nlogport = \u0665\u0661\u0664\n",  # digits, but not ASCII
    "ssid = example-net\nloghost = 192.0.2.10\nlogport = \uff15\uff11\uff14\n",
    "ssid = example-net\nloghost = 192.0.2.10\nlogport = 65536\n",
    "ssid = example-net\nloghost = 192.0.2.10\nlogport = 100000\n",
    "ssid = example-net\nloghost = 192.0.2.10\nlogport = +514\n",
])
def test_site_file_refuses(tmp_path, text):
    with pytest.raises(pb.Stop):
        pb.read_site(site_file(tmp_path, text))


@pytest.mark.parametrize("port", ["2", "514", "1514", "65535"])
def test_site_file_takes_a_port(tmp_path, port):
    site = pb.read_site(site_file(tmp_path, f"ssid = example-net\nloghost = 192.0.2.10\nlogport = {port}\n"))
    assert site["logport"] == port


def test_site_file_takes_a_name_with_braces(tmp_path):
    # fine, as long as nothing is sent through Backlog: see test_console_sends_no_backlog
    assert pb.read_site(site_file(tmp_path, "ssid = example{net\nloghost = 192.0.2.10\n"))["ssid"] == "example{net"


@pytest.mark.parametrize("name", ["my password", "Password1", "guest-WiFiTest", "thepassword", "guest password 2",
                                  "password's net", "wifitest/5G", "password=1"])
def test_site_file_refuses_a_name_the_firmware_would_hide(tmp_path, name):
    with pytest.raises(pb.Stop, match="line 1: a Wi-Fi name with the word"):
        pb.read_site(site_file(tmp_path, f"ssid = {name}\nloghost = 192.0.2.10\n"))


@pytest.mark.parametrize("name", ["password-less", "wifitests", "password.5G", "example"])
def test_site_file_takes_a_name_the_firmware_shows(tmp_path, name):
    assert pb.read_site(site_file(tmp_path, f"ssid = {name}\nloghost = 192.0.2.10\n"))["ssid"] == name


def test_console_sends_no_backlog():
    con = pb.Console("/nonexistent/port", lambda line: None)
    for line in ("Backlog0 SSID1 example{net; Password3 x", "backlog WebLog 2", " Backlog2 x"):
        with pytest.raises(pb.Stop, match="Backlog"):
            con.send(line)
    assert con.fd is None  # refused before the port was opened


def test_sendable():
    assert pb.sendable("correct horse battery")
    assert pb.sendable("with{one brace")
    for bad in ("", " lead", "trail ", "semi;colon", "new\nline", "caf\u00e9-net"):
        assert not pb.sendable(bad)


def test_quiet_console_shows_nothing_the_board_prints(tmp_path):
    import os
    fifo = tmp_path / "port"
    os.mkfifo(fifo)
    seen = []
    con = pb.Console(str(fifo), seen.append, "correct horse battery")
    con._open = lambda: True
    con.fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    write_end = os.open(fifo, os.O_WRONLY)
    con.quiet = True
    # one character of the password was lost on the way: an exact match would miss it
    os.write(write_end, b"CMD: Backlog0 SSID1 example-net; Password3 correct hrse battery\r\n"
                        b'RSL: INFO1 = {"Info1":{"Module":"x"}}\r\n'
                        b"ESP-ROM:esp32c3-api1-20210207\r\n")
    got = list(con.lines(0.5))
    os.close(write_end)
    con.close()
    assert got == seen == [pb.WITHHELD, pb.WITHHELD, pb.RESTARTED]


def test_choose_takes_the_only_new_board():
    boards = {MAC_A: "/dev/a", MAC_B: "/dev/b"}
    assert pb.choose(boards, {MAC_A}, None) == MAC_B
    assert pb.choose(boards, {MAC_A, MAC_B}, None) is None
    assert pb.choose({}, set(), None) is None


def test_choose_never_guesses_between_two_new_boards():
    with pytest.raises(pb.Stop):
        pb.choose({MAC_A: "/dev/a", MAC_B: "/dev/b"}, set(), None)


def test_choose_by_mac():
    boards = {MAC_A: "/dev/a", MAC_B: "/dev/b"}
    assert pb.choose(boards, {MAC_A}, MAC_A) == MAC_A
    with pytest.raises(pb.Stop):
        pb.choose({MAC_A: "/dev/a"}, set(), MAC_B)


def test_done_list_reads_macs_in_either_form(tmp_path):
    listing = tmp_path / "site.boards.tsv"
    assert pb.done_macs(listing) == set()
    listing.write_text("2026-01-31T09:30:00+00:00\tname\t02:00:00:00:00:0a\t192.0.2.50\n")
    assert pb.done_macs(listing) == {MAC_A}


def test_classify_empty_and_unknown():
    blank = (b"\xff" * pb.TABLE_LEN, b"\xff" * pb.HEAD_LEN, b"\xff" * pb.HEAD_LEN)
    assert pb.classify(*blank) == "empty"
    assert pb.classify(b"\x00" * pb.TABLE_LEN, blank[1], blank[2]) == "unknown"
    assert pb.classify(b"other" * 10, b"firmware", b"here") == "unknown"


def test_classify_by_fingerprint(monkeypatch):
    table, old_boot, old_app, new_boot, new_app, sketch = b"table", b"boot0", b"app0", b"boot1", b"app1", b"sketch"
    monkeypatch.setattr(pb, "OUR_TABLE", pb.sha256(table))
    monkeypatch.setattr(pb, "OURS", {"0.1.0": (pb.sha256(old_boot), pb.sha256(old_app)),
                                     "0.1.1": (pb.sha256(new_boot), pb.sha256(new_app))})
    monkeypatch.setattr(pb, "AS_SOLD", {(pb.sha256(b"their table"), pb.sha256(sketch))})
    monkeypatch.setattr(pb, "RELEASE", "0.1.1")
    assert pb.classify(table, old_boot, old_app) == "0.1.0"
    assert pb.classify(table, new_boot, new_app) == "0.1.1"
    # the firmware was updated over Wi-Fi, which leaves the older recovery image
    assert pb.classify(table, old_boot, new_app) == "0.1.1"
    assert pb.classify(b"their table", sketch, b"anything") == "as-sold"
    assert pb.classify(table, b"someone else's", new_app) == "unknown"
    assert pb.classify(b"another table", new_boot, new_app) == "unknown"

    assert pb.plan("empty", b"") == [pb.FACTORY]
    assert pb.plan("as-sold", sketch) == [pb.FACTORY]
    assert pb.plan("0.1.0", old_boot) == [pb.SAFEBOOT, pb.APP]
    assert pb.plan("0.1.1", old_boot) == [pb.SAFEBOOT, pb.APP]
    assert pb.plan("0.1.1", new_boot) == []
    with pytest.raises(pb.Stop):
        pb.plan("unknown", b"")


def test_release_written_is_one_it_recognises():
    assert pb.RELEASE in pb.OURS
    assert len(set(pb.OURS.values())) == len(pb.OURS)  # no two releases with the same fingerprints
    assert {pb.IMAGES[pb.FACTORY][0], pb.IMAGES[pb.SAFEBOOT][0], pb.IMAGES[pb.APP][0]} == {0, 0x10000, 0xE0000}


def test_the_tables_of_releases_agree():
    hashes = [value for pair in pb.OURS.values() for value in pair] + [want for _, want in pb.IMAGES.values()]
    assert all(pb.re.fullmatch(r"[0-9a-f]{64}", value) for value in hashes)
    assert len(set(hashes)) == len(hashes)                 # nothing pasted twice
    assert list(pb.OURS) == sorted(pb.OURS, key=lambda release: tuple(map(int, release.split("."))))
    assert pb.RELEASE == list(pb.OURS)[-1]                 # it writes the newest one it knows
    assert set(pb.UNNUMBERED) < set(pb.OURS) and pb.RELEASE not in pb.UNNUMBERED


def test_every_older_release_is_updated_with_the_two_images_that_keep_the_settings():
    older = [release for release in pb.OURS if release != pb.RELEASE]
    assert older == ["0.1.0", "0.1.1", "0.1.2"]
    for release in older:
        assert pb.plan(release, b"whatever recovery image") == [pb.SAFEBOOT, pb.APP]
        assert "release " + release in pb.describe(release)
    # the release it writes, with an older recovery image, as after an update over Wi-Fi
    assert pb.plan(pb.RELEASE, b"an older recovery image") == [pb.SAFEBOOT, pb.APP]


@pytest.mark.parametrize("version, release", [
    ("16.1.0(uart)", ""),                    # up to 0.1.2
    ("16.1.0(uart-0.1.3)", "0.1.3"),
    ("16.1.0(uart-0.2.10)", "0.2.10"),       # one this script doesn't know yet is still this firmware
    ("16.1.0(tasmota32)", None),
    ("16.1.0(uart-0.1.3)-safeboot", None),
    ("16.1.0(uart-)", None),
    ("16.1.0(uart-0.1)", None),
    ("16.1.0(uartx)", None),
    ("16.1.0(gps-0.1.3)", None),
    ("", None),
])
def test_which_release_a_version_names(version, release):
    assert pb.release_of(version) == release


def test_what_each_release_answers():
    assert [pb.answers_as(release) for release in pb.OURS] == ["(uart)", "(uart)", "(uart)", "(uart-0.1.3)"]
    assert pb.answers_as(pb.RELEASE) == "(uart-0.1.3)"


def test_reply():
    line = '09:22:02.383 23:52:01.254 RSL: RESULT = {"Timezone":"+00:00"}'
    assert pb.reply(line, "timezone") == "+00:00"
    assert pb.reply(line, "LogHost") is None
    assert pb.reply("09:22:02.381 CMD: Timezone 0", "Timezone") is None
    assert pb.reply('RSL: STATUS5 = {"StatusNET":{"Hostname":"x"', "StatusNET") is None  # cut short


def test_reply_also_in_the_form_logged_while_mqtt_is_connected():
    assert pb.reply('09:22:02.383 MQT: stat/tasmota_00000A/RESULT = {"WebLog":2}', "WebLog") == 2
    assert pb.reply('MQT: stat/tasmota_00000A/STATUS5 = {"StatusNET":{"Hostname":"x"}}', "StatusNET") == {"Hostname": "x"}
    # what the board sends by itself is no answer to a command
    assert pb.reply('MQT: tele/tasmota_00000A/STATE = {"WebLog":2}', "WebLog") is None
    assert pb.reply('MQT: tele/tasmota_00000A/LWT = Online', "LWT") is None
    assert pb.reply('RSL: RESULT = ["WebLog"]', "WebLog") is None


def test_console_leaves_out_lines_with_the_password(tmp_path):
    import os
    secret = "correct horse battery"
    fifo = tmp_path / "port"
    os.mkfifo(fifo)
    seen = []
    con = pb.Console(str(fifo), seen.append, secret)
    con._open = lambda: True  # a pipe is not a terminal
    read_end = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    write_end = os.open(fifo, os.O_WRONLY)
    con.fd = read_end
    os.write(write_end, f"CMD: Backlog0 SSID1 example-net; Password3 {secret}; SysLog 2\r\n"
                        'RSL: RESULT = {"Password1":"****"}\r\n'.encode())
    got = list(con.lines(0.5))
    os.close(write_end)
    con.close()
    assert got == seen == [pb.WITHHELD, 'RSL: RESULT = {"Password1":"****"}']
    assert secret not in "".join(got)


def test_a_line_that_began_while_quiet_stays_unshown(tmp_path):
    import os
    fifo = tmp_path / "port"
    os.mkfifo(fifo)
    seen = []
    con = pb.Console(str(fifo), seen.append, "correct horse battery")
    con._open = lambda: True
    con.fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    write_end = os.open(fifo, os.O_WRONLY)
    con.quiet = True
    os.write(write_end, b"CMD: Password3 correct hrse")  # no line end yet, and a character lost
    assert list(con.lines(0.3)) == []
    con.loud()
    os.write(write_end, b" battery\r\nRSL: RESULT = {\"Password1\":\"****\"}\r\n")
    got = list(con.lines(0.5))
    os.close(write_end)
    con.close()
    assert got == seen == [pb.WITHHELD, 'RSL: RESULT = {"Password1":"****"}']


def boot_console(tmp_path, text):
    import os
    fifo = tmp_path / "port"
    os.mkfifo(fifo)
    con = pb.Console(str(fifo), lambda line: None)
    con._open = lambda: True
    con.fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    write_end = os.open(fifo, os.O_WRONLY)
    os.write(write_end, text)
    return con, write_end


BOOT = (b"ESP-ROM:esp32c3-api1-20210207\r\n"
        b"00:00:00.100 Project tasmota - Tasmota Version 16.1.0(uart-0.1.3)-3_3_0(2026-12-01T00:00:00)\r\n")


def test_settle_stops_at_info1(tmp_path):
    import os
    import time
    con, write_end = boot_console(tmp_path, BOOT + b'00:00:03.000 RSL: INFO1 = {"Info1":{"Module":"x"}}\r\n')
    began = time.monotonic()
    con.settle(seconds=10, after_banner=5)
    os.close(write_end)
    con.close()
    assert time.monotonic() - began < 2


def test_settle_without_wifi_goes_by_the_last_line_of_setup(tmp_path):
    import os
    import time
    con, write_end = boot_console(tmp_path, BOOT)
    began = time.monotonic()
    con.settle(seconds=10, after_banner=0.5)
    took = time.monotonic() - began
    os.close(write_end)
    con.close()
    assert 0.4 < took < 3


def test_settle_waits_the_whole_time_when_the_board_prints_neither(tmp_path):
    import os
    import time
    con, write_end = boot_console(tmp_path, b"ESP-ROM:esp32c3-api1-20210207\r\n")
    began = time.monotonic()
    con.settle(seconds=1, after_banner=0.1)
    took = time.monotonic() - began
    os.close(write_end)
    con.close()
    assert took >= 1


def test_blank_md5_is_the_md5_of_that_many_ff():
    import hashlib
    for size in (0, 1, 65535, 65536, 65537, 4 * 65536 + 123):
        assert pb.blank_md5(size) == hashlib.md5(b"\xff" * size).hexdigest()


def test_a_board_just_plugged_in_runs_11_seconds_before_its_first_restart(tmp_path):
    import os
    port = tmp_path / "port"
    port.write_text("")
    made = os.stat(port).st_ctime
    slept = []
    assert pb.let_run(str(port), now=lambda: made + 2, sleep=slept.append) == pytest.approx(9)
    assert pb.let_run(str(port), now=lambda: made + 3600, sleep=slept.append) == 1.5
    assert pb.let_run(str(port), now=lambda: made - 50, sleep=slept.append) == 11   # the clock was set back
    assert pb.let_run(str(tmp_path / "gone"), sleep=slept.append) == 11
    assert slept == [pytest.approx(9), 1.5, 11, 11]


SECRET = "correct horse battery"
STARTING = ["ESP-ROM:esp32c3-api1-20210207",
            "00:00:00.100 Project tasmota - Tasmota Version 16.1.0(uart-0.1.3)-3_3_0(2026-12-01T00:00:00)",
            'RSL: INFO1 = {"Info1":{}}']


class FakeBoard(pb.Console):
    """A Console with a board behind it that answers as Tasmota does, and no port."""

    settings = {}      # shared by every console in a test, as the board outlives them
    sent = []          # every command, in order
    restarts = True    # whether the board restarts when it is given a Wi-Fi password
    deaf = False       # prints, but takes no command, until it is restarted through USB
    deaf_after = None  # goes deaf once this many commands have been sent
    mute = set()       # commands it takes but never answers
    stuck = set()      # settings it answers for but doesn't change
    interrupt = None   # the person presses Ctrl-C as this command is sent

    def __init__(self, port, log, secret=None):
        super().__init__(port, log, secret)
        self.queue = []

    def _open(self):
        return True

    def close(self):
        pass

    def lines(self, seconds):
        while self.queue:
            line = self.shown(self.queue.pop(0))
            self.log(line)
            yield line

    def send(self, command):
        cls = type(self)
        if command.lower().startswith("backlog"):
            return super().send(command)  # which refuses
        if cls.deaf_after is not None and len(cls.sent) >= cls.deaf_after:
            cls.deaf = True
        cls.sent.append(command)
        name, _, value = command.partition(" ")
        if name == cls.interrupt:
            raise KeyboardInterrupt
        if cls.deaf:
            return
        self.queue.append(f"CMD: {command}")
        if name in cls.mute:
            return
        if name == "Password3":
            self.queue.append('RSL: RESULT = {"Password1":"****"}')
            if cls.restarts:
                self.queue += STARTING
        elif name == "SSID1":
            cls.settings["SSId1"] = value
            self.queue += ["RSL: RESULT = " + pb.json.dumps({"SSId1": value}), *STARTING]
        elif name == "Status":
            key = {"2": "StatusFWR", "5": "StatusNET"}[value]
            self.queue.append("RSL: STATUS = " + pb.json.dumps({key: cls.settings[key]}))
        elif name in cls.settings:
            if value and name not in cls.stuck:
                cls.settings[name] = value
            self.queue.append("RSL: RESULT = " + pb.json.dumps({name: cls.settings[name]}))
        else:  # what Tasmota answers to a command it doesn't have
            self.queue.append("RSL: RESULT = " + pb.json.dumps(
                {"Command": "Unknown", "Input": f"{name.upper()} {value}".strip()}))


@pytest.fixture
def board(monkeypatch):
    FakeBoard.settings = {
        "StatusFWR": {"Version": f"16.1.0(uart-{pb.RELEASE})"},
        "StatusNET": {"Hostname": "uart-00000A-0010", "IPAddress": "192.0.2.50", "Mac": MAC_A},
        "SSId1": "old-net", "LogHost": "", "LogPort": "514", "ConAllow": "none",
        "SysLog": "0", "WebLog": "2", "MqttLog": "3",   # and no FileLog, as on a build without it
    }
    FakeBoard.sent, FakeBoard.restarts, FakeBoard.deaf, FakeBoard.deaf_after = [], True, False, None
    FakeBoard.mute, FakeBoard.stuck, FakeBoard.interrupt = set(), set(), None
    usb_restarts = []

    def usb_restart(port):
        usb_restarts.append(len(FakeBoard.sent))
        FakeBoard.deaf = False

    monkeypatch.setattr(pb, "Console", FakeBoard)
    monkeypatch.setattr(pb, "wifi_password", lambda connection: SECRET)
    monkeypatch.setattr(pb, "usb_restart", usb_restart)
    monkeypatch.setattr(pb, "wait_for", lambda port, seconds: None)
    return usb_restarts


SITE = {"ssid": "example-net", "loghost": "192.0.2.10", "logport": "514", "nm-connection": "example-net"}


def test_after_a_write_the_board_must_answer_as_the_release_written(board):
    assert pb.RELEASE == "0.1.3"
    have = pb.configure("/dev/a", dict(SITE, ssid="old-net"), False, True, lambda line: None)
    assert have["version"] == "16.1.0(uart-0.1.3)"
    for version in ("16.1.0(uart)", "16.1.0(uart-0.1.2)", "16.1.0(uart-0.1.4)"):
        FakeBoard.settings["StatusFWR"] = {"Version": version}
        FakeBoard.sent.clear()
        with pytest.raises(pb.Stop, match="its flash holds release 0.1.3, which answers .uart-0.1.3."):
            pb.configure("/dev/a", SITE, False, False, lambda line: None)
        assert FakeBoard.sent == ["Status 2"]  # nothing was set, and no password sent


def test_a_dry_run_on_an_older_release_takes_the_version_without_a_number(board):
    FakeBoard.settings["StatusFWR"] = {"Version": "16.1.0(uart)"}
    for release in ("0.1.0", "0.1.1", "0.1.2"):
        have = pb.configure("/dev/a", dict(SITE, ssid="old-net"), False, True, lambda line: None, release)
        assert have["version"] == "16.1.0(uart)"
    FakeBoard.settings["StatusFWR"] = {"Version": "16.1.0(uart-0.1.3)"}
    with pytest.raises(pb.Stop, match="its flash holds release 0.1.2, which answers .uart."):
        pb.configure("/dev/a", SITE, False, True, lambda line: None, "0.1.2")


def test_another_firmware_is_refused(board):
    for version in ("16.1.0(tasmota32)", "16.1.0(uart-0.1.3)-safeboot", ""):
        FakeBoard.settings["StatusFWR"] = {"Version": version}
        FakeBoard.sent.clear()
        with pytest.raises(pb.Stop, match="isn't this firmware"):
            pb.configure("/dev/a", SITE, False, False, lambda line: None)
        assert FakeBoard.sent == ["Status 2"]


def test_prepare_tells_configure_which_release_the_flash_holds(monkeypatch, tmp_path):
    import types
    asked = []

    def configure(port, site, rejoin, dry_run, log, release=None):
        asked.append((dry_run, release))
        return {"mac": MAC_A, "conallow": "none", "hostname": "uart-00000A-0010", "ip": "192.0.2.50"}

    monkeypatch.setattr(pb, "configure", configure)
    monkeypatch.setattr(pb, "wait_for", lambda port, seconds: None)
    for dry_run in (True, False):
        # an older board: a dry run leaves it as it is, a real run has written the new release
        monkeypatch.setattr(pb, "flash", lambda port, mac, images, dry: ("0.1.2", [pb.SAFEBOOT, pb.APP]))
        args = types.SimpleNamespace(dry_run=dry_run, verbose=False, rejoin=False)
        pb.prepare(MAC_A, "/dev/a", SITE, {}, args, tmp_path / "site.boards.tsv")
    assert asked == [(True, "0.1.2"), (False, pb.RELEASE)]


def password_sent():
    return [i for i, command in enumerate(FakeBoard.sent) if SECRET in command]


def test_configure_turns_logs_off_for_the_password_and_on_after_the_restart(board, capsys):
    shown = []
    have = pb.configure("/dev/a", SITE, False, False, shown.append)
    assert (have["ssid"], have["loghost"], have["syslog"]) == ("example-net", "192.0.2.10", "2")
    sent = FakeBoard.sent
    [password_at] = password_sent()
    assert sent[password_at] == f"Password3 {SECRET}"      # a command of its own
    assert not any(command.lower().startswith("backlog") for command in sent)
    assert {"WebLog 0", "MqttLog 0"} <= set(sent[:password_at])
    assert not any(command.startswith(("WebLog ", "MqttLog ", "SysLog ")) and command[-1] != "0"
                   for command in sent[:password_at])
    # each of the four was asked, and answered, before the password went
    assert all(name in sent[:password_at] for name in pb.LOGS)
    assert sent[password_at + 1] == "Status 2"  # nothing but a question until it answers again
    after = sent[password_at:]
    assert after.index("WebLog 2") < after.index("MqttLog 3") < after.index("SSID1 example-net")
    assert after.index("SSID1 example-net") < after.index("LogHost 192.0.2.10") < after.index("SysLog 2")
    assert (FakeBoard.settings["WebLog"], FakeBoard.settings["MqttLog"]) == ("2", "3")
    assert board == []
    assert SECRET not in "".join(shown) + "".join(capsys.readouterr())


def test_rejoin_sends_the_password_and_not_the_name(board):
    FakeBoard.settings.update({"SSId1": "example-net", "LogHost": "192.0.2.10", "SysLog": "2"})
    have = pb.configure("/dev/a", SITE, True, False, lambda line: None)
    assert len(password_sent()) == 1 and have["syslog"] == "2"
    assert not any(command.startswith(("SSID1 ", "LogHost ", "LogPort ")) for command in FakeBoard.sent)
    assert FakeBoard.settings["SysLog"] == "2"  # off for the password, and on again


def test_braces_in_the_name_or_the_password_stay_in_their_own_command(board, monkeypatch):
    # Backlog would not cut "SSID1 example{net; Password3 ..." at the ; and the
    # password would have become part of the name, which is then shown
    secret = "pass}word{1"
    monkeypatch.setattr(pb, "wifi_password", lambda connection: secret)
    shown = []
    have = pb.configure("/dev/a", dict(SITE, ssid="example{net"), False, False, shown.append)
    assert have["ssid"] == FakeBoard.settings["SSId1"] == "example{net"
    assert f"Password3 {secret}" in FakeBoard.sent and "SSID1 example{net" in FakeBoard.sent
    assert [command for command in FakeBoard.sent if secret in command] == [f"Password3 {secret}"]
    assert secret not in "".join(shown)


def test_no_password_for_a_board_that_does_not_answer_for_every_log(board):
    FakeBoard.mute = {"MqttLog"}
    with pytest.raises(pb.Stop, match="didn't answer 'MqttLog'"):
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert password_sent() == []
    assert (FakeBoard.settings["WebLog"], FakeBoard.settings["MqttLog"]) == ("2", "3")  # nothing was turned off


@pytest.mark.parametrize("silent_from", pb.LOGS)
def test_no_password_for_a_board_that_goes_silent(board, monkeypatch, silent_from):
    # it answers Status and the settings, then nothing: silence is not "that log is off"
    class Silent(FakeBoard):
        def send(self, command):
            if command == silent_from and "ConAllow" in FakeBoard.sent:  # the settings have been read
                FakeBoard.deaf = True
            FakeBoard.send(self, command)

    monkeypatch.setattr(pb, "Console", Silent)
    with pytest.raises(pb.Stop, match=f"didn't answer '{silent_from}'"):
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert password_sent() == []


def test_no_password_when_the_board_goes_silent_as_the_logs_go_off(board, monkeypatch):
    class Silent(FakeBoard):
        def send(self, command):
            if command == "MqttLog 0":
                FakeBoard.deaf = True
            FakeBoard.send(self, command)

    monkeypatch.setattr(pb, "Console", Silent)
    with pytest.raises(pb.Stop, match="didn't answer 'MqttLog 0'.*may still be turned off.*Backlog0 WebLog 2; MqttLog 3"):
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert password_sent() == [] and board == []


def test_no_password_while_the_board_logs_to_a_file(board):
    # FileLog 11 to 14 delete the log files when they are set, so it can't be put back
    FakeBoard.settings["FileLog"] = "13"
    with pytest.raises(pb.Stop, match="FileLog 13.*wasn't sent.*FileLog 0"):
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert password_sent() == []
    assert not any(command.startswith("FileLog ") or command.endswith(" 0") for command in FakeBoard.sent)
    assert (FakeBoard.settings["FileLog"], FakeBoard.settings["WebLog"]) == ("13", "2")


def test_a_filelog_that_is_off_is_left_alone(board):
    FakeBoard.settings["FileLog"] = "0"
    pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert len(password_sent()) == 1
    assert not any(command.startswith("FileLog ") for command in FakeBoard.sent)


def test_configure_puts_the_logs_back_when_the_board_does_not_restart(board, capsys):
    FakeBoard.restarts = False
    shown = []
    with pytest.raises(pb.Stop, match="didn't restart.*turned on again, as they were"):
        pb.configure("/dev/a", SITE, False, False, shown.append)
    [password_at] = password_sent()
    # restarted through USB, which empties the log, before any log is turned on again
    assert board == [password_at + 1]
    assert (FakeBoard.settings["WebLog"], FakeBoard.settings["MqttLog"], FakeBoard.settings["SysLog"]) == ("2", "3", "0")
    assert FakeBoard.settings["SSId1"] == "old-net"  # so the next run sends both again
    assert SECRET not in "".join(shown) + "".join(capsys.readouterr())


def test_configure_says_what_to_send_when_it_cannot_put_the_logs_back(board, monkeypatch):
    FakeBoard.restarts = False

    def broken(port):
        raise OSError("no such port")

    monkeypatch.setattr(pb, "usb_restart", broken)
    with pytest.raises(pb.Stop, match="may still be turned off.*Backlog0 WebLog 2; MqttLog 3") as stopped:
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert SECRET not in str(stopped.value)


def test_ctrl_c_with_the_logs_off_puts_them_back(board, capsys):
    FakeBoard.interrupt = "Password3"
    with pytest.raises(KeyboardInterrupt):
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert (FakeBoard.settings["WebLog"], FakeBoard.settings["MqttLog"]) == ("2", "3")
    assert "turned on again, as they were" in capsys.readouterr().err


def test_a_second_ctrl_c_still_says_what_to_send_and_is_not_a_clean_finish(board, monkeypatch):
    FakeBoard.interrupt = "Password3"

    def interrupted(port):
        raise KeyboardInterrupt

    monkeypatch.setattr(pb, "usb_restart", interrupted)
    # a Stop, which main() ends on with "STOPPED" and status 2, not "Finished." and 0
    with pytest.raises(pb.Stop, match="Interrupted.*may still be turned off.*Backlog0 WebLog 2; MqttLog 3") as stopped:
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert SECRET not in str(stopped.value)
    assert (FakeBoard.settings["WebLog"], FakeBoard.settings["MqttLog"]) == ("0", "0")


def test_logs_that_do_not_come_back_on_after_a_good_restart_are_reported(board, monkeypatch):
    FakeBoard.settings["MqttLog"] = "0"

    class Sticks(FakeBoard):
        def send(self, command):
            if command == "WebLog 0":       # goes off, and then stays off
                FakeBoard.settings["WebLog"] = "0"
                FakeBoard.stuck = {"WebLog"}
            FakeBoard.send(self, command)

    monkeypatch.setattr(pb, "Console", Sticks)
    with pytest.raises(pb.Stop, match="didn't turn WebLog on again.*may still be turned off.*Backlog0 WebLog 2"):
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert len(password_sent()) == 1 and board == []  # the restart had emptied the log: no second one


def test_a_port_that_fails_after_a_good_restart_is_reported(board, monkeypatch):
    class Breaks(FakeBoard):
        def send(self, command):
            if command == "WebLog 2":
                raise pb.Stop("The board's USB port went away while a command was being sent.")
            FakeBoard.send(self, command)

    monkeypatch.setattr(pb, "Console", Breaks)
    with pytest.raises(pb.Stop, match="went away.*may still be turned off.*Backlog0 WebLog 2; MqttLog 3"):
        pb.configure("/dev/a", SITE, False, False, lambda line: None)


def test_a_deaf_board_is_restarted_through_usb(board):
    FakeBoard.deaf = True
    have = pb.configure("/dev/a", dict(SITE, ssid="old-net"), False, True, lambda line: None)
    assert board == [3] and have["ssid"] == "old-net"


def test_an_old_answer_still_waiting_is_not_taken_for_the_next_one(board):
    con = FakeBoard("/dev/a", lambda line: None)
    # WebLog was asked twice, and both answers came after the first was taken
    con.queue += ['RSL: RESULT = {"WebLog":2}', 'RSL: RESULT = {"WebLog":2}']
    assert con.level("WebLog", "0") == "0"
    con.queue += ['RSL: RESULT = {"LogHost":"old.example"}']
    assert con.ask("LogHost 192.0.2.10", "LogHost") == "192.0.2.10"


def test_the_logs_are_asked_last_before_the_password(board, monkeypatch):
    rests = []
    monkeypatch.setattr(FakeBoard, "rest", lambda self: rests.append(len(FakeBoard.sent)))
    pb.configure("/dev/a", SITE, False, False, lambda line: None)
    [password_at] = password_sent()
    # the wait of up to 11 seconds comes before the four are asked, not between them and the password
    assert FakeBoard.sent[password_at - 4:password_at] == list(pb.LOGS)
    assert rests[0] == password_at - 4


def no_log_on():
    FakeBoard.settings.update({"SysLog": "0", "WebLog": "0", "MqttLog": "0"})


def test_usb_restart_when_no_log_was_on_and_the_board_does_not_restart(board, capsys):
    # the line with the password is in the board's memory whatever the levels are
    no_log_on()
    FakeBoard.restarts = False
    with pytest.raises(pb.Stop, match="didn't restart.*restarted through USB") as stopped:
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    [password_at] = password_sent()
    assert board == [password_at + 1]
    assert "turned on again" not in str(stopped.value)  # none was on
    assert SECRET not in str(stopped.value) + "".join(capsys.readouterr())


def test_usb_restart_when_no_log_was_on_and_ctrl_c_comes_with_the_password(board, capsys):
    no_log_on()
    FakeBoard.interrupt = "Password3"
    with pytest.raises(KeyboardInterrupt):
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    [password_at] = password_sent()
    assert board == [password_at + 1]
    assert "restarted through USB" in capsys.readouterr().err


def test_no_log_was_on_and_the_usb_restart_fails(board, monkeypatch):
    no_log_on()
    FakeBoard.restarts = False

    def broken(port):
        raise OSError("no such port")

    monkeypatch.setattr(pb, "usb_restart", broken)
    with pytest.raises(pb.Stop, match="didn't restart.*may still hold the line with the password.*Unplug") as stopped:
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert "Backlog0" not in str(stopped.value) and SECRET not in str(stopped.value)


def test_no_usb_restart_when_it_stops_before_the_password(board):
    no_log_on()
    FakeBoard.mute = {"MqttLog"}
    with pytest.raises(pb.Stop, match="didn't answer 'MqttLog'"):
        pb.configure("/dev/a", SITE, False, False, lambda line: None)
    assert password_sent() == [] and board == []


# --- the flash, with a made-up chip ------------------------------------------------
class FakeChip:
    CHIP_NAME = "ESP32-C3"

    def __init__(self, content=b""):
        self.flash = bytearray(content.ljust(4 * 1024 * 1024, b"\xff"))
        self.writes, self.erased, self.resets = [], 0, 0
        self.cut_at = None  # (image address, bytes): Ctrl-C when that much of that image is written
        self._port = self

    def close(self):
        pass

    def read_mac(self):
        return bytes(int(part, 16) for part in MAC_A.split(":"))

    def flash_md5sum(self, at, size):
        import hashlib
        return hashlib.md5(self.flash[at:at + size]).hexdigest()

    def write(self, at, data):
        if self.cut_at and self.cut_at[0] == at:
            data = data[:self.cut_at[1]]
        self.flash[at:at + len(data)] = data
        self.writes.append(at)
        if self.cut_at and self.cut_at[0] == at:
            raise KeyboardInterrupt


@pytest.fixture
def chip(monkeypatch):
    """A chip for flash(), three made-up images, and esptool's functions working on that chip."""
    import types
    images = {pb.SAFEBOOT: b"S" * 300 + bytes(range(256)) * 20, pb.APP: b"A" * 300 + bytes(range(256)) * 40}
    table = b"T" * pb.TABLE_LEN
    factory = bytearray(b"\xff" * (0xE0000 + len(images[pb.APP])))
    factory[0:4] = b"boot"
    factory[pb.TABLE_AT:pb.TABLE_AT + pb.TABLE_LEN] = table
    for name in (pb.SAFEBOOT, pb.APP):
        factory[pb.IMAGES[name][0]:pb.IMAGES[name][0] + len(images[name])] = images[name]
    images[pb.FACTORY] = bytes(factory)
    old = {pb.SAFEBOOT: b"s" * 5000, pb.APP: b"a" * 9000}

    def head(image):
        return pb.sha256(image[:pb.HEAD_LEN])

    monkeypatch.setattr(pb, "OUR_TABLE", pb.sha256(table))
    monkeypatch.setattr(pb, "OURS", {"0.1.1": (head(old[pb.SAFEBOOT]), head(old[pb.APP])),
                                     "0.1.2": (head(images[pb.SAFEBOOT]), head(images[pb.APP]))})
    monkeypatch.setattr(pb, "AS_SOLD", set())
    monkeypatch.setattr(pb, "RELEASE", "0.1.2")
    the_chip = FakeChip(images[pb.FACTORY])
    the_chip.images, the_chip.old = images, old

    def erase_flash(esp):
        esp.erased += 1
        esp.flash[:] = b"\xff" * len(esp.flash)

    def write_flash(esp, parts):
        for at, data in parts:
            esp.write(at, data)

    def reset_chip(esp, how):
        esp.resets += 1

    cmds = types.SimpleNamespace(
        attach_flash=lambda esp: None, run_stub=lambda esp: esp, erase_flash=erase_flash, write_flash=write_flash,
        reset_chip=reset_chip, read_flash=lambda esp, at, length, out, no_progress: bytes(esp.flash[at:at + length]))
    monkeypatch.setitem(sys.modules, "esptool", types.SimpleNamespace(cmds=cmds))
    monkeypatch.setitem(sys.modules, "esptool.cmds", cmds)
    monkeypatch.setattr(pb, "open_chip", lambda port: the_chip)
    monkeypatch.setattr(pb, "flash_size", lambda esp: len(esp.flash))
    return the_chip


def put(chip, name, data):
    chip.flash[pb.IMAGES[name][0]:pb.IMAGES[name][0] + len(data)] = data


def test_a_whole_board_is_hashed_and_not_written(chip, capsys):
    before = bytes(chip.flash)
    assert pb.flash("/dev/a", MAC_A, chip.images, False) == ("0.1.2", [])
    assert chip.writes == [] and chip.erased == 0 and bytes(chip.flash) == before and chip.resets == 1
    assert "MD5 of each of the two images: right" in capsys.readouterr().out


@pytest.mark.parametrize("cut", [pb.SAFEBOOT, pb.APP])
def test_an_image_cut_short_by_an_earlier_run_is_written_again(chip, capsys, cut):
    # its first 288 bytes, and so its fingerprint, are there: the rest is not
    at, size = pb.IMAGES[cut][0], len(chip.images[cut])
    chip.flash[at + 4096:at + size] = b"\xff" * (size - 4096)
    assert pb.classify(*(bytes(chip.flash[a:a + n]) for a, n in pb.READS)) == "0.1.2"
    assert pb.flash("/dev/a", MAC_A, chip.images, False) == ("0.1.2", [cut])
    assert chip.writes == [at] and chip.erased == 0   # only that one, and never the factory image
    assert bytes(chip.flash[:len(chip.images[pb.FACTORY])]) == chip.images[pb.FACTORY]
    assert "wrong for " + cut in capsys.readouterr().out


def test_one_wrong_byte_at_the_end_of_an_image_is_found(chip):
    at = pb.IMAGES[pb.APP][0] + len(chip.images[pb.APP]) - 1
    chip.flash[at] ^= 1
    assert pb.flash("/dev/a", MAC_A, chip.images, False) == ("0.1.2", [pb.APP])
    assert pb.not_whole(chip, chip.images) == []


def test_a_dry_run_says_which_image_is_not_whole_and_writes_nothing(chip):
    put(chip, pb.APP, chip.images[pb.APP][:1000] + b"\xff" * 1000)
    before = bytes(chip.flash)
    assert pb.flash("/dev/a", MAC_A, chip.images, True) == ("0.1.2", [pb.APP])
    assert chip.writes == [] and bytes(chip.flash) == before


def test_an_older_release_gets_both_images_and_keeps_the_rest(chip):
    for name in (pb.SAFEBOOT, pb.APP):
        put(chip, name, chip.old[name].ljust(len(chip.images[name]), b"\xff"))
    chip.flash[0x9000:0x9004] = b"sett"   # where the settings are
    assert pb.flash("/dev/a", MAC_A, chip.images, False) == ("0.1.1", [pb.SAFEBOOT, pb.APP])
    assert chip.erased == 0 and bytes(chip.flash[0x9000:0x9004]) == b"sett"
    assert pb.not_whole(chip, chip.images) == []


def test_ctrl_c_during_a_write_is_not_a_clean_finish_and_the_next_run_repairs_it(chip):
    for name in (pb.SAFEBOOT, pb.APP):
        put(chip, name, chip.old[name].ljust(len(chip.images[name]), b"\xff"))
    chip.cut_at = (pb.IMAGES[pb.APP][0], 4096)
    with pytest.raises(pb.Stop, match="Interrupted while the firmware was being written.*NOT finished"):
        pb.flash("/dev/a", MAC_A, chip.images, False)
    assert chip.resets == 1
    chip.cut_at = None
    # the recovery image went in whole, the firmware has its first 4096 bytes only
    assert pb.flash("/dev/a", MAC_A, chip.images, False) == ("0.1.2", [pb.APP])
    assert pb.not_whole(chip, chip.images) == []


def test_the_by_hand_step_names_the_images_that_keep_the_settings():
    message = pb.INTERRUPTED_WRITE
    assert f"{pb.SAFEBOOT} at 0x10000 and {pb.APP} at 0xe0000" in message
    assert f"{pb.FACTORY} at 0" in message and "may clear the settings" in message
    with pytest.raises(pb.Stop, match="Nothing was written.*at 0x10000 and .* at 0xe0000.*may clear the settings"):
        pb.plan("unknown", b"")


def run_main(monkeypatch, tmp_path, prepare, boards=None):
    site = site_file(tmp_path, "ssid = example-net\nloghost = 192.0.2.10\n")
    monkeypatch.setattr(sys, "argv", ["prepare_boards.py", str(site)])
    monkeypatch.setattr(pb, "load_images", lambda folder: {})
    monkeypatch.setattr(pb, "connected", lambda: {MAC_A: "/dev/a"} if boards is None else boards)
    monkeypatch.setattr(pb, "let_run", lambda port: 0)
    monkeypatch.setattr(pb, "prepare", prepare)
    return pb.main()


def test_main_ends_with_an_error_when_a_write_is_interrupted(monkeypatch, tmp_path, capsys):
    def prepare(*args):
        raise pb.Stop(pb.INTERRUPTED_WRITE)

    assert run_main(monkeypatch, tmp_path, prepare) == 2
    printed = capsys.readouterr()
    assert "STOPPED: Interrupted while the firmware was being written" in printed.err
    assert "Finished" not in printed.out


def test_main_ends_with_an_error_on_ctrl_c_in_the_middle_of_a_board(monkeypatch, tmp_path, capsys):
    def prepare(*args):
        raise KeyboardInterrupt

    assert run_main(monkeypatch, tmp_path, prepare) == 2
    printed = capsys.readouterr()
    assert "may not be finished" in printed.err and "Finished" not in printed.out


def test_main_finishes_cleanly_on_ctrl_c_while_waiting_for_a_board(monkeypatch, tmp_path, capsys):
    def sleep(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(pb.time, "sleep", sleep)
    assert run_main(monkeypatch, tmp_path, lambda *args: None, boards={}) == 0
    assert "Finished." in capsys.readouterr().out


def test_main_finishes_cleanly_on_ctrl_c_before_the_first_board(monkeypatch, tmp_path, capsys):
    def load_images(folder):
        raise KeyboardInterrupt

    site = site_file(tmp_path, "ssid = example-net\nloghost = 192.0.2.10\n")
    monkeypatch.setattr(sys, "argv", ["prepare_boards.py", str(site)])
    monkeypatch.setattr(pb, "load_images", load_images)
    assert pb.main() == 0   # and no UnboundLocalError
    printed = capsys.readouterr()
    assert "Finished." in printed.out and printed.err == ""


def test_the_list_of_boards_must_be_ignored_by_git(tmp_path):
    pb.check_ignored(tmp_path / "site.boards.tsv")               # outside the repository
    pb.check_ignored(pb.REPO / "config" / "site.boards.tsv")     # config/* is ignored
    with pytest.raises(pb.Stop):
        pb.check_ignored(pb.REPO / "docs" / "site.boards.tsv")


def test_a_damaged_cached_image_is_fetched_again(monkeypatch, tmp_path):
    good = {name: name.encode() for name in pb.IMAGES}
    monkeypatch.setattr(pb, "REPO", tmp_path)
    monkeypatch.setattr(pb, "IMAGES", {name: (at, pb.sha256(good[name])) for name, (at, _) in pb.IMAGES.items()})
    folder = tmp_path / "tmp" / f"firmware-{pb.RELEASE}"
    folder.mkdir(parents=True)
    for name in good:
        (folder / name).write_bytes(b"cut short")

    def git(command, **kwargs):
        name = command[-1].partition(":")[2]
        return pb.subprocess.CompletedProcess(command, 0, stdout=good.get(name, b""))

    monkeypatch.setattr(pb.subprocess, "run", git)
    assert pb.load_images(None) == good
