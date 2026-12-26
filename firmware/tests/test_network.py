"""The adapter against real network programs: conserver, rsyslog and telnet.

SPDX-License-Identifier: Apache-2.0
"""
import fcntl
import getpass
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import termios
import time

import pytest
from conftest import free_port, read_until, wait_for

BOOT = b"".join(b"[%5d.%06d] kernel message number %d\r\n" % (i // 100, i % 100 * 10000, i) for i in range(600))


def need(name):
    path = shutil.which(name, path=os.environ["PATH"] + ":/usr/sbin:/sbin")
    if not path:
        if os.environ.get("CI"):
            pytest.fail(f"{name} is not installed")
        pytest.skip(f"{name} is not installed")
    return path


# ---------- plain sockets ----------

def test_boot_log_from_before_the_connection_is_replayed_once(adapter):
    a = adapter()
    a.pi_sends(BOOT)
    time.sleep(0.2)
    with a.connect() as c:
        assert read_until(c, BOOT[-20:]) == BOOT
    a.pi_sends(b"while nobody listens\r\n")
    time.sleep(0.1)
    with a.connect() as c:
        assert read_until(c, b"listens\r\n") == b"while nobody listens\r\n"


def test_what_a_lost_connection_did_not_confirm_is_sent_again(adapter):
    text = BOOT * 40 + b"the end"                         # more than fits in the client's buffer
    a = adapter(ring=1 << 21)
    c = socket.socket()
    c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    c.connect(("127.0.0.1", a.port))
    a.pi_sends(text)
    time.sleep(0.5)
    had = struct.unpack("i", fcntl.ioctl(c, termios.FIONREAD, b"\0" * 4))[0]
    assert 0 < had < len(text) // 4
    c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    c.close()                                                     # gone at once, as when the Wi-Fi drops
    with a.connect() as c:
        rest = read_until(c, b"the end")
    assert text.endswith(rest) and len(text) - had <= len(rest) < len(text) - had + 6000


def test_replay_can_be_off_or_everything(adapter):
    for replay, first in ((0, b""), (2, b"old\r\n")):
        a = adapter(replay=replay)
        a.pi_sends(b"old\r\n")
        time.sleep(0.1)
        for _ in range(2):
            with a.connect() as c:
                time.sleep(0.1)
                assert read_until(c, b"old\r\n", 0.5) == first


def test_two_clients_both_get_everything_and_can_type(adapter):
    a = adapter()
    with a.connect() as one, a.connect() as two:
        time.sleep(0.1)
        a.pi_sends(BOOT)
        assert read_until(one, BOOT[-20:]) == BOOT
        assert read_until(two, BOOT[-20:]) == BOOT
        two.sendall(b"root\r")
        assert a.pi_receives(b"root\r") == b"root\r"


def test_a_stalled_client_does_not_hold_up_another(adapter):
    a = adapter(ring=8192)
    with a.connect() as stalled, a.connect() as good:
        time.sleep(0.1)
        block = b"".join(b"%07d\n" % i for i in range(1024))
        for _ in range(1200):                     # far more than the socket buffers hold
            a.pi_sends(block)
            good.settimeout(5)
            got = 0
            while got < len(block):
                got += len(good.recv(65536))
        assert b"[esp32-to-uart: " in read_until(stalled, b" bytes lost here]")


def test_only_listed_hosts_get_in(adapter):
    a = adapter(allow="127.0.0.2, 127.0.1.0/24")
    a.pi_sends(b"secret login: ")
    time.sleep(0.1)
    with a.connect("127.0.0.1") as c:
        assert read_until(c, b"secret", 1) == b""
    for source in ("127.0.0.2", "127.0.1.77"):
        with a.connect(source) as c:
            c.sendall(b"x")
            assert a.pi_receives(b"x") == b"x"


def test_nobody_is_let_in_by_default(adapter):
    a = adapter(allow="")
    assert a.state == "not listening"
    with pytest.raises(ConnectionRefusedError):
        a.connect()


def test_a_refused_host_cannot_push_out_a_client(adapter):
    a = adapter(allow="127.0.0.0/24")
    held = [a.connect("127.0.0.1") for _ in range(4)]
    time.sleep(0.1)
    with a.connect("127.0.0.9") as other:             # allowed, but the slots are full
        assert read_until(other, b"x", 1) == b""
    a.pi_sends(b"still here\r\n")
    for c in held:
        assert read_until(c, b"here\r\n") == b"still here\r\n"
    newer = a.connect("127.0.0.1")                    # the same host takes over its own oldest one
    time.sleep(0.1)
    a.pi_sends(b"again\r\n")
    assert read_until(newer, b"again\r\n") == b"again\r\n"
    assert read_until(held[0], b"again", 1) == b""
    for c in [*held, newer]:
        c.close()


def test_read_only_ignores_typing_and_break(adapter):
    a = adapter(write=0, telnet=1)
    with a.connect() as c:
        c.sendall(b"reboot\r\n\xff\xf3")
        a.pi_sends(b"ok\r\n")
        assert read_until(c, b"ok\r\n").endswith(b"ok\r\n")
        assert a.pi_receives(b"r", 0.5) == b""


def test_many_breaks_at_once_send_one(adapter):
    a = adapter(telnet=1)
    with a.connect() as c:
        c.sendall(b"a" + b"\xff\xf3" * 20 + b"b")
        assert a.pi_receives(b"b") == b"a<BREAK>b"


def test_telnet_bytes(adapter):
    a = adapter(telnet=1)
    with a.connect() as c:
        c.sendall(b"a\xff\xffb\r\x00c\xff\xfd\x18\xff\xfa\x18\x01\xff\xf0d\xff\xf3e")
        assert a.pi_receives(b"e") == b"a\xffb\rcd<BREAK>e"
        a.pi_sends(b"1\xff2\r\n")
        got = read_until(c, b"2\r\n")
        assert got.startswith(b"\xff\xfb\x01\xff\xfb\x03\xff\xfb\x00\xff\xfd\x00")
        assert b"\xff\xfc\x18" in got                 # terminal type: no
        assert got.endswith(b"1\xff\xff2\r\n")


# ---------- telnet ----------

def test_with_telnet(adapter):
    a = adapter(telnet=1)
    a.pi_sends(b"examplepi login: ")
    p = subprocess.Popen([need("telnet"), "127.0.0.1", str(a.port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    try:
        time.sleep(0.5)
        p.stdin.write(b"pi\n")
        assert b"pi" in a.pi_receives(b"pi")
        a.pi_sends(b"done\r\n")
        time.sleep(0.5)
        p.terminate()
        out = p.communicate(timeout=5)[0]
        assert b"examplepi login: " in out and b"done" in out
    finally:
        p.kill()


# ---------- conserver ----------

class Conserver:
    def __init__(self, tmp, port, protocol):
        self.log, self.master = tmp / "examplepi.log", free_port()
        self.tmp, self.server, self.client = tmp, need("conserver"), need("console")
        me = getpass.getuser()
        (tmp / "conserver.cf").write_text(f"""
config * {{ primaryport {self.master}; secondaryport {free_port()}; defaultaccess trusted; daemonmode no; }}
default * {{ logfile {tmp}/&.log; rw *; master localhost; timestamp ""; }}
console examplepi {{ type host; host 127.0.0.1; port {port}; protocol {protocol}; options reinitoncc, autoreinit; }}
access * {{ trusted 127.0.0.1; allowed 127.0.0.1; }}
""")
        (tmp / "conserver.passwd").write_text("*any*:\n")
        (tmp / "console.cf").write_text(f"config * {{ username {me}; master 127.0.0.1; port {self.master}; }}\n")
        self.start()

    def start(self):
        cf = str(self.tmp / "conserver.cf")
        with open(self.tmp / "out.txt", "ab") as out:
            self.p = subprocess.Popen([self.server, "-C", cf, "-P", str(self.tmp / "conserver.passwd"), "-M", "127.0.0.1", "-p", str(self.master)],
                                      stdout=out, stderr=out, start_new_session=True)

    def stop(self):
        try:
            os.killpg(self.p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        self.p.wait(10)

    def text(self):
        return self.log.read_bytes() if self.log.exists() else b""

    def type(self, keys):
        """Attach with console(1) in a terminal, type keys, detach."""
        import pty

        def up():
            with socket.socket() as s:
                return s.connect_ex(("127.0.0.1", self.master)) == 0

        assert wait_for(up)                           # the master listens some time after the console is up
        pid, fd = pty.fork()
        if not pid:
            os.execv(self.client, [self.client, "-C", str(self.tmp / "console.cf"), "-M", "127.0.0.1", "-p", str(self.master), "-f", "examplepi"])
        out = b""
        try:
            out = read_until_fd(fd, b"help]")
            time.sleep(0.3)                           # console(1) puts the terminal in raw mode after saying so
            for k in keys:
                os.write(fd, k)
                time.sleep(0.2)
            time.sleep(0.3)
            os.write(fd, b"\x05c.")
            out += read_until_fd(fd, b"disconnected", 3)
        finally:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)
            os.close(fd)
        return out


def read_until_fd(fd, want, timeout=5):
    import select

    got, end = b"", time.time() + timeout
    while want not in got and time.time() < end:
        if select.select([fd], [], [], 0.1)[0]:
            try:
                got += os.read(fd, 4096)
            except OSError:
                break
    return got


@pytest.fixture(params=["raw", "telnet"])
def console(request, adapter, tmp_path):
    a = adapter(telnet=int(request.param == "telnet"))
    a.pi_sends(BOOT)                                  # before conserver is even running
    time.sleep(0.2)
    c = Conserver(tmp_path, a.port, request.param)
    c.protocol = request.param
    yield a, c
    c.stop()


def test_conserver_logs_the_boot_from_the_first_byte(console):
    a, c = console
    assert wait_for(lambda: BOOT in c.text()), c.text()[-300:] + (c.tmp / "out.txt").read_bytes()
    a.pi_sends(b"live line\r\n")
    assert wait_for(lambda: b"live line" in c.text())


def test_conserver_gets_what_it_missed_when_it_comes_back(console):
    a, c = console
    assert wait_for(lambda: BOOT in c.text())
    c.stop()
    time.sleep(0.2)
    a.pi_sends(b"said while conserver was away\r\n")
    time.sleep(0.1)
    c.start()
    assert wait_for(lambda: b"said while conserver was away" in c.text())
    assert c.text().count(b"kernel message number 599\r") == 1     # and nothing twice


def test_typing_through_conserver(console):
    a, c = console
    assert wait_for(lambda: BOOT in c.text())
    c.type([b"root\r"])
    assert a.pi_receives(b"root\r") == b"root\r"


def test_break_through_conserver(console):
    a, c = console
    assert wait_for(lambda: BOOT in c.text())
    c.type([b"\x05cl0", b"h"])
    got = a.pi_receives(b"h", 2)
    # conserver sends the telnet bytes for a break either way, so on a raw
    # connection they end up at the Pi as two characters of rubbish.
    assert got == (b"<BREAK>h" if c.protocol == "telnet" else b"\xff\xf3h")


# ---------- rsyslog ----------

@pytest.fixture
def rsyslog(tmp_path):
    port, log = free_port(socket.SOCK_DGRAM), tmp_path / "console.log"
    conf = tmp_path / "rsyslog.conf"
    conf.write_text(f"""
module(load="imudp")
input(type="imudp" address="127.0.0.1" port="{port}")
template(name="t" type="string" string="%TIMESTAMP:::date-rfc3339% %HOSTNAME% %programname%: %msg%\\n")
if $programname == "console" then action(type="omfile" file="{log}" template="t" fileCreateMode="0644")
""")
    # Ubuntu's AppArmor profile for /usr/sbin/rsyslogd lets that program read /etc/rsyslog.conf
    # and /etc/rsyslog.d, write under /var/log, and little else: started from there, it gets
    # "Permission denied" for a configuration this user wrote anywhere else. The profile goes
    # by the program's path, and is meant for the system's syslog, which this is not. So the
    # same program is run from a copy, and loads the installed modules as it always does.
    rsyslogd = tmp_path / "rsyslogd"
    shutil.copy(need("rsyslogd"), rsyslogd)
    check = subprocess.run([rsyslogd, "-N1", "-f", str(conf)], capture_output=True, text=True, errors="replace")
    if check.returncode:
        pytest.fail(f"rsyslogd -N1 doesn't take {conf}: status {check.returncode}\n"
                    f"--- stdout\n{check.stdout}--- stderr\n{check.stderr}", pytrace=False)
    with open(tmp_path / "rsyslogd.txt", "wb") as out:
        p = subprocess.Popen([rsyslogd, "-n", "-f", str(conf), "-i", str(tmp_path / "pid")], stdout=out, stderr=out)
    time.sleep(1)
    if p.poll() is not None:
        pytest.fail(f"rsyslogd ended with status {p.returncode}:\n" + (tmp_path / "rsyslogd.txt").read_text(errors="replace"),
                    pytrace=False)
    yield port, lambda: log.read_text() if log.exists() else ""
    p.terminate()
    p.wait(10)


def test_rsyslog_gets_every_line_with_the_time_it_was_printed(adapter, rsyslog):
    port, text = rsyslog
    a = adapter(allow="", syslog=port)
    a.network(False)                                  # the Pi boots before the WiFi is up
    a.pi_sends(BOOT)
    time.sleep(1.5)
    printed = time.time() - 1.5
    a.network(True)
    a.pi_sends(b"[\x1b[0;32m  OK  \x1b[0m] Reached target multi-user.target\r\n")
    assert wait_for(lambda: "multi-user" in text())
    lines = text().splitlines()
    assert len(lines) == 601
    for i, line in enumerate(lines[:600]):
        assert line.endswith(f"kernel message number {i}")
    m = re.match(r"(\S+)([+-]\d\d:\d\d) examplepi console: \[    0\.000000\] kernel message number 0$", lines[0])
    assert m, lines[0]
    import datetime

    assert abs(datetime.datetime.fromisoformat(m[1] + m[2]).timestamp() - printed) < 1
    assert lines[600].endswith("console: [  OK  ] Reached target multi-user.target")
