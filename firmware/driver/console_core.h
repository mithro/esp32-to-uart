/* console_core.h - the part of the console bridge that does not depend on Tasmota.
 * SPDX-License-Identifier: Apache-2.0
 *
 * One writer (the UART task) fills a ring buffer. Any number of readers each
 * keep their own position in it: every TCP client has one, and so does syslog.
 * A slow or absent reader therefore never holds up the UART or another reader.
 * It only loses data if it falls a whole buffer behind, and it is told so.
 *
 * Plain C with BSD sockets, so the same code runs on the ESP32 (lwIP) and on a
 * PC, where firmware/tests drives it against a real conserver and rsyslog.
 */
#ifndef CONSOLE_CORE_H
#define CONSOLE_CORE_H

#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <arpa/inet.h>
#ifdef ESP_PLATFORM
#include <lwip/api.h>
#include <lwip/tcp.h>
#ifdef __cplusplus
extern "C" {                       // this one does not say so itself
#endif
#include <lwip/priv/sockets_priv.h>
#ifdef __cplusplus
}
#endif
#else
#include <sys/ioctl.h>
#include <linux/sockios.h>
#endif

#ifdef __cplusplus
extern "C" {
#endif

#ifndef CON_CLIENTS
#define CON_CLIENTS      4        // TCP connections at a time
#endif
#define CON_NETS         8        // entries in the allow list
#define CON_MARKS        1024     // line starts remembered with their time
#define CON_WRITE_MAX    256      // bytes the writer publishes at a time
#define CON_LINE_MAX     480      // longest syslog message, longer lines are split
#define CON_IDLE_MS      2000     // send an unfinished line (a prompt) after this long
#define CON_TAG          "esp32-to-uart"

/* ---------- ring buffer ---------- */

typedef struct { uint32_t pos, ms; } con_mark_t;

typedef struct {
  uint8_t   *buf;
  uint32_t   size;                // a power of two
  uint32_t   head;                // bytes received since start; wraps
  uint32_t   last_ms;             // when the last byte came in
  uint32_t   marks;               // line starts since start; wraps
  bool       bol;                 // the next byte starts a line
  bool       full;                // the buffer has been filled once: head alone can't tell, it wraps
  con_mark_t mark[CON_MARKS];
} con_ring_t;

static inline uint32_t con_load(const uint32_t *p) { return __atomic_load_n(p, __ATOMIC_ACQUIRE); }
static inline void con_store(uint32_t *p, uint32_t v) { __atomic_store_n(p, v, __ATOMIC_RELEASE); }

static inline void con_ring_init(con_ring_t *r, uint8_t *buf, uint32_t size) {
  memset(r, 0, sizeof(*r));
  r->buf = buf;
  r->size = size;
  r->bol = true;
}

/* What a reader can rely on: the writer may be overwriting the oldest CON_WRITE_MAX bytes. */
static inline uint32_t con_ring_keep(const con_ring_t *r) { return r->size - CON_WRITE_MAX; }

/* Writer only. */
static inline void con_ring_write(con_ring_t *r, const uint8_t *data, size_t len, uint32_t ms) {
  while (len) {
    size_t n = len > CON_WRITE_MAX ? CON_WRITE_MAX : len;
    uint32_t h = r->head;
    for (size_t i = 0; i < n; i++, h++) {
      if (r->bol) {
        con_mark_t *m = &r->mark[r->marks % CON_MARKS];
        m->pos = h;
        m->ms = ms;
        con_store(&r->marks, r->marks + 1);
        r->bol = false;
      }
      r->buf[h & (r->size - 1)] = data[i];
      if (data[i] == '\n') { r->bol = true; }
    }
    con_store(&r->last_ms, ms);
    if (h > con_ring_keep(r)) { r->full = true; }
    con_store(&r->head, h);
    data += n;
    len -= n;
  }
}

/* Copy up to max bytes from *pos. *pos only moves if the reader was overtaken,
 * by the number of bytes returned in *lost. The caller adds what it used. */
static inline size_t con_ring_read(const con_ring_t *r, uint32_t *pos, uint8_t *out, size_t max, uint32_t *lost) {
  const uint32_t keep = con_ring_keep(r);
  *lost = 0;
  for (;;) {
    uint32_t behind = con_load(&r->head) - *pos;
    if (behind > keep) {
      // Rejoin with some room to spare, or the writer catches up again at once.
      uint32_t skip = behind - (keep - keep / 8);
      *pos += skip;
      *lost += skip;
      continue;
    }
    size_t n = behind < max ? behind : max;
    for (size_t i = 0; i < n; i++) { out[i] = r->buf[(*pos + i) & (r->size - 1)]; }
    if (con_load(&r->head) - *pos <= keep) { return n; }  // not overwritten while copying
  }
}

/* ---------- lines for syslog ---------- */

typedef struct {
  uint32_t pos;                   // next byte to read
  uint32_t mark;                  // next line start to look at
  uint32_t mark_ms;               // time of the line being read
  uint8_t  in[64];                // bytes read but not used yet
  uint8_t  in_n, in_i;
  char     line[CON_LINE_MAX + 1];
  uint16_t len;
  uint32_t line_ms;               // when the line in line[] started
  uint32_t lost;                  // bytes lost, all told
  uint8_t  esc;                   // inside a terminal escape sequence
  bool     cr;                    // the last byte was a CR
  bool     partial;               // the line's beginning was already sent
  bool     ready;                 // line[] is complete and waits for con_lines_done()
} con_lines_t;

static inline uint32_t con_mark_time(const con_ring_t *r, con_lines_t *s, uint32_t pos) {
  uint32_t marks = con_load(&r->marks);
  if (marks - s->mark > CON_MARKS - 8) { s->mark = marks - (CON_MARKS - 8); }
  while (s->mark != marks) {
    const con_mark_t *m = &r->mark[s->mark % CON_MARKS];
    if ((int32_t)(m->pos - pos) > 0) { break; }
    s->mark_ms = m->ms;
    s->mark++;
  }
  return s->mark_ms;
}

static inline void con_lines_put(con_lines_t *s, uint8_t c) { s->line[s->len++] = (char)c; }

/* True when s->line holds a line to send. Call con_lines_done() once it is sent. */
static inline bool con_lines_next(const con_ring_t *r, con_lines_t *s, uint32_t now_ms) {
  if (s->ready) { return true; }
  for (;;) {
    if (s->in_i == s->in_n) {
      uint32_t lost;
      s->in_i = 0;
      s->in_n = (uint8_t)con_ring_read(r, &s->pos, s->in, sizeof(s->in), &lost);
      if (lost) {
        s->lost += lost;
        s->esc = 0;
        s->cr = s->partial = false;
        s->line_ms = con_mark_time(r, s, s->pos);
        s->len = (uint16_t)snprintf(s->line, sizeof(s->line), "[" CON_TAG ": %lu bytes lost here]", (unsigned long)lost);
        s->pos += s->in_n;
        s->ready = true;
        return true;
      }
      if (!s->in_n) {
        if (s->len && (int32_t)(now_ms - con_load(&r->last_ms)) >= CON_IDLE_MS) {
          s->partial = s->ready = true;
          s->line[s->len] = 0;
          return true;
        }
        return false;
      }
      s->pos += s->in_n;
    }
    uint32_t at = s->pos - s->in_n + s->in_i;
    uint8_t c = s->in[s->in_i];

    if (s->cr && c != '\r' && c != '\n' && s->len) {      // a lone CR ends a line too (progress displays)
      s->cr = false;
      s->ready = true;
      s->line[s->len] = 0;
      return true;                                        // c stays in in[] for the next line
    }
    s->in_i++;

    if (s->esc) {                                         // drop colours and cursor movement
      if (s->esc == 1) { s->esc = c == '[' ? 2 : c == ']' ? 3 : (c == '(' || c == ')') ? 4 : 0; }
      else if (s->esc == 2) { if (c >= 0x40 && c <= 0x7e) { s->esc = 0; } }
      else if (s->esc == 3) { if (c == 0x07) { s->esc = 0; } else if (c == 0x1b) { s->esc = 4; } }
      else { s->esc = 0; }
      if (c != '\n') { continue; }
      s->esc = 0;                                         // a cut-off sequence must not swallow the next line
    }
    if (c == '\n') {
      s->cr = false;
      if (s->len) {
        s->ready = true;
        s->line[s->len] = 0;
        return true;
      }
      s->partial = false;
      continue;
    }
    if (c == '\r') { s->cr = true; continue; }
    s->cr = false;
    if (c == 0x1b) { s->esc = 1; continue; }
    if (c == '\b') { if (s->len) { s->len--; } continue; }
    if (c == '\t') { c = ' '; }
    if (c < 0x20 || c == 0x7f) { continue; }
    if (!s->len) {
      s->line_ms = con_mark_time(r, s, at);
      if (s->partial) { s->line_ms = con_load(&r->last_ms); s->partial = false; }
    }
    con_lines_put(s, c);
    if (s->len == CON_LINE_MAX) {
      s->ready = true;
      s->line[s->len] = 0;
      return true;
    }
  }
}

static inline void con_lines_done(con_lines_t *s) {
  s->ready = false;
  s->len = 0;
}

/* Bytes received that syslog has not had yet. */
static inline uint32_t con_lines_waiting(const con_ring_t *r, const con_lines_t *s) {
  return con_load(&r->head) - s->pos + (uint32_t)(s->in_n - s->in_i) + s->len;
}

/* RFC 5424. utc_ms 0 means the time is not known, sent as "-": the server then uses its own. */
static inline int con_syslog_format(char *out, size_t cap, const char *msg, uint64_t utc_ms, int tz_min,
                                    const char *host, const char *app) {
  char ts[40] = "-";
  if (utc_ms) {
    int64_t t = (int64_t)(utc_ms / 1000) + tz_min * 60;
    uint32_t sod = (uint32_t)(t % 86400);
    // civil-from-days, https://howardhinnant.github.io/date_algorithms.html
    int32_t z = (int32_t)(t / 86400) + 719468;
    uint32_t era = (uint32_t)z / 146097, doe = (uint32_t)z % 146097;
    uint32_t yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    uint32_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100), mp = (5 * doy + 2) / 153;
    uint32_t day = doy - (153 * mp + 2) / 5 + 1, mon = mp < 10 ? mp + 3 : mp - 9;
    uint32_t year = yoe + era * 400 + (mon <= 2);
    uint32_t off = (uint32_t)(tz_min < 0 ? -tz_min : tz_min);
    snprintf(ts, sizeof(ts), "%04u-%02u-%02uT%02u:%02u:%02u.%03u%c%02u:%02u",
             (unsigned)(year % 10000), (unsigned)(mon % 100), (unsigned)(day % 100), (unsigned)(sod / 3600 % 100),
             (unsigned)(sod / 60 % 60), (unsigned)(sod % 60), (unsigned)(utc_ms % 1000),
             tz_min < 0 ? '-' : '+', (unsigned)(off / 60 % 100), (unsigned)(off % 60));
  }
  int n = snprintf(out, cap, "<134>1 %s %s %s - - - %s", ts, host, app, msg);  // local0.info, as Tasmota uses
  return n < 0 ? 0 : (size_t)n >= cap ? (int)cap - 1 : n;
}

