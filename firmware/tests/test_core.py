"""console_core.h by itself. SPDX-License-Identifier: Apache-2.0"""
import datetime
import ipaddress
import random
import socket
import time

import pytest
from conftest import free_port, read_until


class Ring:
    def __init__(self, core, size=4096):
        self.ffi, self.lib = core.ffi, core.lib
        self.buf = self.ffi.new("uint8_t[]", size)
        self.r = self.ffi.new("con_ring_t *")
        self.s = self.ffi.new("con_lines_t *")
        self.lib.con_ring_init(self.r, self.buf, size)

    def put(self, data, ms=0):
        self.lib.con_ring_write(self.r, data, len(data), ms)

    def lines(self, now=0):
        out = []
        while self.lib.con_lines_next(self.r, self.s, now):
            out.append((self.s.line_ms, self.ffi.string(self.s.line)))
            self.lib.con_lines_done(self.s)
        return out

    def text(self, now=0):
        return [t for _, t in self.lines(now)]


def test_reader_gets_everything_in_order(core):
    rng, r = random.Random(1), Ring(core)
    pos, lost, out = r.ffi.new("uint32_t *"), r.ffi.new("uint32_t *"), r.ffi.new("uint8_t[]", 700)
    sent = got = b""
    for _ in range(400):
        data = rng.randbytes(rng.randrange(1, 900))
        r.put(data)
        sent += data
        while n := r.lib.con_ring_read(r.r, pos, out, 700, lost):
            assert lost[0] == 0
            got += bytes(out[0:n])
            pos[0] += n
    assert got == sent


def test_overtaken_reader_is_told_how_much_it_lost(core):
    r = Ring(core)
    data = bytes(i * 7 % 251 for i in range(20000))
    r.put(data)
    pos, lost, out = r.ffi.new("uint32_t *"), r.ffi.new("uint32_t *"), r.ffi.new("uint8_t[]", 8192)
    n = r.lib.con_ring_read(r.r, pos, out, 8192, lost)
    assert lost[0] and lost[0] + n == len(data)
    assert bytes(out[0:n]) == data[lost[0]:]


def test_lines_keep_the_time_they_arrived(core):
    r = Ring(core)
    r.put(b"[    0.000000] Booting Linux\r\n", 100)
    r.put(b"[    0.0", 200)
    r.put(b"01000] Linux version 6.12\r\n\r\nlast\n", 350)
    assert r.lines() == [(100, b"[    0.000000] Booting Linux"), (200, b"[    0.001000] Linux version 6.12"), (350, b"last")]


def test_prompt_without_newline_is_sent_after_a_pause(core):
    r = Ring(core)
    r.put(b"\r\nexamplepi login: ", 1000)
    assert r.text(1000 + r.lib.CON_IDLE_MS - 1) == []
    assert r.lines(1000 + r.lib.CON_IDLE_MS) == [(1000, b"examplepi login: ")]
    r.put(b"pi\r\nPassword: ", 9000)
    assert r.lines(9000) == [(9000, b"pi")]


@pytest.mark.parametrize("raw, want", [
    (b"[\x1b[0;32m  OK  \x1b[0m] Started \x1b[0;1;39mssh.service\x1b[0m\r\n", [b"[  OK  ] Started ssh.service"]),
    (b"\x1b]0;title\x07after\n", [b"after"]),
    (b"\x1b]0;title\x1b\\after\n", [b"after"]),
    (b"cut \x1b[31\nnext\n", [b"cut ", b"next"]),
    (b" 10%\r 20%\r 30%\r\n", [b" 10%", b" 20%", b" 30%"]),
    (b"a\r\r\nb\r\n", [b"a", b"b"]),
    (b"lss\b \b\b \b\bs\n", [b"s"]),
    (b"a\tb\x00\x01c\x7f\n", [b"a bc"]),
    ("temp 41 \u00b0C\n".encode(), ["temp 41 \u00b0C".encode()]),
    (b"\n\r\n\n", []),
])
def test_what_syslog_gets(core, raw, want):
    r = Ring(core)
    r.put(raw)
    assert r.text() == want
    # the same bytes one at a time must give the same lines
    r = Ring(core)
    got = []
    for i in range(len(raw)):
        r.put(raw[i:i + 1])
        got += r.text()
    assert got == want


def test_long_line_is_split_not_cut(core):
    r = Ring(core)
    n = r.lib.CON_LINE_MAX
    r.put(b"x" * (2 * n + 5) + b"\n")
    assert [len(t) for t in r.text()] == [n, n, 5]


