#include "storage.h"

#include <LittleFS.h>

#include "mm32.h"

namespace storage {

ImageMeta meta;
ImageMeta slots[SLOT_COUNT];
Config cfg;
Stats stats;

static constexpr const char *CFG_PATH = "/config.txt";
static constexpr const char *STATS_PATH = "/stats.txt";
static constexpr const char *CHIPS_PATH = "/chips.txt";

static const char *const SLOT_PATHS[SLOT_COUNT] = {"/fw1.bin", "/fw2.bin", "/fw3.bin", "/fw4.bin",
                                                   "/fw5.bin", "/fw6.bin", "/fw7.bin"};
static const char *const SLOT_META[SLOT_COUNT] = {"/fw1.meta", "/fw2.meta", "/fw3.meta", "/fw4.meta",
                                                  "/fw5.meta", "/fw6.meta", "/fw7.meta"};
static_assert(sizeof(SLOT_PATHS) / sizeof(SLOT_PATHS[0]) == SLOT_COUNT, "one path per slot");

// Image files of firmware 2.x: one per family.
static const char *const LEGACY_IMG[FAMILY_COUNT] = {"/mm32.bin", "/fortior.bin", "/renesas.bin"};
static const char *const LEGACY_META[FAMILY_COUNT] = {"/mm32.meta", "/fortior.meta", "/renesas.meta"};

const char *slotPath(uint8_t n) { return SLOT_PATHS[n - 1]; }
const char *imgPath() { return cfg.slot ? slotPath(cfg.slot) : IMG_TMP; }

uint32_t crc32Update(uint32_t crc, const uint8_t *data, size_t len) {
  crc = ~crc;  // zlib-compatible (matches Python zlib.crc32)
  while (len--) {
    crc ^= *data++;
    for (int k = 0; k < 8; k++) crc = (crc >> 1) ^ (0xEDB88320 & (0 - (crc & 1)));
  }
  return ~crc;
}

bool parseOpt(const char *hex, uint8_t opt[4]) {
  if (strlen(hex) != 8) return false;
  for (int i = 0; i < 4; i++) {
    char b[3] = {hex[2 * i], hex[2 * i + 1], 0};
    char *end;
    opt[i] = strtoul(b, &end, 16);
    if (*end) return false;
  }
  return true;
}

String optString(const uint8_t opt[4]) {
  char buf[9];
  snprintf(buf, sizeof(buf), "%02X%02X%02X%02X", opt[0], opt[1], opt[2], opt[3]);
  return buf;
}

// Calls fn(key, value) for every "key=value" line of a file.
template <typename F>
static void readKv(const char *path, F fn) {
  File f = LittleFS.open(path, "r");
  if (!f) return;
  while (f.available()) {
    String line = f.readStringUntil('\n');
    line.trim();
    int eq = line.indexOf('=');
    if (eq <= 0) continue;
    fn(line.substring(0, eq), line.substring(eq + 1));
  }
}

static uint32_t parseNum(const String &s) { return strtoul(s.c_str(), nullptr, 0); }

static ImageMeta readMeta(const char *metaPath, const char *imgPath) {
  ImageMeta m;
  int family = -1;
  readKv(metaPath, [&](const String &k, const String &v) {
    if (k == "size") m.size = parseNum(v);
    else if (k == "crc") m.crc = parseNum(v);
    else if (k == "name") strlcpy(m.name, v.c_str(), sizeof(m.name));
    else if (k == "base") m.base = parseNum(v);
    else if (k == "target") strlcpy(m.target, v.c_str(), sizeof(m.target));
    else if (k == "opt") parseOpt(v.c_str(), m.opt);
    else if (k == "cf") m.cfSize = parseNum(v);
    else if (k == "df") m.dfSize = parseNum(v);
    else if (k == "family") {
      for (uint8_t i = 0; i < FAMILY_COUNT; i++)
        if (v == FAMILY_NAMES[i]) family = i;
    }
  });
  File f = LittleFS.open(imgPath, "r");
  m.valid = f && m.size > 0 && f.size() == m.size;
  if (family >= 0 && family != cfg.family) m.valid = false;  // written for another family
  if (cfg.family == FAMILY_RENESAS && m.cfSize + m.dfSize != m.size) m.valid = false;
  return m;
}

static void writeMeta(uint8_t n, const ImageMeta &m) {
  File f = LittleFS.open(SLOT_META[n - 1], "w");
  f.printf("family=%s\nsize=%u\ncrc=0x%08X\nname=%s\nbase=0x%08X\ntarget=%s\nopt=%s\ncf=%u\ndf=%u\n",
           FAMILY_NAMES[cfg.family], m.size, m.crc, m.name, m.base, m.target, optString(m.opt).c_str(), m.cfSize,
           m.dfSize);
}

static void loadSlots() {
  for (uint8_t n = 1; n <= SLOT_COUNT; n++) slots[n - 1] = readMeta(SLOT_META[n - 1], SLOT_PATHS[n - 1]);
  if (cfg.slot > SLOT_COUNT || (cfg.slot && !slots[cfg.slot - 1].valid)) cfg.slot = 0;
  for (uint8_t n = 1; n <= SLOT_COUNT && !cfg.slot; n++)
    if (slots[n - 1].valid) cfg.slot = n;
  meta = cfg.slot ? slots[cfg.slot - 1] : ImageMeta();
}

uint8_t slotsUsed() {
  uint8_t used = 0;
  for (const ImageMeta &m : slots) used += m.valid;
  return used;
}

void sanitizeName(char *name) {
  for (char *p = name; *p; p++)
    if (*p == ' ' || *p == ':' || *p == '\t') *p = '_';
}

bool selectSlot(uint8_t n) {
  if (n > SLOT_COUNT || (n && !slots[n - 1].valid)) return false;
  cfg.slot = n;
  meta = n ? slots[n - 1] : ImageMeta();
  saveConfig();
  return true;
}

void deleteSlot(uint8_t n) {
  if (n < 1 || n > SLOT_COUNT) return;
  LittleFS.remove(SLOT_PATHS[n - 1]);
  LittleFS.remove(SLOT_META[n - 1]);
  slots[n - 1] = ImageMeta();
  stats.slotPass[n - 1] = stats.slotFail[n - 1] = 0;
  saveStats();
  if (cfg.slot == n) {
    uint8_t next = 0;
    for (uint8_t i = 1; i <= SLOT_COUNT && !next; i++)
      if (slots[i - 1].valid) next = i;
    selectSlot(next);
  }
}

bool renameSlot(uint8_t n, const char *name) {
  if (n < 1 || n > SLOT_COUNT || !slots[n - 1].valid || !*name) return false;
  strlcpy(slots[n - 1].name, name, sizeof(slots[n - 1].name));
  sanitizeName(slots[n - 1].name);
  writeMeta(n, slots[n - 1]);
  if (cfg.slot == n) strlcpy(meta.name, slots[n - 1].name, sizeof(meta.name));
  return true;
}

bool commitSlot(uint8_t n, const ImageMeta &m) {
  if (n < 1 || n > SLOT_COUNT) return false;
  const ImageMeta &old = slots[n - 1];
  bool same = old.valid && old.crc == m.crc && old.size == m.size;
  LittleFS.remove(SLOT_PATHS[n - 1]);
  if (!LittleFS.rename(IMG_TMP, SLOT_PATHS[n - 1])) {
    LittleFS.remove(SLOT_META[n - 1]);
    slots[n - 1] = ImageMeta();
    if (cfg.slot == n) deleteSlot(n);
    return false;
  }
  slots[n - 1] = m;
  slots[n - 1].valid = true;
  writeMeta(n, slots[n - 1]);
  if (!same) {
    stats.slotPass[n - 1] = stats.slotFail[n - 1] = 0;
    saveStats();
  }
  selectSlot(n);
  return true;
}

bool setConfig(const char *key, const char *value) {
  String k(key);
  uint32_t n = strtoul(value, nullptr, 0);
  if (k == "family") {
    for (uint8_t i = 0; i < FAMILY_COUNT; i++) {
      if (strcasecmp(value, FAMILY_NAMES[i]) == 0) {
        cfg.family = i;
        return true;
      }
    }
    return false;
  }
  if (k == "slot") cfg.slot = n;  // from the saved config; SELECT checks the slot
  else if (k == "mode") cfg.mode = (strcmp(value, "auto") == 0 || n == 1) ? MODE_AUTO : MODE_BUTTON;
  else if (k == "verify") cfg.verify = n != 0;
  else if (k == "run") cfg.run = n != 0;
  else if (k == "settle") cfg.settleMs = n;
  else if (k == "erase")
    cfg.erase = (strcmp(value, "pages") == 0 || strcmp(value, "blocks") == 0 || n == 1) ? ERASE_PAGES : ERASE_CHIP;
  else if (k == "protect") cfg.protect = n != 0;
  else if (k == "swdelay") cfg.swdDelay = n;
  else if (k == "speed") cfg.speed = constrain(n, 50, 1000);
  else if (k == "reset") cfg.reset = n != 0;
  else return false;
  return true;
}

String configString() {
  String s;
  s += "family=";
  s += FAMILY_NAMES[cfg.family];
  s += " mode=";
  s += cfg.mode == MODE_AUTO ? "auto" : "button";
  s += " slot=" + String(cfg.slot);
  s += " verify=" + String(cfg.verify);
  s += " run=" + String(cfg.run);
  s += " settle=" + String(cfg.settleMs);
  s += " erase=";
  s += cfg.erase == ERASE_CHIP ? "chip" : cfg.family == FAMILY_RENESAS ? "blocks" : "pages";
  s += " protect=" + String(cfg.protect);
  s += " swdelay=" + String(cfg.swdDelay);
  s += " speed=" + String(cfg.speed);
  s += " reset=" + String(cfg.reset);
  return s;
}

static void loadConfig() {
  cfg = Config();
  readKv(CFG_PATH, [](const String &k, const String &v) { setConfig(k.c_str(), v.c_str()); });
}

static void loadStats() {
  stats = Stats();
  readKv(STATS_PATH, [](const String &k, const String &v) {
    if (k == "pass") stats.pass = parseNum(v);
    else if (k == "fail") stats.fail = parseNum(v);
    else if (k.length() == 2 && (k[0] == 'p' || k[0] == 'f') && k[1] >= '1' && k[1] < '1' + SLOT_COUNT)
      (k[0] == 'p' ? stats.slotPass : stats.slotFail)[k[1] - '1'] = parseNum(v);
  });
}

// chips.txt lines: 0xDEVID=NAME,FLASH_KB,PAGE_SIZE
static void loadChips() {
  mm32::clearCustomChips();
  readKv(CHIPS_PATH, [](const String &k, const String &v) {
    mm32::Chip c{};
    c.devId = parseNum(k);
    int c1 = v.indexOf(','), c2 = v.indexOf(',', c1 + 1);
    if (c1 <= 0) return;
    strlcpy(c.name, v.substring(0, c1).c_str(), sizeof(c.name));
    c.flashKB = parseNum(v.substring(c1 + 1, c2 > 0 ? c2 : v.length()));
    c.pageSize = c2 > 0 ? parseNum(v.substring(c2 + 1)) : 1024;
    if (c.devId && c.flashKB) mm32::addChip(c);
  });
}

// Firmware 1.x kept a single image in /fw.bin + /fw.meta (a Fortior image's metadata has option
// bytes); firmware 2.x one image per family in /<family>.bin + /<family>.meta. The active family's
// image becomes slot 1. Images of the other families are removed: the library holds one family.
static void migrateOldImages() {
  if (LittleFS.exists("/fw.bin")) {
    bool fortior = false;
    readKv("/fw.meta", [&](const String &k, const String &) { fortior |= k == "opt"; });
    uint8_t fam = fortior ? FAMILY_FORTIOR : FAMILY_MM32;
    LittleFS.remove(LEGACY_IMG[fam]);
    LittleFS.remove(LEGACY_META[fam]);
    LittleFS.rename("/fw.bin", LEGACY_IMG[fam]);
    LittleFS.rename("/fw.meta", LEGACY_META[fam]);
    cfg.family = fam;
  }
  bool any = false;
  for (uint8_t f = 0; f < FAMILY_COUNT; f++) any |= LittleFS.exists(LEGACY_IMG[f]) || LittleFS.exists(LEGACY_META[f]);
  if (!any) return;
  if (!LittleFS.exists(SLOT_PATHS[0]) && LittleFS.exists(LEGACY_IMG[cfg.family])) {
    LittleFS.rename(LEGACY_IMG[cfg.family], SLOT_PATHS[0]);
    LittleFS.rename(LEGACY_META[cfg.family], SLOT_META[0]);
    cfg.slot = 1;
  }
  for (uint8_t f = 0; f < FAMILY_COUNT; f++) {
    LittleFS.remove(LEGACY_IMG[f]);
    LittleFS.remove(LEGACY_META[f]);
  }
  saveConfig();
}

bool begin() {
  if (!LittleFS.begin()) {
    LittleFS.format();
    if (!LittleFS.begin()) return false;
  }
  loadConfig();
  migrateOldImages();
  loadStats();
  loadChips();
  loadSlots();
  return true;
}

void saveMeta() {
  if (!cfg.slot) return;
  slots[cfg.slot - 1] = meta;
  writeMeta(cfg.slot, meta);
}

void saveConfig() {
  File f = LittleFS.open(CFG_PATH, "w");
  String s = configString();
  s.replace(' ', '\n');
  f.println(s);
}

void saveStats() {
  File f = LittleFS.open(STATS_PATH, "w");
  f.printf("pass=%u\nfail=%u\n", stats.pass, stats.fail);
  for (uint8_t i = 0; i < SLOT_COUNT; i++)
    f.printf("p%u=%u\nf%u=%u\n", i + 1, stats.slotPass[i], i + 1, stats.slotFail[i]);
}

void saveChips() {
  File f = LittleFS.open(CHIPS_PATH, "w");
  for (size_t i = 0; i < mm32::chipCount(); i++) {
    if (!mm32::isPersisted(i)) continue;
    const mm32::Chip &c = mm32::chipAt(i);
    f.printf("0x%08X=%s,%u,%u\n", c.devId, c.name, c.flashKB, c.pageSize);
  }
}

uint32_t fsFree() {
  FSInfo info;
  LittleFS.info(info);
  return info.totalBytes - info.usedBytes;
}

}  // namespace storage