/* ---------- who may connect ---------- */

typedef struct { uint32_t net, mask; } con_net_t;           // host byte order

/* "192.0.2.10, 198.51.100.0/24", "any", or empty for nobody. Entries, or -1 if it does not parse. */
static inline int con_allow_parse(const char *s, con_net_t *out, int max) {
  int n = 0;
  for (;;) {
    while (*s == ' ' || *s == ',') { s++; }
    if (!*s) { return n; }
    if (n == max) { return -1; }
    if (!strncmp(s, "any", 3) && (!s[3] || s[3] == ' ' || s[3] == ',')) {
      out[n].net = out[n].mask = 0;
      n++;
      s += 3;
      continue;
    }
    uint32_t ip = 0;
    unsigned long v;
    char *end;
    for (int i = 0; i < 4; i++) {
      if (*s < '0' || *s > '9') { return -1; }
      v = strtoul(s, &end, 10);
      if (v > 255 || end - s > 3) { return -1; }
      ip = ip << 8 | (uint32_t)v;
      s = end;
      if (i < 3 && *s++ != '.') { return -1; }
    }
    unsigned long bits = 32;
    if (*s == '/') {
      s++;
      if (*s < '0' || *s > '9') { return -1; }
      bits = strtoul(s, &end, 10);
      if (bits > 32) { return -1; }
      s = end;
    }
    if (*s && *s != ' ' && *s != ',') { return -1; }
    out[n].mask = bits ? 0xffffffffu << (32 - bits) : 0;
    out[n].net = ip & out[n].mask;
    n++;
  }
}