def test_overrun_leaves_a_note_in_syslog(core):
    r = Ring(core)
    for i in range(1000):
        r.put(b"line %04d\r\n" % i, i)
    got = r.text()
    assert got[0].startswith(b"[esp32-to-uart: ") and got[0].endswith(b" bytes lost here]")
    lost = int(got[0].split()[1])
    assert lost == r.s.lost
    assert b"\r\n".join(got[2:]) + b"\r\n" == b"".join(b"line %04d\r\n" % i for i in range(1000))[lost + len(got[1]) + 2:]
    assert r.lib.con_lines_waiting(r.r, r.s) == 0


def fmt(core, utc_ms, tz, msg=b"hi"):
    out = core.ffi.new("char[]", 700)
    n = core.lib.con_syslog_format(out, 700, msg, utc_ms, tz, b"examplepi", b"console")
    s = core.ffi.string(out)
    assert len(s) == n
    return s.decode()


def test_syslog_time_matches_python(core):
    rng = random.Random(2)
    for _ in range(3000):
        ms, tz = rng.randrange(1_500_000_000_000, 4_200_000_000_000), rng.choice([0, 630, 570, -210, -480, 765])
        t = datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone(datetime.timedelta(minutes=tz)))
        want = t.replace(microsecond=ms % 1000 * 1000).isoformat(timespec="milliseconds")
        assert fmt(core, ms, tz) == f"<134>1 {want} examplepi console - - - hi"
    assert fmt(core, 0, 630) == "<134>1 - examplepi console - - - hi"


def allow(core, s):
    nets = core.ffi.new("con_net_t[]", 8)
    return nets, core.lib.con_allow_parse(s.encode(), nets, 8)


@pytest.mark.parametrize("s", ["1.2.3", "1.2.3.4.5", "256.1.1.1", "1.2.3.4/33", "1.2.3.4/", "host", "anyone", "1.2.3.4x", "1..2.3", "0001.2.3.4", "1.1.1.1," * 9])
def test_bad_allow_list_is_refused(core, s):
    assert allow(core, s)[1] == -1


def test_allow_list_matches_python(core):
    rng = random.Random(3)
    for _ in range(500):
        want = [ipaddress.ip_network((rng.getrandbits(32), rng.randrange(0, 33)), strict=False) for _ in range(rng.randrange(1, 5))]
        nets, n = allow(core, rng.choice([",", ", ", " "]).join(map(str, want)))
        assert n == len(want)
        for _ in range(20):
            ip = rng.getrandbits(32)
            if rng.random() < 0.5:
                net = rng.choice(want)
                ip = int(net.network_address) + rng.randrange(net.num_addresses)
            assert core.lib.con_allowed(nets, n, ip) == any(ipaddress.ip_address(ip) in w for w in want)


def test_empty_list_allows_nobody_and_any_allows_all(core):
    nets, n = allow(core, "")
    assert n == 0 and not core.lib.con_allowed(nets, n, 0x7F000001)
    nets, n = allow(core, "any")
    assert n == 1 and core.lib.con_allowed(nets, n, 0xCB007105)


def looks(core, signal, seconds, start=0):
    """When the adapter looks for a stronger access point. signal(t) is dBm, or None for no Wi-Fi."""
    r = core.ffi.new("con_roam_t *")
    return [t for t in range(seconds) for dbm in [signal(t)]
            if core.lib.con_roam(r, dbm is not None, dbm or 0, (start + t) & 0xFFFFFFFF)]


OVER = pytest.mark.parametrize("start", [0, 2**32 - 100], ids=["from start", "over the end of the counter"])


@OVER
def test_good_signal_looks_once_after_the_start(core, start):
    assert looks(core, lambda t: None if t < 20 else -70, 86400, start) == [30]


@OVER
def test_weak_signal_looks_less_and_less_often(core, start):
    minutes = [0, 5, 15, 35, 75, 115, 155]
    assert looks(core, lambda t: -71, 160 * 60, start) == [10 + 60 * m for m in minutes]


def test_a_signal_that_turns_weak_is_looked_at_after_half_a_minute(core):
    assert looks(core, lambda t: -60 if t < 5000 else -80, 5400) == [10, 5030, 5330]


def test_a_short_dip_does_not_look(core):
    assert looks(core, lambda t: -85 if t % 60 < 30 else -60, 7200) == [10]


@pytest.mark.parametrize("mean, noise", [(-71, 1), (-70, 2), (-74, 2), (-76, 3), (-68, 4)])
def test_a_wavering_signal_does_not_look_more_often(core, mean, noise):
    rng = random.Random(1)
    assert len(looks(core, lambda t: round(rng.gauss(mean, noise)), 86400)) <= 40


