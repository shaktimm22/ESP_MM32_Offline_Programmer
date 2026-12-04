// Offline programmer for ESP8266: MM32 and Renesas RA2E1 over SWD, Fortior FU68xx over FICE, one
// firmware. The active chip family is a setting ("SET family mm32|fortior|renesas"); each family keeps its own
// stored image. The family back ends live in family_*.cpp.
// The PC UI talks to this over UART with a line protocol (see README.md):
// every reply starts with "@OK" / "@ERR", asynchronous events with "@EVT".
// The web UI (web.cpp) sends the same commands over HTTP and receives the same events.
#include <Arduino.h>
#include <LittleFS.h>
#include <StreamString.h>

#include "family.h"
#include "indicator.h"
#include "pins.h"
#include "storage.h"
#include "web.h"

#ifndef SERIAL_BAUD
#define SERIAL_BAUD 460800
#endif

using storage::cfg;
using storage::meta;
using storage::stats;

// ---------------------------------------------------------------- events

// Sends "@EVT <...>" to the UART and to the web UI's event queue.
void family::evt(const char *fmt, ...) {
  char buf[web::EVT_LEN];
  int n = snprintf(buf, sizeof(buf), "@EVT ");
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(buf + n, sizeof(buf) - n, fmt, ap);
  va_end(ap);
  Serial.println(buf);
  web::pushEvent(buf);
  if (!strncmp(buf + 5, "STATE ", 6) && strcmp(buf + 11, "idle")) ind::stage(buf + 11);
}

using family::evt;

// COUNT <total pass> <total fail> <slot> <slot pass> <slot fail>
static void evtCount() {
  uint8_t i = cfg.slot ? cfg.slot - 1 : 0;
  evt("COUNT %u %u %u %u %u", stats.pass, stats.fail, cfg.slot, cfg.slot ? stats.slotPass[i] : 0,
      cfg.slot ? stats.slotFail[i] : 0);
}

// SLOTS <selected> <used> <name>: the firmware library or the selection changed
static void evtSlots() { evt("SLOTS %u %u %s", cfg.slot, storage::slotsUsed(), meta.valid ? meta.name : "-"); }

static void onProgress(const char *stage, uint8_t pct) {
  static uint32_t lastMs = 0;
  if (pct == 100 || millis() - lastMs > 150) {
    lastMs = millis();
    evt("PROGRESS %s %u", stage, pct);
  }
  ind::progress(stage, pct);
  web::loop();  // keep the web UI responsive (status and progress only) while flashing
}

// ---------------------------------------------------------------- flashing

static bool s_busy = false;
static bool s_flashPending = false;  // FLASH received; runs from loop() once the reply is sent

// Auto-detect state (pollAuto below); runFlash() also updates it.
enum AutoState { AUTO_ARMED, AUTO_SETTLING, AUTO_WAIT_REMOVAL };
static AutoState s_auto = AUTO_ARMED;
static uint32_t s_autoTimer = 0;
static uint8_t s_autoHits = 0;

static void runFlash() {
  if (s_busy) return;
  s_busy = true;
  uint32_t t0 = millis();
  ind::stage("connect");

  family::Result r;
  File img;
  if (!meta.valid) {
    r.err = "No firmware selected - upload or select one first";
    r.counted = false;
  } else if (!(img = LittleFS.open(storage::imgPath(), "r"))) {
    r.err = "Cannot open stored image";
  } else {
    family::active().flash(img, onProgress, r);
  }
  if (img) img.close();

  uint32_t ms = millis() - t0;
  if (!r.err) {
    stats.pass++;
    stats.slotPass[cfg.slot - 1]++;
    storage::saveStats();
    evt("RESULT PASS %u %s %s", ms, r.chip, r.id);
    ind::result(true);
  } else {
    if (r.counted) {
      stats.fail++;
      if (cfg.slot) stats.slotFail[cfg.slot - 1]++;
      storage::saveStats();
    }
    evt("RESULT FAIL %d %s", r.counted ? 1 : 0, r.err);
    ind::result(false);
  }
  // Auto mode: a board that answered is done until it is removed, also when FLASH or SW1 started the flash.
  // Otherwise auto-detect flashes it again (an upload or SELECT re-arms it, and keil_flash.py sends FLASH
  // right after one).
  if (cfg.mode == storage::MODE_AUTO && r.counted) {
    s_auto = AUTO_WAIT_REMOVAL;
    s_autoHits = 0;
  }
  evtCount();
  evt("STATE idle");
  s_busy = false;
}