static inline bool con_allowed(const con_net_t *nets, int n, uint32_t ip) {
  for (int i = 0; i < n; i++) {
    if ((ip & nets[i].mask) == nets[i].net) { return true; }
  }
  return false;
}

/* ---------- TCP server ---------- */

enum { CON_REPLAY_NONE, CON_REPLAY_NEW, CON_REPLAY_ALL };

enum {                                                      // the telnet bytes used here (RFC 854 to 858)
  TN_SE = 240, TN_BRK = 243, TN_SB = 250, TN_WILL = 251, TN_WONT = 252, TN_DO = 253, TN_DONT = 254, TN_IAC = 255,
  TN_BINARY = 0, TN_ECHO = 1, TN_SGA = 3,
};

typedef struct {
  int      fd;                    // -1 when free
  uint32_t ip;                    // host byte order
  uint32_t pos;                   // next byte of the ring to send
  uint32_t order;                 // which connection came first
  uint8_t  out[96];               // telnet replies and notices, sent before anything else
  uint8_t  out_n;
  uint8_t  tn, tn_cmd;            // telnet parser state
  bool     tn_cr;
} con_client_t;

typedef struct {
  con_ring_t  *ring;
  int          lfd;               // -1 when closed
  con_net_t    allow[CON_NETS];
  int          allow_n;
  bool         write_ok;          // clients may type
  bool         telnet;
  uint8_t      replay;
  con_client_t c[CON_CLIENTS];
  uint32_t     delivered;         // the furthest any client has confirmed
  uint32_t     accepted, rejected, last_ip;   // last_ip: the last one refused
  size_t     (*room)(void *ctx);                                    // bytes tx() can take now
  void       (*tx)(void *ctx, const uint8_t *data, size_t len);     // to the UART
  void       (*brk)(void *ctx);                                     // send a serial BREAK
  void        *ctx;
} con_server_t;

