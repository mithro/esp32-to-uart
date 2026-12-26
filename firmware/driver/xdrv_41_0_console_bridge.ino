/*
  xdrv_41_0_console_bridge.ino - serial console to TCP (conserver, telnet) and syslog

  SPDX-License-Identifier: Apache-2.0

  Part of https://github.com/mithro/esp32-to-uart. This file is Apache 2.0.
  Firmware built from it together with Tasmota is GPL-3.0, like Tasmota.

  Takes the place of Tasmota's own TCP bridge (xdrv_41_tcp_bridge.ino): it is
  named to sort before that file, uses the same "TCP Tx" and "TCP Rx" GPIO
  functions and driver number, and turns the other one off at the end.
*/

#ifdef USE_CONSOLE_BRIDGE
#ifdef XDRV_41
#error "xdrv_41_0_console_bridge.ino has to come before xdrv_41_tcp_bridge.ino"
#endif

#define XDRV_41                 41
#define XDRV_41_KEY             "drvset41"

#ifndef CON_BUFFER_SIZE
#define CON_BUFFER_SIZE         65536      // a power of two: how much console output is kept
#endif
#define CON_UART                UART_NUM_1
#define CON_UART_BUFFER         4096       // 0.35 s at 115200, on top of the UART's own 128 bytes
#define CON_TYPE_BUFFER         1024       // typed by clients, not sent yet
#define CON_EARLY_RX_PIN        3          // listened to before the settings are read
#define CON_CTS_PIN             0          // flow control, unless ConFlow is 0
#define CON_RTS_PIN             1
#define CON_RESET_PIN           5          // to the Pi's RUN, or its power button on a Pi 5
#define CON_RESET_MS            200        // how long RUN is held low
#define CON_BUTTON_OFF_MS       8000       // Pi 5: held for more than 5 s, its button forces the power off
#define CON_BUTTON_WAIT_MS      3000       // then let go
#define CON_BUTTON_ON_MS        300        // and pressed again to start it
#define CON_RESET_QUIET_MS      10000      // after connecting to MQTT, when retained messages come in
#define CON_PORT                4001
#define CON_TASK_PRIORITY       5          // above Tasmota's loop (1), below WiFi
#define CON_SYSLOG_HOLD_MS      1000       // after the first message, so that ARP can finish
#define CON_SYSLOG_TIME_MS      30000      // how long to wait for the clock to be set
#define CON_SYSLOG_RETRY_MS     30000      // after the syslog host's name was not found
#define CON_BREAK_MS            250

#include <driver/gpio.h>
#include <driver/uart.h>
#include "console_core.h"

struct {
  uint32_t crc32;
  uint32_t baud;
  uint16_t port;
  uint8_t  config;                         // Tasmota's serial_config numbering, 3 is 8N1
  uint8_t  write;                          // 0 leaves the TX pin unconnected
  uint8_t  protocol;                       // 0 raw, 1 telnet
  uint8_t  replay;                         // 0 none, 1 what nobody has had yet, 2 all of the buffer
  uint8_t  syslog;
  uint8_t  flow;                           // 1 RTS and CTS
  uint8_t  reset;                          // 0 off, 1 RUN, 5 the power button of a Pi 5
  char     name[33];                       // host name in syslog, empty for Tasmota's own
  char     allow[97];
} ConSettings;

struct {
  volatile bool  on = false;               // the UART is open
  bool           flow = false;             // RTS and CTS are in use
  int            tx = -1;                  // -1: read only
  uint32_t       baud = 115200;            // what the UART is set to now
  uint8_t        config = 3;
  QueueHandle_t  events = nullptr;
  TaskHandle_t   task = nullptr;
  con_ring_t     ring;
  con_server_t   server;
  con_lines_t    lines;
  volatile uint32_t overrun = 0;           // times the UART was not emptied in time
  volatile uint32_t frame = 0;             // frame and parity errors: usually the wrong speed
  volatile bool  resetting = false;
  uint32_t       resets = 0;
  uint32_t       mqtt_ms = 0;              // when MQTT last connected
  volatile uint32_t brk = 0;               // breaks received: the Pi's TXD held low, such as while it has no power
  uint32_t       sent = 0;                 // bytes typed by clients
  bool           loaded = false;           // ConSettings is filled in
  uint32_t       start_ms = 0;             // when the UART was opened, after the application started
  uint32_t       rejected = 0;             // already logged
  bool           reopen = true;
  int            udp = -1;
  uint32_t       syslog_ip = 0;            // network byte order
  uint32_t       syslog_hash = 0;
  uint32_t       syslog_up_ms = 0;
  uint32_t       syslog_wait = 0;
  uint32_t       syslog_lines = 0;
  bool           syslog_up = false;
  con_roam_t     roam = {};
  uint32_t       roams = 0;                // times it looked for a stronger access point
} Con;