// ---------------------------------------------------------------- auto detect

static void pollAuto() {
  if (cfg.mode != storage::MODE_AUTO || s_busy) return;
  if (millis() - s_autoTimer < family::active().probeMs) return;
  bool present = family::active().probe();

  switch (s_auto) {
    case AUTO_ARMED:
      s_autoHits = present ? s_autoHits + 1 : 0;
      if (s_autoHits >= 2) {
        evt("TARGET present");
        ind::target(true);
        s_auto = AUTO_SETTLING;
        s_autoTimer = millis();
        return;
      }
      break;
    case AUTO_SETTLING:
      if (millis() - s_autoTimer < cfg.settleMs) return;
      runFlash();
      s_auto = AUTO_WAIT_REMOVAL;
      s_autoHits = 0;
      break;
    case AUTO_WAIT_REMOVAL:
      s_autoHits = present ? 0 : s_autoHits + 1;
      if (s_autoHits >= 3) {  // gone for 3 probes
        evt("TARGET absent");
        ind::target(false);
        s_auto = AUTO_ARMED;
        s_autoHits = 0;
      }
      break;
  }
  s_autoTimer = millis();
}

// ---------------------------------------------------------------- buttons

static void showReady() { ind::ready(meta.valid, cfg.mode == storage::MODE_AUTO, cfg.slot); }

// Debounced active-low push button; true once per press.
struct Button {
  int8_t pin;
  bool last = true;
  uint32_t changed = 0;
  explicit Button(int8_t p) : pin(p) {}
  bool pressed() {
    if (pin < 0) return false;
    bool now = digitalRead(pin);
    if (now == last || millis() - changed < 30) return false;
    changed = millis();
    last = now;
    return !now;
  }
};

static Button s_btnFlash(PIN_BUTTON);   // SW1
static Button s_btnMode(PIN_BUTTON2);   // SW2

// SW2: switch between button and auto mode (saved, like "SET mode ...").
static void toggleMode() {
  cfg.mode = cfg.mode == storage::MODE_AUTO ? storage::MODE_BUTTON : storage::MODE_AUTO;
  storage::saveConfig();
  s_auto = AUTO_ARMED;
  s_autoHits = 0;
  bool autoMode = cfg.mode == storage::MODE_AUTO;
  evt("MODE %s", autoMode ? "auto" : "button");
  ind::modeChanged(autoMode);
}

static void pollButtons() {
  if (s_btnFlash.pressed()) runFlash();
  if (s_btnMode.pressed() && !s_busy) toggleMode();
}

// ---------------------------------------------------------------- upload

static File s_up;
static uint32_t s_upSize = 0, s_upCrc = 0, s_upRecv = 0;
static storage::ImageMeta s_upMeta;
static uint8_t s_upSlot = 0;  // slot the upload goes to

static int hexNibble(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}

// Appends a chunk to the image being uploaded; nullptr on success.
static const char *uploadWrite(const uint8_t *data, size_t n) {
  if (!s_up) return "no upload in progress";
  if (s_upRecv + n > s_upSize) return "data beyond declared size";
  if (s_up.write(data, n) != n) return "filesystem write failed";
  s_upCrc = storage::crc32Update(s_upCrc, data, n);
  s_upRecv += n;
  ind::upload(s_upRecv, s_upSize);
  return nullptr;
}

static void uploadAbort() {
  if (s_up) s_up.close();
  LittleFS.remove(storage::IMG_TMP);
  showReady();
}

// ---------------------------------------------------------------- commands

static Print *s_out = &Serial;  // where replies go: the UART, or a web request's buffer