static inline void con_server_init(con_server_t *s, con_ring_t *ring) {
  memset(s, 0, sizeof(*s));
  s->ring = ring;
  s->lfd = -1;
  for (int i = 0; i < CON_CLIENTS; i++) { s->c[i].fd = -1; }
}

/* Bytes given to TCP that the other end has not confirmed. False when the connection is already gone. */
static inline bool con_unconfirmed(int fd, uint32_t *n) {
#ifdef ESP_PLATFORM
  struct lwip_sock *k = lwip_socket_dbg_get_socket(fd);
  if (!k || !k->conn) { return false; }
  struct tcp_pcb *pcb = k->conn->pcb.tcp;
  if (!pcb) { return false; }
  *n = pcb->snd_lbb - pcb->lastack;
#else
  int v;
  if (ioctl(fd, SIOCOUTQ, &v) < 0) { return false; }
  *n = (uint32_t)v;
#endif
  return true;
}

static inline void con_client_close(con_client_t *c) {
  if (c->fd >= 0) { close(c->fd); }
  c->fd = -1;
}

static inline void con_server_close(con_server_t *s) {
  for (int i = 0; i < CON_CLIENTS; i++) { con_client_close(&s->c[i]); }
  if (s->lfd >= 0) { close(s->lfd); }
  s->lfd = -1;
}

