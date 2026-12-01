#pragma once
// LittleFS-backed persistence: a library of up to SLOT_COUNT firmware images (+ metadata), all for the
// active chip family, settings, counters (total and per slot), custom MM32 chips.
//
// Slot n (1..SLOT_COUNT) is /fw<n>.bin + /fw<n>.meta. cfg.slot is the selected one (0 = none); meta is
// a copy of its metadata. The family can only change while the library is empty.
#include <Arduino.h>

namespace storage {

// Chip families; the order matches family::all() and the names used by "SET family".
enum Family : uint8_t { FAMILY_MM32 = 0, FAMILY_FORTIOR = 1, FAMILY_RENESAS = 2, FAMILY_COUNT };
static constexpr const char *FAMILY_NAMES[FAMILY_COUNT] = {"mm32", "fortior", "renesas"};

static constexpr const char *IMG_TMP = "/upload.tmp";
static constexpr uint8_t SLOT_COUNT = 7;  // one status LED per slot

struct ImageMeta {
  bool valid = false;
  uint32_t size = 0;
  uint32_t crc = 0;  // CRC-32 (zlib) of the uploaded file
  char name[48] = "";
  // MM32
  uint32_t base = 0x08000000;
  char target[20] = "ANY";  // chip name the image is meant for, or ANY
  // Fortior: option bytes at 0x3FFC..0x3FFF (LVR, WDT, ...)
  uint8_t opt[4] = {0x00, 0xF0, 0x00, 0xFF};
  // Renesas: the file is <cfSize> code flash bytes from 0x0, then <dfSize> data flash bytes
  uint32_t cfSize = 0;
  uint32_t dfSize = 0;
};

enum Mode : uint8_t { MODE_BUTTON = 0, MODE_AUTO = 1 };
// ERASE_PAGES = only what the image covers ("pages" for MM32, "blocks" for Renesas).
enum Erase : uint8_t { ERASE_CHIP = 0, ERASE_PAGES = 1 };

struct Config {
  uint8_t family = FAMILY_MM32;
  uint8_t mode = MODE_BUTTON;
  uint8_t slot = 0;         // selected firmware slot, 1..SLOT_COUNT, 0 = none
  bool verify = true;
  bool run = true;          // reset target and run after programming
  uint32_t settleMs = 500;  // auto mode: wait after target detected
  // MM32 + Renesas (SWD)
  uint8_t erase = ERASE_CHIP;
  uint32_t swdDelay = 4;  // 0 is too fast for some boards; attach/probe slow down further if needed
  // MM32
  bool protect = false;   // enable read-out protection after programming
  // Renesas
  bool reset = true;      // use the RES line (connect under reset, reset to run)
  // Fortior
  uint16_t speed = 100;  // FICE timing scale in %, 100 = Fortior emulator timing
};

struct Stats {
  uint32_t pass = 0;  // totals, kept when slots are deleted or replaced
  uint32_t fail = 0;
  uint32_t slotPass[SLOT_COUNT] = {};
  uint32_t slotFail[SLOT_COUNT] = {};
};

extern ImageMeta meta;                // the selected slot's image (valid = false when none)
extern ImageMeta slots[SLOT_COUNT];   // every slot; slots[n - 1].valid = slot n holds an image
extern Config cfg;
extern Stats stats;

bool begin();
void saveMeta();  // writes meta back to the selected slot
void saveConfig();
void saveStats();
void saveChips();
uint32_t fsFree();
const char *imgPath();          // image file of the selected slot
const char *slotPath(uint8_t n);  // image file of slot n (1..SLOT_COUNT)

uint8_t slotsUsed();
bool selectSlot(uint8_t n);        // n must hold an image (or 0 = none); saves the choice
void deleteSlot(uint8_t n);        // removes the image and its counters; selects another slot if needed
bool renameSlot(uint8_t n, const char *name);
// Moves the uploaded IMG_TMP into slot n with metadata m and selects it. The slot's counters restart
// unless the image is the same (same CRC and size).
bool commitSlot(uint8_t n, const ImageMeta &m);
void sanitizeName(char *name);     // spaces and ':' -> '_' (names are single tokens in the protocol)

// key/value config setter used by the SET command; returns false on unknown key or value
bool setConfig(const char *key, const char *value);
String configString();

bool parseOpt(const char *hex, uint8_t opt[4]);  // "00F000FF" -> bytes
String optString(const uint8_t opt[4]);

uint32_t crc32Update(uint32_t crc, const uint8_t *data, size_t len);

}  // namespace storage
