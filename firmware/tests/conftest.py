"""Build console_core.h for the PC and run it as an adapter.

SPDX-License-Identifier: Apache-2.0
"""
import pathlib
import signal
import socket
import subprocess
import time

import cffi
import pytest

HERE = pathlib.Path(__file__).resolve().parent
DRIVER = HERE.parent / "driver"
FLAGS = ["-std=gnu11", "-O1", "-g", "-Wall", "-Wextra", "-Wconversion", "-Werror", "-fsanitize=undefined", "-fno-sanitize-recover=all"]

CDEF = """
typedef struct { ...; } con_mark_t;
typedef struct { uint32_t head; uint32_t marks; ...; } con_ring_t;
typedef struct { uint32_t pos; uint32_t line_ms; uint32_t lost; uint16_t len; char line[...]; ...; } con_lines_t;
typedef struct { uint32_t net, mask; } con_net_t;
void con_ring_init(con_ring_t *r, uint8_t *buf, uint32_t size);
void con_ring_write(con_ring_t *r, const uint8_t *data, size_t len, uint32_t ms);
size_t con_ring_read(const con_ring_t *r, uint32_t *pos, uint8_t *out, size_t max, uint32_t *lost);
bool con_lines_next(const con_ring_t *r, con_lines_t *s, uint32_t now_ms);
void con_lines_done(con_lines_t *s);
uint32_t con_lines_waiting(const con_ring_t *r, const con_lines_t *s);
int con_syslog_format(char *out, size_t cap, const char *msg, uint64_t utc_ms, int tz_min, const char *host, const char *app);
int con_allow_parse(const char *s, con_net_t *out, int max);
bool con_allowed(const con_net_t *nets, int n, uint32_t ip);
typedef struct { ...; } con_roam_t;
bool con_roam(con_roam_t *r, bool connected, int rssi, uint32_t now_s);
typedef struct { int lfd; con_net_t allow[...]; int allow_n; uint8_t replay; uint32_t delivered, rejected, last_ip; ...; } con_server_t;
void con_server_init(con_server_t *s, con_ring_t *ring);
bool con_server_open(con_server_t *s, uint16_t port);
void con_server_poll(con_server_t *s);
void con_server_close(con_server_t *s);
#define CON_NETS ...
#define CON_REPLAY_NEW ...
#define CON_REPLAY_ALL ...
#define CON_LINE_MAX ...
#define CON_IDLE_MS ...
#define CON_WRITE_MAX ...
#define CON_CLIENTS ...
"""


@pytest.fixture(scope="session")
def core(tmp_path_factory):
    d = tmp_path_factory.mktemp("core")
    ffi = cffi.FFI()
    ffi.cdef(CDEF)
    ffi.set_source("_console_core", '#include "console_core.h"', include_dirs=[str(DRIVER)])
    ffi.compile(tmpdir=str(d))
    import importlib.util

    so = next(d.glob("_console_core*.so"))
    spec = importlib.util.spec_from_file_location("_console_core", so)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def adapter_bin(tmp_path_factory):
    out = tmp_path_factory.mktemp("adapter") / "host_adapter"
    subprocess.run(["gcc", *FLAGS, "-I", str(DRIVER), str(HERE / "host_adapter.c"), "-o", str(out)], check=True)
    return out


def free_port(kind=socket.SOCK_STREAM):
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Adapter:
    """The adapter with a Raspberry Pi's UART on the other side."""

    def __init__(self, binary, allow="127.0.0.1", write=1, telnet=0, replay=1, syslog=0, ring=65536):
        self.port = free_port()
        args = [str(binary), self.port, allow, write, telnet, replay, syslog, ring]
        self.p = subprocess.Popen([str(a) for a in args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        self.state = self.p.stderr.readline().decode().strip()

    def pi_sends(self, data):
        self.p.stdin.write(data)

    def pi_receives(self, want, timeout=5):
        import select

        got, end = b"", time.time() + timeout
        while want not in got and time.time() < end:
            if select.select([self.p.stdout], [], [], 0.1)[0]:
                got += self.p.stdout.read(4096)
        return got

    def network(self, up):
        self.p.send_signal(signal.SIGUSR2 if up else signal.SIGUSR1)
        time.sleep(0.05)

    def connect(self, source="127.0.0.1"):
        return socket.create_connection(("127.0.0.1", self.port), 5, source_address=(source, 0))

    def stop(self):
        self.p.kill()
        self.p.wait()


@pytest.fixture
def adapter(adapter_bin):
    made = []

    def make(**kw):
        made.append(Adapter(adapter_bin, **kw))
        return made[-1]

    yield make
    for a in made:
        a.stop()


def read_until(sock, want, timeout=5):
    sock.settimeout(0.2)
    got, end = b"", time.time() + timeout
    while want not in got and time.time() < end:
        try:
            b = sock.recv(65536)
        except TimeoutError:
            continue
        if not b:
            break
        got += b
    return got


def wait_for(fn, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    return fn()