static inline int con_server_clients(const con_server_t *s) {
  int n = 0;
  for (int i = 0; i < CON_CLIENTS; i++) { n += s->c[i].fd >= 0; }
  return n;
}

static inline bool con_nonblock(int fd) {
  int fl = fcntl(fd, F_GETFL, 0);
  return fl >= 0 && fcntl(fd, F_SETFL, fl | O_NONBLOCK) >= 0;
}

static inline bool con_server_open(con_server_t *s, uint16_t port) {
  con_server_close(s);
  if (!port || !s->allow_n) { return false; }               // nobody may connect, so do not listen
  int fd = socket(AF_INET, SOCK_STREAM, 0);
  if (fd < 0) { return false; }
  int on = 1;
  struct sockaddr_in a;
  memset(&a, 0, sizeof(a));
  a.sin_family = AF_INET;
  a.sin_port = htons(port);
  a.sin_addr.s_addr = htonl(INADDR_ANY);
  setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &on, sizeof(on));
  if (bind(fd, (struct sockaddr *)&a, sizeof(a)) < 0 || listen(fd, 2) < 0 || !con_nonblock(fd)) {
    close(fd);
    return false;
  }
  s->lfd = fd;
  return true;
}

static inline void con_client_out(con_client_t *c, const uint8_t *data, size_t n) {
  if (c->out_n + n > sizeof(c->out)) { return; }
  memcpy(c->out + c->out_n, data, n);
  c->out_n = (uint8_t)(c->out_n + n);
}

static inline void con_server_accept(con_server_t *s) {
  for (;;) {
    struct sockaddr_in a;
    socklen_t al = sizeof(a);
    int fd = accept(s->lfd, (struct sockaddr *)&a, &al);
    if (fd < 0) { return; }
    uint32_t ip = ntohl(a.sin_addr.s_addr);
    con_client_t *slot = NULL;
    if (con_allowed(s->allow, s->allow_n, ip)) {
      for (int i = 0; i < CON_CLIENTS && !slot; i++) {
        if (s->c[i].fd < 0) { slot = &s->c[i]; }
      }
      if (!slot) {                                          // full: a host may only push out its own, older connection
        for (int i = 0; i < CON_CLIENTS; i++) {
          con_client_t *c = &s->c[i];
          if (c->ip == ip && (!slot || (int32_t)(c->order - slot->order) < 0)) { slot = c; }
        }
        if (slot) { con_client_close(slot); }
      }
    }
    if (!slot || !con_nonblock(fd)) {
      s->rejected++;
      s->last_ip = ip;
      close(fd);
      continue;
    }
    int on = 1, idle = 30, intvl = 10, cnt = 3;             // notice a vanished peer within about a minute
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &on, sizeof(on));
    setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &on, sizeof(on));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &intvl, sizeof(intvl));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &cnt, sizeof(cnt));
    memset(slot, 0, sizeof(*slot));
    slot->fd = fd;
    slot->ip = ip;
    slot->order = ++s->accepted;
    uint32_t head = con_load(&s->ring->head);
    if (s->replay == CON_REPLAY_NEW) { slot->pos = s->delivered; }
    else if (s->replay == CON_REPLAY_ALL) { slot->pos = s->ring->full ? head - con_ring_keep(s->ring) + CON_WRITE_MAX : 0; }
    else { slot->pos = head; }
    if (s->telnet) {
      static const uint8_t hello[] = { TN_IAC, TN_WILL, TN_ECHO, TN_IAC, TN_WILL, TN_SGA,
                                       TN_IAC, TN_WILL, TN_BINARY, TN_IAC, TN_DO, TN_BINARY };
      con_client_out(slot, hello, sizeof(hello));
    }
  }
}