/*********************************************************************************************\
 * Settings
\*********************************************************************************************/

void ConSettingsLoad(bool erase) {
  Con.loaded = true;
  memset(&ConSettings, 0, sizeof(ConSettings));
  ConSettings.baud = 115200;
  ConSettings.port = CON_PORT;
  ConSettings.config = 3;
  ConSettings.write = 1;
  ConSettings.protocol = 1;
  ConSettings.replay = CON_REPLAY_NEW;
  ConSettings.syslog = 1;
  ConSettings.flow = 1;                    // harmless without the wires: CTS is pulled to "go ahead"

  ConSettings.reset = 1;

  char key[] = XDRV_41_KEY;
  if (erase) {
    UfsJsonSettingsDelete(key);
    return;
  }
  String json = UfsJsonSettingsRead(key);
  if (!json.length()) { return; }
  JsonParser parser((char*)json.c_str());
  JsonParserObject root = parser.getRootObject();
  if (!root) { return; }
  ConSettings.crc32 = root.getUInt(PSTR("Crc"), 0);
  ConSettings.baud = root.getUInt(PSTR("Baud"), ConSettings.baud);
  ConSettings.port = root.getUInt(PSTR("Port"), ConSettings.port);
  ConSettings.config = root.getUInt(PSTR("Config"), ConSettings.config);
  ConSettings.write = root.getUInt(PSTR("Write"), ConSettings.write);
  ConSettings.protocol = root.getUInt(PSTR("Protocol"), ConSettings.protocol);
  ConSettings.replay = root.getUInt(PSTR("Replay"), ConSettings.replay);
  ConSettings.syslog = root.getUInt(PSTR("Syslog"), ConSettings.syslog);
  ConSettings.flow = root.getUInt(PSTR("Flow"), ConSettings.flow);
  ConSettings.reset = root.getUInt(PSTR("ResetMode"), ConSettings.reset);
  strlcpy(ConSettings.name, root.getStr(PSTR("Name"), ""), sizeof(ConSettings.name));
  strlcpy(ConSettings.allow, root.getStr(PSTR("Allow"), ""), sizeof(ConSettings.allow));
}

void ConSettingsSave(void) {
  if (!Con.loaded) { return; }
  uint32_t crc32 = GetCfgCrc32((uint8_t*)&ConSettings +4, sizeof(ConSettings) -4);
  if (crc32 == ConSettings.crc32) { return; }
  ConSettings.crc32 = crc32;
  Response_P(PSTR("{\"" XDRV_41_KEY "\":{\"Crc\":%u,\"Baud\":%u,\"Port\":%u,\"Config\":%u,\"Write\":%u,\"Protocol\":%u,"
                  "\"Replay\":%u,\"Syslog\":%u,\"Flow\":%u,\"ResetMode\":%u,\"Name\":\"%s\",\"Allow\":\"%s\"}}"),
             ConSettings.crc32, ConSettings.baud, ConSettings.port, ConSettings.config, ConSettings.write, ConSettings.protocol,
             ConSettings.replay, ConSettings.syslog, ConSettings.flow, ConSettings.reset, ConSettings.name, ConSettings.allow);
  if (!UfsJsonSettingsWrite(ResponseData())) {
    AddLog(LOG_LEVEL_ERROR, PSTR("CON: Could not save the settings"));
  }
}

/*********************************************************************************************\
 * UART
\*********************************************************************************************/