void family::reply(const char *cmd, const String &s) {
  s_out->printf("@OK %s%s%s\n", cmd, s.length() ? " " : "", s.c_str());
}
void family::replyErr(const char *cmd, const char *msg) { s_out->printf("@ERR %s %s\n", cmd, msg); }

using family::reply;
using family::replyErr;

String family::infoString() {
  String s;
  s += "fw=" FW_VERSION;
  s += " img=" + String(meta.valid);
  s += " size=" + String(meta.size);
  char buf[24];
  snprintf(buf, sizeof(buf), " crc=0x%08X", meta.crc);
  s += buf;
  s += " name=" + String(meta.name[0] ? meta.name : "-");
  s += " " + family::active().imageInfo();
  s += " pass=" + String(stats.pass) + " fail=" + String(stats.fail);
  s += " slots=" + String(storage::slotsUsed()) + " max=" + String(storage::SLOT_COUNT);
  uint8_t i = cfg.slot ? cfg.slot - 1 : 0;
  s += " spass=" + String(cfg.slot ? stats.slotPass[i] : 0) + " sfail=" + String(cfg.slot ? stats.slotFail[i] : 0);
  s += " free=" + String(storage::fsFree());
  s += " " + storage::configString();
  return s;
}

// sel= used= max= free= family=, then one "<n>:<size>:<crc>:<pass>:<fail>:<name>" per stored firmware
static String listString() {
  String s = "sel=" + String(cfg.slot) + " used=" + String(storage::slotsUsed()) +
             " max=" + String(storage::SLOT_COUNT) + " free=" + String(storage::fsFree()) +
             " family=" + storage::FAMILY_NAMES[cfg.family];
  for (uint8_t n = 1; n <= storage::SLOT_COUNT; n++) {
    const storage::ImageMeta &m = storage::slots[n - 1];
    if (!m.valid) continue;
    char buf[100];
    snprintf(buf, sizeof(buf), " %u:%u:0x%08X:%u:%u:%s", n, m.size, m.crc, stats.slotPass[n - 1],
             stats.slotFail[n - 1], m.name[0] ? m.name : "-");
    s += buf;
  }
  return s;
}

// "3" -> 3 when 1..SLOT_COUNT, else 0
static uint8_t parseSlot(const char *s) {
  char *end;
  unsigned long n = strtoul(s, &end, 10);
  return end != s && n >= 1 && n <= storage::SLOT_COUNT ? n : 0;
}

static void slotsChanged() {
  s_auto = AUTO_ARMED;
  s_autoHits = 0;
  if (!s_busy) showReady();
  evtSlots();
  evtCount();
}