/* Take telnet commands out of what a client sent. Returns the bytes left to type. */
static inline size_t con_telnet_decode(con_server_t *s, con_client_t *c, uint8_t *b, size_t n) {
  size_t o = 0;
  bool broke = false;                                       // one BREAK per read: each one stalls the caller
  for (size_t i = 0; i < n; i++) {
    uint8_t ch = b[i];
    switch (c->tn) {
      case 0:
        if (ch == TN_IAC) { c->tn = 1; break; }
        if (c->tn_cr && ch == 0) { c->tn_cr = false; break; }     // CR NUL is how telnet sends a bare CR
        c->tn_cr = ch == '\r';
        b[o++] = ch;
        break;
      case 1:
        c->tn = 0;
        if (ch == TN_IAC) { b[o++] = ch; }
        else if (ch == TN_BRK) {
          if (s->write_ok && s->brk && !broke) {            // after what was typed before it
            broke = true;
            if (o && s->tx) { s->tx(s->ctx, b, o); }
            o = 0;
            s->brk(s->ctx);
          }
        }
        else if (ch == TN_SB) { c->tn = 3; }
        else if (ch >= TN_WILL) { c->tn_cmd = ch; c->tn = 2; }
        break;
      case 2: {
        c->tn = 0;
        bool known = ch == TN_BINARY || ch == TN_SGA || (ch == TN_ECHO && c->tn_cmd == TN_DO);
        if (!known && (c->tn_cmd == TN_DO || c->tn_cmd == TN_WILL)) {
          uint8_t no[3] = { TN_IAC, (uint8_t)(c->tn_cmd == TN_DO ? TN_WONT : TN_DONT), ch };
          con_client_out(c, no, sizeof(no));
        }
        break;
      }
      case 3: if (ch == TN_IAC) { c->tn = 4; } break;
      default: c->tn = ch == TN_SE ? 0 : 3; break;
    }
  }
  return o;
}

static inline bool con_again(void) { return errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR || errno == ENOMEM; }

/* False when the connection is gone. */
static inline bool con_client_recv(con_server_t *s, con_client_t *c) {
  uint8_t b[128];
  size_t want = sizeof(b);
  if (s->write_ok && s->room) {
    size_t room = s->room(s->ctx);
    if (room < want) { want = room; }
    if (!want) { return true; }                             // let TCP hold the rest back
  }
  int n = (int)recv(c->fd, b, want, MSG_DONTWAIT);
  if (n == 0) { return false; }
  if (n < 0) { return con_again(); }
  size_t len = s->telnet ? con_telnet_decode(s, c, b, (size_t)n) : (size_t)n;
  if (len && s->write_ok && s->tx) { s->tx(s->ctx, b, len); }
  return true;
}

static inline bool con_client_send(con_server_t *s, con_client_t *c) {
  uint8_t b[512];
  for (int turns = 0; turns < 8; turns++) {
    if (c->out_n) {
      int n = (int)send(c->fd, c->out, c->out_n, MSG_DONTWAIT | MSG_NOSIGNAL);
      if (n < 0) { return con_again(); }
      c->out_n = (uint8_t)(c->out_n - n);
      memmove(c->out, c->out + n, c->out_n);
      if (c->out_n) { return true; }
    }
    uint32_t lost;
    size_t len = con_ring_read(s->ring, &c->pos, b, sizeof(b), &lost);
    if (lost) {
      c->out_n = (uint8_t)snprintf((char *)c->out, sizeof(c->out), "\r\n[" CON_TAG ": %lu bytes lost here]\r\n", (unsigned long)lost);
      continue;
    }
    if (!len) { return true; }
    if (s->telnet) {                                        // a data byte 255 is sent doubled
      uint8_t *ff = (uint8_t *)memchr(b, TN_IAC, len);
      if (ff == b) {
        static const uint8_t two[] = { TN_IAC, TN_IAC };
        con_client_out(c, two, sizeof(two));
        c->pos++;
        continue;
      }
      if (ff) { len = (size_t)(ff - b); }
    }
    int n = (int)send(c->fd, b, len, MSG_DONTWAIT | MSG_NOSIGNAL);
    if (n < 0) { return con_again(); }
    c->pos += (uint32_t)n;
    if ((size_t)n < len) { return true; }
  }
  return true;
}