// An adapter powered by the Pi starts when the Pi does, so listening comes before everything else.
// This is the first code of the task that ConEarly() makes, and it runs as soon as there are tasks
// at all: before Arduino, Tasmota, the settings and the Wi-Fi. It takes the usual pin and speed,
// and ConInit() puts right what the settings say.
void ConListen(void) {
  uart_config_t config = {};
  config.baud_rate = Con.baud;
  config.data_bits = UART_DATA_8_BITS;
  config.parity = UART_PARITY_DISABLE;
  config.stop_bits = UART_STOP_BITS_1;
  config.flow_ctrl = UART_HW_FLOWCTRL_DISABLE;
  config.source_clk = UART_SCLK_DEFAULT;
  if (ESP_OK != uart_driver_install(CON_UART, CON_UART_BUFFER, CON_TYPE_BUFFER, 16, &Con.events, 0) ||
      ESP_OK != uart_param_config(CON_UART, &config) ||
      ESP_OK != uart_set_pin(CON_UART, UART_PIN_NO_CHANGE, CON_EARLY_RX_PIN, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE)) {
    return;
  }
  // With no Pi on it, an open pin picks up noise and fills the log. Idle is high.
  gpio_pullup_en((gpio_num_t)CON_EARLY_RX_PIN);
  // The UART holds 128 bytes. By default it asks for attention at 120, which leaves
  // 0.7 ms at 115200 before the next byte is lost. Ask at 64 instead.
  uart_set_rx_full_threshold(CON_UART, 64);
  Con.start_ms = millis();
  Con.on = true;
}

void ConTask(void *arg) {
  static uint8_t data[CON_WRITE_MAX];
  ConListen();
  while (!Con.on) { vTaskDelay(portMAX_DELAY); }  // ConInit() reports it
  for (;;) {
    int n = uart_read_bytes(CON_UART, data, sizeof(data), pdMS_TO_TICKS(5));
    if (n > 0) { con_ring_write(&Con.ring, data, n, millis()); }
    uart_event_t event;
    while (xQueueReceive(Con.events, &event, 0)) {
      if (UART_FIFO_OVF == event.type || UART_BUFFER_FULL == event.type) { Con.overrun = Con.overrun + 1; }
      else if (UART_FRAME_ERR == event.type || UART_PARITY_ERR == event.type) { Con.frame = Con.frame + 1; }
      else if (UART_BREAK == event.type) { Con.brk = Con.brk + 1; }
    }
    if (n < 0) { vTaskDelay(pdMS_TO_TICKS(5)); }
  }
}

// Runs before the scheduler starts, together with the constructors of global C++ objects.
extern "C" void __attribute__((constructor)) ConEarly(void) {
  uint32_t size = CON_BUFFER_SIZE;
  uint8_t *buf;
  while (!(buf = (uint8_t*)malloc(size)) && size > 8192) { size /= 2; }
  if (!buf) { return; }
  con_ring_init(&Con.ring, buf, size);
  xTaskCreate(ConTask, "console", 4096, nullptr, CON_TASK_PRIORITY, &Con.task);
}

void ConUartEnd(void) {
  if (Con.task) { vTaskDelete(Con.task); }
  if (uart_is_driver_installed(CON_UART)) { uart_driver_delete(CON_UART); }
  gpio_reset_pin((gpio_num_t)CON_EARLY_RX_PIN);
  free(Con.ring.buf);
  Con.ring.buf = nullptr;
  Con.task = nullptr;
  Con.on = false;
}

void ConUartSpeed(void) {                  // only touch what changes: the Pi may be talking
  if (Con.baud != ConSettings.baud) {
    uart_set_baudrate(CON_UART, ConSettings.baud);
    Con.baud = ConSettings.baud;
  }
  if (Con.config != ConSettings.config) {
    uint32_t config = ConvertSerialConfig(ConSettings.config);
    uart_set_word_length(CON_UART, (uart_word_length_t)((config >> 2) & 3));
    uart_set_parity(CON_UART, (uart_parity_t)(config & 3));
    uart_set_stop_bits(CON_UART, (uart_stop_bits_t)((config >> 4) & 3));
    Con.config = ConSettings.config;
  }
}

bool ConFlowPinsFree(void) {
  return !TasmotaGlobal.gpio_pin[CON_CTS_PIN] && !TasmotaGlobal.gpio_pin[CON_RTS_PIN];
}

void ConFlowBegin(void) {
  if (!ConSettings.flow) { return; }
  if (!ConFlowPinsFree()) {
    AddLog(LOG_LEVEL_ERROR, PSTR("CON: No flow control, GPIO%d or GPIO%d is in use"), CON_CTS_PIN, CON_RTS_PIN);
    return;
  }
  uart_set_pin(CON_UART, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE, CON_RTS_PIN, CON_CTS_PIN);
  // Low means "go ahead". With the wire missing, or a Pi that does not drive it, that is what it should read.
  gpio_set_pull_mode((gpio_num_t)CON_CTS_PIN, GPIO_PULLDOWN_ONLY);
  // The UART asks the Pi to wait by itself when 100 of its 128 bytes are full. That only happens when
  // nothing empties it, as during a flash write. The buffer behind it never says no: it drops the oldest.
  Con.flow = ESP_OK == uart_set_hw_flow_ctrl(CON_UART, UART_HW_FLOWCTRL_CTS_RTS, 100);
}