static void handleLine(char *line) {
  char *args = strchr(line, ' ');
  if (args) *args++ = 0;
  else args = line + strlen(line);
  String cmd(line);
  cmd.toUpperCase();
  const char *c = cmd.c_str();

  if (cmd == "PING") {
    reply(c, "FLASHER " FW_VERSION);
  } else if (cmd == "INFO") {
    reply(c, family::infoString());
  } else if (cmd == "LIST") {
    reply(c, listString());
  } else if (cmd == "SELECT") {
    uint8_t n = parseSlot(args);
    if (!n || !storage::slots[n - 1].valid) return replyErr(c, "no firmware in that slot");
    storage::selectSlot(n);
    reply(c, family::infoString());
    slotsChanged();
    ind::slotSelected(n);
  } else if (cmd == "DELETE") {
    // DELETE <n> | all
    if (!strcasecmp(args, "all")) {
      for (uint8_t n = 1; n <= storage::SLOT_COUNT; n++)
        if (storage::slots[n - 1].valid) storage::deleteSlot(n);
    } else {
      uint8_t n = parseSlot(args);
      if (!n || !storage::slots[n - 1].valid) return replyErr(c, "no firmware in that slot");
      storage::deleteSlot(n);
    }
    reply(c, listString());
    slotsChanged();
  } else if (cmd == "RENAME") {
    // RENAME <n> <name>
    char *name = strchr(args, ' ');
    uint8_t n = parseSlot(args);
    if (!n || !name || !name[1]) return replyErr(c, "usage: RENAME slot name");
    if (!storage::renameSlot(n, name + 1)) return replyErr(c, "no firmware in that slot");
    reply(c, listString());
    evtSlots();
  } else if (cmd == "BEGIN") {
    // BEGIN [slot=<n>] <size> <crc32> <family fields...> <name...>
    //   mm32: <base> <target>     fortior: <option bytes, 8 hex>     renesas: <cf bytes> <df bytes>
    // Without slot=, the image replaces the slot with the same name, or takes the first free slot.
    uint8_t want = 0;
    if (!strncasecmp(args, "slot=", 5)) {
      want = parseSlot(args + 5);
      if (!want) return replyErr(c, "slot must be 1..7");
      args = strchr(args, ' ');
      if (!args) return replyErr(c, "usage: BEGIN [slot=n] size crc fields name");
      while (*args == ' ') args++;
    }
    char *save;
    char *tSize = strtok_r(args, " ", &save);
    char *tCrc = strtok_r(nullptr, " ", &save);
    char *fields = strtok_r(nullptr, "", &save);
    if (!tSize || !tCrc || !fields) return replyErr(c, "usage: BEGIN size crc fields name");
    s_upMeta = storage::ImageMeta();
    s_upSize = strtoul(tSize, nullptr, 0);
    s_upMeta.size = s_upSize;
    s_upMeta.crc = strtoul(tCrc, nullptr, 0);
    char *name = nullptr;
    if (const char *err = family::active().parseImage(fields, s_upMeta, &name)) return replyErr(c, err);
    strlcpy(s_upMeta.name, name ? name : "", sizeof(s_upMeta.name));
    storage::sanitizeName(s_upMeta.name);
    for (uint8_t n = 1; n <= storage::SLOT_COUNT && !want && s_upMeta.name[0]; n++)
      if (storage::slots[n - 1].valid && !strcmp(storage::slots[n - 1].name, s_upMeta.name)) want = n;
    for (uint8_t n = 1; n <= storage::SLOT_COUNT && !want; n++)
      if (!storage::slots[n - 1].valid) want = n;
    if (!want) return replyErr(c, "all 7 firmware slots are used - delete one first");
    const storage::ImageMeta &old = storage::slots[want - 1];
    if (s_upSize == 0 || s_upSize + 8192 > storage::fsFree() + (old.valid ? old.size : 0))
      return replyErr(c, "image too large for programmer storage");
    s_upSlot = want;
    if (s_up) s_up.close();
    s_up = LittleFS.open(storage::IMG_TMP, "w");
    if (!s_up) return replyErr(c, "cannot create file");
    s_upRecv = 0;
    s_upCrc = 0;
    reply(c, "slot=" + String(s_upSlot));
  } else if (cmd == "DATA") {
    // DATA <offset> <hex bytes>
    if (!s_up) return replyErr(c, "no upload in progress");
    char *hex = strchr(args, ' ');
    if (!hex) return replyErr(c, "usage: DATA offset hex");
    *hex++ = 0;
    uint32_t off = strtoul(args, nullptr, 0);
    if (off != s_upRecv) {
      char m[48];
      snprintf(m, sizeof(m), "expected offset %u", s_upRecv);
      return replyErr(c, m);
    }
    static uint8_t buf[300];
    size_t n = 0;
    for (; hex[0] && hex[1] && n < sizeof(buf); hex += 2) {
      int hi = hexNibble(hex[0]), lo = hexNibble(hex[1]);
      if (hi < 0 || lo < 0) return replyErr(c, "bad hex");
      buf[n++] = (hi << 4) | lo;
    }
    if (const char *err = uploadWrite(buf, n)) return replyErr(c, err);
    reply(c, String(s_upRecv));
  } else if (cmd == "END") {
    if (!s_up) return replyErr(c, "no upload in progress");
    s_up.close();
    if (s_upRecv != s_upSize || s_upCrc != s_upMeta.crc) {
      LittleFS.remove(storage::IMG_TMP);
      showReady();
      return replyErr(c, "size/CRC mismatch, upload discarded");
    }
    if (!storage::commitSlot(s_upSlot, s_upMeta)) {
      slotsChanged();
      return replyErr(c, "filesystem error, upload discarded");
    }
    reply(c, family::infoString());
    slotsChanged();
  } else if (cmd == "ABORT") {
    uploadAbort();
    reply(c);
  } else if (cmd == "FLASH") {
    reply(c);
    s_flashPending = true;
  } else if (cmd == "SET") {
    char *val = strchr(args, ' ');
    if (!val) return replyErr(c, "usage: SET key value");
    *val++ = 0;
    if (!strcasecmp(args, "slot")) return replyErr(c, "use SELECT <slot>");
    if (!strcasecmp(args, "family") && storage::slotsUsed() && strcasecmp(val, storage::FAMILY_NAMES[cfg.family])) {
      char m[120];
      snprintf(m, sizeof(m), "the programmer holds %u %s firmware(s) - delete them first (DELETE all)",
               storage::slotsUsed(), storage::FAMILY_NAMES[cfg.family]);
      return replyErr(c, m);
    }
    uint8_t oldFamily = cfg.family;
    if (!storage::setConfig(args, val)) return replyErr(c, "unknown key or value");
    storage::saveConfig();
    if (cfg.family != oldFamily) uploadAbort();  // an upload in progress was for the other family
    family::active().select();
    s_auto = AUTO_ARMED;
    s_autoHits = 0;
    if (!s_busy) showReady();
    reply(c, storage::configString());
    if (cfg.family != oldFamily) evt("FAMILY %s", storage::FAMILY_NAMES[cfg.family]);
  } else if (cmd == "RESETCNT") {
    // RESETCNT: totals and every slot. RESETCNT <n>: slot n only
    if (*args) {
      uint8_t n = parseSlot(args);
      if (!n) return replyErr(c, "slot must be 1..7");
      stats.slotPass[n - 1] = stats.slotFail[n - 1] = 0;
    } else {
      stats = storage::Stats();
    }
    storage::saveStats();
    reply(c);
    evtCount();
  } else if (!family::active().command(c, args)) {
    char m[48];
    snprintf(m, sizeof(m), "unknown command for %s", storage::FAMILY_NAMES[cfg.family]);
    replyErr(c, m);
  }
}