/* What TCP took is not yet what the client got: when the Wi-Fi drops, it is lost with the connection.
 * So only what has been confirmed counts, and the next client gets the rest again. */
static inline void con_client_confirmed(con_server_t *s, const con_client_t *c) {
  uint32_t n;
  if (!con_unconfirmed(c->fd, &n) || n > c->pos) { return; }
  if ((int32_t)(c->pos - n - s->delivered) > 0) { s->delivered = c->pos - n; }
}

static inline void con_server_poll(con_server_t *s) {
  if (s->lfd < 0) { return; }
  // Positions are compared by their signed difference, so this one must not fall 2 GiB behind.
  uint32_t head = con_load(&s->ring->head);
  if (head - s->delivered > 0x40000000u) { s->delivered = head - 0x20000000u; }
  con_server_accept(s);
  for (int i = 0; i < CON_CLIENTS; i++) {
    con_client_t *c = &s->c[i];
    if (c->fd < 0) { continue; }
    bool ok = con_client_recv(s, c) && con_client_send(s, c);
    con_client_confirmed(s, c);
    if (!ok) { con_client_close(c); }
  }
}

/* ---------- a better access point ----------
 * Tasmota starts on the access point it used last, however weak, and looks for a stronger
 * one every 44 minutes. So look once soon after the start, and again while the signal is
 * weak: after half a minute, then 5, 10, 20 and 40 minutes apart. Looking takes the radio
 * off its channel for a few seconds, so a signal that wavers around the limit must not
 * bring the next look closer: only ten minutes of a good one do. */
#ifndef CON_WIFI_WEAK_DBM
#define CON_WIFI_WEAK_DBM  (-70)           // weaker than this is weak
#endif
#ifndef CON_WIFI_GOOD_DBM
#define CON_WIFI_GOOD_DBM  (-65)           // and stays so until it is at least this
#endif
#define CON_ROAM_START_S   10u
#define CON_ROAM_WEAK_S    30u
#define CON_ROAM_AGAIN_S   300u
#define CON_ROAM_MAX_S     2400u
#define CON_ROAM_GOOD_S    600u

typedef struct {
  uint32_t start_s;                        // first connected
  uint32_t look_s;                         // last look
  uint32_t wait_s;                         // and how long after it the next one may come
  uint32_t weak_s;                         // weak since
  uint32_t good_s;                         // good since
  bool     started;
  bool     looked;                         // the look after the start is done
  bool     weak;
  bool     good;
} con_roam_t;

/* Call this once a second. True: look for a stronger access point now. */
static inline bool con_roam(con_roam_t *r, bool connected, int rssi, uint32_t now_s) {
  if (!connected) {                        // a move is also a short disconnect: the waiting time stays
    r->weak = r->good = false;
    return false;
  }
  if (!r->started) {
    r->started = true;
    r->start_s = now_s;
  }
  if (!r->looked) {
    if (now_s - r->start_s < CON_ROAM_START_S) { return false; }
    r->looked = true;
    r->look_s = now_s;
    r->wait_s = CON_ROAM_AGAIN_S;
    return true;
  }
  if (rssi >= CON_WIFI_GOOD_DBM) {
    r->weak = false;
    if (!r->good) {
      r->good = true;
      r->good_s = now_s;
    }
    if (now_s - r->good_s >= CON_ROAM_GOOD_S) { r->wait_s = 0; }
    return false;
  }
  r->good = false;
  if (!r->weak) {
    if (rssi >= CON_WIFI_WEAK_DBM) { return false; }
    r->weak = true;
    r->weak_s = now_s;
  }
  if (now_s - r->weak_s < CON_ROAM_WEAK_S || now_s - r->look_s < r->wait_s) { return false; }
  r->look_s = now_s;
  r->wait_s = r->wait_s < CON_ROAM_AGAIN_S ? CON_ROAM_AGAIN_S
            : r->wait_s * 2 > CON_ROAM_MAX_S ? CON_ROAM_MAX_S : r->wait_s * 2;
  return true;
}

#ifdef __cplusplus
}
#endif
#endif  // CONSOLE_CORE_H