size_t ConRoom(void *ctx) {
  size_t room = 0;
  uart_get_tx_buffer_free_size(CON_UART, &room);
  return room;
}

void ConType(void *ctx, const uint8_t *data, size_t len) {
  uart_write_bytes(CON_UART, data, len);
  Con.sent += len;
}

void ConBreak(void *ctx) {
  uart_wait_tx_done(CON_UART, pdMS_TO_TICKS(100));  // finish what is being sent
  uart_set_line_inverse(CON_UART, UART_SIGNAL_TXD_INV);
  delay(CON_BREAK_MS);
  uart_set_line_inverse(CON_UART, UART_SIGNAL_INV_DISABLE);
  AddLog(LOG_LEVEL_INFO, PSTR("CON: Break sent"));
}

void ConInit(void) {
  ConSettingsLoad(false);
  if (!PinUsed(GPIO_TCP_RX)) {
    ConUartEnd();
    return;
  }
  if (!Con.on) {
    AddLog(LOG_LEVEL_ERROR, PSTR("CON: Could not open the UART"));
    ConUartEnd();
    return;
  }
  con_server_init(&Con.server, &Con.ring);

  ConUartSpeed();
  if (ConSettings.write && PinUsed(GPIO_TCP_TX)) { Con.tx = Pin(GPIO_TCP_TX); }
  int rx = Pin(GPIO_TCP_RX);
  uart_set_pin(CON_UART, Con.tx, CON_EARLY_RX_PIN == rx ? UART_PIN_NO_CHANGE : rx, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
  gpio_pullup_en((gpio_num_t)rx);
  ConFlowBegin();

  AddLog(LOG_LEVEL_INFO, PSTR("CON: UART%d %u %s, buffer %u kB, listening since %u ms after start, %u bytes so far%s%s"),
         CON_UART, ConSettings.baud, GetSerialConfig(ConSettings.config).c_str(), Con.ring.size / 1024,
         Con.start_ms, con_load(&Con.ring.head),
         Con.tx < 0 ? PSTR(", read only") : "", Con.flow ? PSTR(", flow control") : "");
}

/*********************************************************************************************\
 * Reset
 *
 * The pin is an input, so not driven at all, except while a reset is going on. It is never
 * driven high. Whatever restarts the adapter makes it an input again.
\*********************************************************************************************/

void ConResetHold(uint32_t ms) {
  gpio_num_t pin = (gpio_num_t)CON_RESET_PIN;
  gpio_set_level(pin, 0);
  gpio_set_direction(pin, GPIO_MODE_OUTPUT_OD);
  vTaskDelay(pdMS_TO_TICKS(ms));
  gpio_set_direction(pin, GPIO_MODE_INPUT);
}

// A task of its own, so that nothing the main loop is busy with can keep the Pi held in reset.
void ConResetTask(void *arg) {
  if (5 == (int)arg) {
    ConResetHold(CON_BUTTON_OFF_MS);
    vTaskDelay(pdMS_TO_TICKS(CON_BUTTON_WAIT_MS));
    ConResetHold(CON_BUTTON_ON_MS);
  } else {
    ConResetHold(CON_RESET_MS);
  }
  Con.resetting = false;
  vTaskDelete(nullptr);
}

const char* ConResetRefused(void) {        // nullptr if it may go ahead
  if (!ConSettings.reset) { return PSTR("Off, see ConResetMode"); }
  if (TasmotaGlobal.gpio_pin[CON_RESET_PIN]) { return PSTR("GPIO5 is in use"); }
  if (Con.resetting) { return PSTR("Already resetting"); }
  if (TasmotaGlobal.restart_flag || TasmotaGlobal.ota_state_flag) { return PSTR("The adapter is about to restart"); }
  // Tasmota doesn't say reliably where a command came from: one sent from the web page can be put in
  // a Backlog, a rule or a timer. So these two hold for every source, USB too.
  if (Settings->webserver && !strlen(SettingsText(SET_WEBPWD))) { return PSTR("Set WebPassword first"); }
  // A retained MQTT message, which comes in at every connect, must not reset the Pi each time.
  if (Con.mqtt_ms && (millis() - Con.mqtt_ms) < CON_RESET_QUIET_MS) { return PSTR("Too soon after connecting to MQTT"); }
  return nullptr;
}

/*********************************************************************************************\
 * TCP
\*********************************************************************************************/

void ConServerLoop(void) {
  if (Con.reopen) {
    Con.reopen = false;
    con_server_t *s = &Con.server;
    con_server_close(s);
    s->allow_n = max(con_allow_parse(ConSettings.allow, s->allow, CON_NETS), 0);
    s->write_ok = Con.tx >= 0;
    s->telnet = ConSettings.protocol;
    s->replay = ConSettings.replay;
    s->room = ConRoom;
    s->tx = ConType;
    s->brk = ConBreak;
    if (con_server_open(s, ConSettings.port)) {
      AddLog(LOG_LEVEL_INFO, PSTR("CON: Port %d open to %s"), ConSettings.port, ConSettings.allow);
      if (!strlen(SettingsText(SET_WEBPWD))) {
        AddLog(LOG_LEVEL_INFO, PSTR("CON: Anyone who can open the web page can change that, it has no password"));
      }
    } else if (ConSettings.port && s->allow_n) {
      AddLog(LOG_LEVEL_ERROR, PSTR("CON: Could not open port %d"), ConSettings.port);
    } else {
      AddLog(LOG_LEVEL_INFO, PSTR("CON: Port closed, ConAllow says who may connect"));
    }
  }
  con_server_poll(&Con.server);
  if (Con.server.rejected != Con.rejected) {
    Con.rejected = Con.server.rejected;
    AddLog(LOG_LEVEL_INFO, PSTR("CON: Refused %s"), IPAddress(htonl(Con.server.last_ip)).toString().c_str());
  }
}

/*********************************************************************************************\
 * Syslog
\*********************************************************************************************/

const char* ConName(void) {
  return ConSettings.name[0] ? ConSettings.name : NetworkHostname();
}

bool ConSyslogSend(const char *msg, uint32_t line_ms) {
  static char out[CON_LINE_MAX + 128];
  uint64_t utc = 0;
  if (UtcTime() > START_VALID_TIME) { utc = RtcUtcMillis() - (uint32_t)(millis() - line_ms); }
  int len = con_syslog_format(out, sizeof(out), msg, utc, Rtc.time_timezone, ConName(), "console");
  struct sockaddr_in to;
  memset(&to, 0, sizeof(to));
  to.sin_family = AF_INET;
  to.sin_port = htons(Settings->syslog_port);
  to.sin_addr.s_addr = Con.syslog_ip;
  return sendto(Con.udp, out, len, MSG_DONTWAIT, (struct sockaddr*)&to, sizeof(to)) >= 0;
}

void ConSyslogLoop(bool network) {
  // A reader that is not reading still has to be moved along, or its position would go stale.
  if (con_load(&Con.ring.head) - Con.lines.pos > 0x40000000) { Con.lines.pos = con_load(&Con.ring.head) - 0x20000000; }

  const char *host = SettingsText(SET_SYSLOG_HOST);
  if (!network || !ConSettings.syslog || !host[0]) {
    Con.syslog_up = false;
    return;
  }
  if (Con.syslog_wait && !TimeReached(Con.syslog_wait)) { return; }
  Con.syslog_wait = 0;

  uint32_t hash = GetHash(host, strlen(host));
  if (!Con.syslog_up || hash != Con.syslog_hash) {
    IPAddress ip;
    if (Con.udp < 0) { Con.udp = socket(AF_INET, SOCK_DGRAM, 0); }
    if (Con.udp < 0 || !WifiHostByName(host, ip)) {
      AddLog(LOG_LEVEL_INFO, PSTR("CON: Syslog host %s not found"), host);
      Con.syslog_wait = millis() + CON_SYSLOG_RETRY_MS;
      return;
    }
    Con.syslog_ip = (uint32_t)ip;
    Con.syslog_hash = hash;
    Con.syslog_up = true;
    // Counted from the first connection only: without a clock, a later drop has no reason to wait again.
    if (!Con.syslog_up_ms) { Con.syslog_up_ms = millis() | 1; }
    char msg[96];
    snprintf_P(msg, sizeof(msg), PSTR("[" CON_TAG ": connected, %u bytes waiting]"), con_lines_waiting(&Con.ring, &Con.lines));
    ConSyslogSend(msg, millis());
    Con.syslog_wait = millis() + CON_SYSLOG_HOLD_MS;
    return;
  }
  // The lines carry the time they were printed, which is only known once the clock is set.
  if (UtcTime() <= START_VALID_TIME && (millis() - Con.syslog_up_ms) < CON_SYSLOG_TIME_MS) { return; }

  for (uint32_t i = 0; i < 4 && con_lines_next(&Con.ring, &Con.lines, millis()); i++) {
    if (!ConSyslogSend(Con.lines.line, Con.lines.line_ms)) {
      Con.syslog_wait = millis() + 50;     // out of packet buffers: keep the line and try again
      return;
    }
    con_lines_done(&Con.lines);
    Con.syslog_lines++;
  }
}

void ConLoop(void) {
  static uint32_t last = 0;
  if ((millis() - last) < 5) { return; }
  last = millis();
  bool network = !TasmotaGlobal.global_state.network_down;
  if (network || !Con.reopen) { ConServerLoop(); }  // no sockets before the network has been up once
  ConSyslogLoop(network);
}

/*********************************************************************************************\
 * Commands
\*********************************************************************************************/

const char kConCommands[] PROGMEM = "Con|"  // Prefix
  "Port|Allow|Write|Protocol|Replay|Syslog|Name|Baud|Serial|Flow|Break|ResetMode|Reset|Status|Config";

void (* const ConCommand[])(void) PROGMEM = {
  &CmndConPort, &CmndConAllow, &CmndConWrite, &CmndConProtocol, &CmndConReplay, &CmndConSyslog, &CmndConName,
  &CmndConBaud, &CmndConSerial, &CmndConFlow, &CmndConBreak,
  &CmndConResetMode, &CmndConReset, &CmndConStatus, &CmndConConfig };

void CmndConConfig(void) {
  // Every setting at once, by the name of its command, so that a tool can compare them with what it wants.
  Response_P(PSTR("{\"%s\":{\"ConName\":\"%s\",\"ConAllow\":\"%s\",\"ConPort\":%u,\"ConProtocol\":%u,\"ConWrite\":%u,"
                  "\"ConReplay\":%u,\"ConSyslog\":%u,\"ConBaud\":%u,\"ConSerial\":\"%s\",\"ConFlow\":%u,\"ConResetMode\":%u}}"),
             XdrvMailbox.command, ConName(), ConSettings.allow[0] ? ConSettings.allow : "none", ConSettings.port,
             ConSettings.protocol, ConSettings.write, ConSettings.replay, ConSettings.syslog, ConSettings.baud,
             GetSerialConfig(ConSettings.config).c_str(), ConSettings.flow, ConSettings.reset);
}

void CmndConPort(void) {
  if (XdrvMailbox.data_len && XdrvMailbox.payload >= 0 && XdrvMailbox.payload <= 65535) {
    ConSettings.port = XdrvMailbox.payload;
    Con.reopen = true;
  }
  ResponseCmndNumber(ConSettings.port);
}

void CmndConAllow(void) {
  // ConAllow 192.0.2.10, 198.51.100.0/24
  // ConAllow any
  // ConAllow none
  if (XdrvMailbox.data_len) {
    con_net_t nets[CON_NETS];
    if (!strcasecmp_P(XdrvMailbox.data, PSTR("none"))) { XdrvMailbox.data[0] = 0; }
    if (strlen(XdrvMailbox.data) >= sizeof(ConSettings.allow) || con_allow_parse(XdrvMailbox.data, nets, CON_NETS) < 0) {
      ResponseCmndError();
      return;
    }
    strlcpy(ConSettings.allow, XdrvMailbox.data, sizeof(ConSettings.allow));
    Con.reopen = true;
  }
  ResponseCmndChar(ConSettings.allow[0] ? ConSettings.allow : "none");
}

void ConCmndSmall(uint8_t *value, uint32_t max_value) {
  if (XdrvMailbox.data_len && XdrvMailbox.payload >= 0 && XdrvMailbox.payload <= (int)max_value) {
    *value = XdrvMailbox.payload;
    Con.reopen = true;
  }
  ResponseCmndNumber(*value);
}

void CmndConWrite(void) {
  uint8_t was = ConSettings.write;
  ConCmndSmall(&ConSettings.write, 1);
  if (was != ConSettings.write) { TasmotaGlobal.restart_flag = 2; }  // the TX pin is set up at start
}

void CmndConProtocol(void) { ConCmndSmall(&ConSettings.protocol, 1); }
void CmndConReplay(void) { ConCmndSmall(&ConSettings.replay, 2); }

void CmndConSyslog(void) {
  if (XdrvMailbox.data_len && XdrvMailbox.payload >= 0 && XdrvMailbox.payload <= 1) { ConSettings.syslog = XdrvMailbox.payload; }
  ResponseCmndNumber(ConSettings.syslog);
}

void CmndConName(void) {
  // Letters, digits, dot and dash only: it goes into the syslog header. "none" goes back to Tasmota's host name.
  if (XdrvMailbox.data_len) {
    bool ok = XdrvMailbox.data_len < sizeof(ConSettings.name);
    for (uint32_t i = 0; ok && i < XdrvMailbox.data_len; i++) {
      char c = XdrvMailbox.data[i];
      ok = isalnum(c) || '.' == c || '-' == c;
    }
    if (!ok) {
      ResponseCmndError();
      return;
    }
    strlcpy(ConSettings.name, strcasecmp_P(XdrvMailbox.data, PSTR("none")) ? XdrvMailbox.data : "", sizeof(ConSettings.name));
  }
  ResponseCmndChar(ConName());
}

void CmndConBaud(void) {
  if (XdrvMailbox.payload >= 300 && XdrvMailbox.payload <= 5000000) {
    ConSettings.baud = XdrvMailbox.payload;
    if (Con.on) { ConUartSpeed(); }
  }
  ResponseCmndNumber(ConSettings.baud);
}

void CmndConSerial(void) {
  if (XdrvMailbox.data_len) {
    int config = ParseSerialConfig(XdrvMailbox.data);
    if (config < 0) {
      ResponseCmndError();
      return;
    }
    ConSettings.config = config;
    if (Con.on) { ConUartSpeed(); }
  }
  ResponseCmndChar(GetSerialConfig(ConSettings.config).c_str());
}

void CmndConFlow(void) {
  uint8_t was = ConSettings.flow;
  // by the payload, so that "ON" and "0x1" are checked like "1"
  if (XdrvMailbox.data_len && 1 == XdrvMailbox.payload && !ConFlowPinsFree() && !Con.flow) {
    ResponseCmndError();
    return;
  }
  ConCmndSmall(&ConSettings.flow, 1);
  if (was != ConSettings.flow) { TasmotaGlobal.restart_flag = 2; }  // the pins are set up at start
}

void CmndConResetMode(void) {
  // 0 off, 1 pull RUN low, 5 hold and then press the power button of a Raspberry Pi 5
  if (XdrvMailbox.data_len && (0 == XdrvMailbox.payload || 1 == XdrvMailbox.payload || 5 == XdrvMailbox.payload)) {
    ConSettings.reset = XdrvMailbox.payload;
  }
  ResponseCmndNumber(ConSettings.reset);
}

void CmndConReset(void) {
  // ConReset 1. Without the 1 it only says whether it could.
  const char *refused = ConResetRefused();
  if (refused) {
    ResponseCmndChar_P(refused);
    return;
  }
  if (1 != XdrvMailbox.payload) {
    ResponseCmndChar_P(PSTR("Ready, ConReset 1 resets the Pi"));
    return;
  }
  Con.resetting = true;
  if (pdPASS != xTaskCreate(ConResetTask, "conreset", 2048, (void*)(int)ConSettings.reset, CON_TASK_PRIORITY, nullptr)) {
    Con.resetting = false;
    ResponseCmndError();
    return;
  }
  Con.resets++;
  AddLog(LOG_LEVEL_INFO, PSTR("CON: Resetting the Pi"));
  ResponseCmndDone();
}

void CmndConBreak(void) {
  if (Con.tx < 0) {
    ResponseCmndError();
    return;
  }
  ConBreak(nullptr);
  ResponseCmndDone();
}

void ConResponseStatus(void) {
  ResponseAppend_P(PSTR("{\"Rx\":%u,\"Tx\":%u,\"Overruns\":%u,\"FrameErrors\":%u,\"Breaks\":%u,\"Flow\":%u,\"Buffer\":%u,\"StartMs\":%u,\"Resets\":%u,\"Refused\":%u,"
                        "\"Syslog\":{\"Lines\":%u,\"Waiting\":%u,\"Lost\":%u},\"Clients\":["),
                   Con.ring.head, Con.sent, Con.overrun, Con.frame, Con.brk, Con.flow, Con.ring.size, Con.start_ms, Con.resets, Con.server.rejected,
                   Con.syslog_lines, con_lines_waiting(&Con.ring, &Con.lines), Con.lines.lost);
  bool more = false;
  for (uint32_t i = 0; i < CON_CLIENTS; i++) {
    if (Con.server.c[i].fd < 0) { continue; }
    ResponseAppend_P(PSTR("%s\"%s\""), more ? "," : "", IPAddress(htonl(Con.server.c[i].ip)).toString().c_str());
    more = true;
  }
  ResponseAppend_P(PSTR("]}"));
}

void CmndConStatus(void) {
  if (!Con.on) {
    ResponseCmndError();
    return;
  }
  Response_P(PSTR("{\"%s\":"), XdrvMailbox.command);
  ConResponseStatus();
  ResponseJsonEnd();
}

#ifdef USE_WEBSERVER
const char HTTP_CON_STATUS[] PROGMEM =
  "{s}Console received{m}%u bytes{e}"
  "{s}Console clients{m}%d{e}"
  "{s}Console lines to syslog{m}%u{e}"
  "{s}Console errors{m}%u overruns, %u framing{e}";
#endif  // USE_WEBSERVER

/*********************************************************************************************\
 * Wi-Fi
\*********************************************************************************************/

void ConWifi(void) {
  bool connected = (WL_CONNECTED == WiFi.status()) && (WL_CONNECTED == Wifi.status) && WifiHasIP();
  if (connected) {
    // Tasmota notes the access point only when it had seen the connection down, so after a quick
    // move to a stronger one it would go back to the weak one at the next start.
    const uint8_t *bssid = WiFi.BSSID();
    if (bssid && memcmp(Settings->wifi_bssid, bssid, sizeof(Settings->wifi_bssid))) {
      memcpy(Settings->wifi_bssid, bssid, sizeof(Settings->wifi_bssid));
      Settings->wifi_channel = WiFi.channel();
    }
  }
  bool may = connected && !Wifi.scan_state &&
             Settings->flag3.use_wifi_rescan &&                             // SetOption57
             !strlen(SettingsText(SET_APBSSID1 + Settings->sta_active)) &&  // no access point was chosen by hand
             !Wifi.config_type && !TasmotaGlobal.restart_flag && !TasmotaGlobal.ota_state_flag;
  int rssi = may ? WiFi.RSSI() : 0;
  if (!con_roam(&Con.roam, may, rssi, TasmotaGlobal.uptime)) { return; }
  Con.roams++;
  AddLog(LOG_LEVEL_INFO, PSTR("CON: Wi-Fi at %d dBm, looking for a stronger access point"), rssi);
  // As WifiCheck() does it: 2 and the call belong together, because the call reads the present
  // access point and would crash without one. WifiCheck() does the rest later, and moves
  // for a gain of more than 10 dB.
  if (WL_CONNECTED == WiFi.status() && WiFi.BSSID()) {
    Wifi.scan_state = 2;
    WifiBeginAfterScan();
  }
}

/*********************************************************************************************\
 * Interface
\*********************************************************************************************/

bool Xdrv41(uint32_t function) {
  bool result = false;

  switch (function) {
    case FUNC_PRE_INIT:
      ConInit();
      break;
    case FUNC_RESET_SETTINGS:
      ConSettingsLoad(true);
      break;
    case FUNC_SAVE_SETTINGS:
      ConSettingsSave();
      break;
    case FUNC_COMMAND:
      result = DecodeCommand(kConCommands, ConCommand);
      break;
    case FUNC_ACTIVE:
      result = Con.on;
      break;
    case FUNC_EVERY_SECOND:
      ConWifi();
      break;
    case FUNC_MQTT_SUBSCRIBE:                  // at every connect, FUNC_MQTT_INIT is only the first
      Con.mqtt_ms = millis();                  // also with the UART closed: ConReset works then too
      break;
    default:
      if (!Con.on) { break; }
      switch (function) {
        case FUNC_LOOP:
        case FUNC_SLEEP_LOOP:
          ConLoop();
          break;
        case FUNC_JSON_APPEND:
          ResponseAppend_P(PSTR(",\"Console\":"));
          ConResponseStatus();
          break;
#ifdef USE_WEBSERVER
        case FUNC_WEB_SENSOR:
          WSContentSend_P(HTTP_CON_STATUS, Con.ring.head, con_server_clients(&Con.server), Con.syslog_lines, Con.overrun, Con.frame);
          break;
#endif  // USE_WEBSERVER
      }
  }
  return result;
}

#undef USE_TCP_BRIDGE                      // Tasmota's own bridge would take the same pins
#endif  // USE_CONSOLE_BRIDGE