static void pollSerial() {
  static char line[700];
  static size_t len = 0;
  static bool overflow = false;
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == '\n' || ch == '\r') {
      if (overflow) replyErr("LINE", "too long");
      else if (len) {
        line[len] = 0;
        handleLine(line);
      }
      len = 0;
      overflow = false;
    } else if (len < sizeof(line) - 1) {
      line[len++] = ch;
    } else {
      overflow = true;
    }
  }
}

// Runs one protocol line for the web UI and returns its reply ("@OK ..." / "@ERR ...").
static String webCommand(const char *line) {
  static char buf[256];
  strlcpy(buf, line, sizeof(buf));
  StreamString out;
  s_out = &out;
  handleLine(buf);
  s_out = &Serial;
  out.trim();
  return out;
}

static bool webBusy() { return s_busy || s_flashPending; }

// ---------------------------------------------------------------- main

void setup() {
  ind::begin();
#if PIN_BUTTON >= 0
  pinMode(PIN_BUTTON, INPUT_PULLUP);
#endif
#if PIN_BUTTON2 >= 0
  pinMode(PIN_BUTTON2, INPUT_PULLUP);
#endif
#if PIN_NRST >= 0
  pinMode(PIN_NRST, INPUT);  // Renesas RES released; the target pulls it up
#endif

  Serial.setRxBufferSize(1024);
  Serial.begin(SERIAL_BAUD);
  Serial.println();

  if (!storage::begin()) {
    evt("ERROR filesystem mount failed");
    ind::fault();
  }
  family::active().select();

  web::begin({webCommand, webBusy, uploadWrite});

  evt("BOOT FLASHER " FW_VERSION " family=%s", storage::FAMILY_NAMES[cfg.family]);
  evtSlots();
  evtCount();
  showReady();
}

void loop() {
  pollSerial();
  web::loop();
  if (s_flashPending) {
    s_flashPending = false;
    runFlash();
  }
  pollButtons();
  pollAuto();
  ind::loop();
}