def test_two_access_points_that_each_look_better_do_not_make_it_hop(core):
    """After every look a second without Wi-Fi, and still weak on the other one."""
    r, at, gone = core.ffi.new("con_roam_t *"), [], -1
    for t in range(86400):
        if core.lib.con_roam(r, t != gone, -80, t):
            at.append(t)
            gone = t + 3
    assert len(at) <= 40


def test_only_a_good_while_starts_the_waiting_over(core):
    weak_again = lambda good: [t for t in looks(core, lambda t: -80 if t < 9000 or t >= 9000 + good else -60, 12600) if t >= 9000]
    assert weak_again(300) == [9330, 11730]
    assert weak_again(601) == [9000 + 601 + 30, 9000 + 601 + 330, 9000 + 601 + 930, 9000 + 601 + 2130]


def test_where_good_begins_and_how_long_it_takes(core):
    """Weak, last look at 6910 s, from 7000 s dbm for a while, weak again: does the next look come before its 40 minutes?"""
    early = lambda dbm, good: any(7000 + good <= t <= 7000 + good + 30 for t in looks(
        core, lambda t: -80 if t < 7000 or t >= 7000 + good else dbm, 8200))
    assert early(-65, 620)
    assert not early(-66, 620)
    assert not early(-65, 590)


def test_a_disconnect_starts_the_half_minute_over(core):
    # good for long, weak for 20 s, gone for 5 s, weak again
    assert looks(core, lambda t: -60 if t < 5000 else None if 5020 <= t < 5025 else -80, 5300) == [10, 5055]


def test_a_disconnect_starts_the_ten_good_minutes_over(core):
    signal = lambda gap: lambda t: -80 if t < 7000 or t >= 7800 else None if t == gap else -60
    early = lambda gap: any(7800 <= t <= 7830 for t in looks(core, signal(gap), 7900))
    assert early(None)
    assert not early(7400)


def test_nothing_without_wifi(core):
    assert looks(core, lambda t: None, 7200) == []


@pytest.fixture
def server(core):
    """The TCP server in this process, so that a test can set the ring's counters."""
    made = []

    def make(ring, replay, allow="127.0.0.1"):
        s = ring.ffi.new("con_server_t *")
        ring.lib.con_server_init(s, ring.r)
        s.allow_n = ring.lib.con_allow_parse(allow.encode(), s.allow, ring.lib.CON_NETS)
        s.replay = replay
        port = free_port()
        assert ring.lib.con_server_open(s, port)
        made.append((ring.lib, s))
        return s, port

    yield make
    for lib, s in made:
        lib.con_server_close(s)


def replayed(ring, s, port, want):
    """What a new client is sent."""
    with socket.create_connection(("127.0.0.1", port), 5) as c:
        for _ in range(20):
            ring.lib.con_server_poll(s)
            time.sleep(0.005)
        got = read_until(c, want, 2)
        ring.lib.con_server_poll(s)  # and what it confirmed counts
    ring.lib.con_server_poll(s)
    return got


def test_replay_new_moves_on_after_more_than_2_gib_without_a_client(core, server):
    r = Ring(core)
    s, port = server(r, r.lib.CON_REPLAY_NEW)
    r.r.head = 2**31 + 100000  # as after days of output that nobody read
    r.lib.con_server_poll(s)
    r.put(b"newest\r\n")
    first = replayed(r, s, port, b"newest\r\n")
    assert b"bytes lost here" in first and first.endswith(b"newest\r\n")
    assert replayed(r, s, port, b"newest\r\n") == b""


@pytest.mark.parametrize("head", [2**32 - 5000, 2**32 - 100], ids=["before", "across"])
def test_replay_all_is_the_whole_buffer_after_the_counter_wraps(core, server, head):
    r = Ring(core)
    s, port = server(r, r.lib.CON_REPLAY_ALL)
    r.r.head = 0
    r.put(b"." * 10000)  # the buffer is full
    r.r.head = head
    r.put(b"y" * 200 + b"the end")
    got = replayed(r, s, port, b"the end")
    assert got.endswith(b"the end") and len(got) == 4096 - 2 * r.lib.CON_WRITE_MAX


def test_the_refused_address_is_the_one_that_was_refused(core, server):
    r = Ring(core)
    s, port = server(r, r.lib.CON_REPLAY_NEW)
    with socket.create_connection(("127.0.0.1", port), 5, source_address=("127.0.0.2", 0)):
        with socket.create_connection(("127.0.0.1", port), 5):
            time.sleep(0.05)
            r.lib.con_server_poll(s)  # takes both
            assert s.rejected == 1
            assert s.last_ip == int(ipaddress.ip_address("127.0.0.2"))
