#include "indicator.h"

#include "pins.h"

#include <Adafruit_NeoPixel.h>

namespace ind {
namespace {

enum Show : uint8_t { SH_BOOT, SH_IDLE, SH_TARGET, SH_BUSY, SH_UPLOAD, SH_PASS, SH_FAIL, SH_MODE, SH_SLOT, SH_FAULT };

Show s_show = SH_BOOT;
uint32_t s_since = 0;  // millis() when s_show was entered
bool s_image = false;
bool s_auto = false;
uint8_t s_slot = 0;  // selected firmware slot, 1..7; its LED is the white marker in the idle patterns

void enter(Show s) {
  s_show = s;
  s_since = millis();
}

// ---------------------------------------------------------------- WS2812B

struct Rgb {
  uint8_t r, g, b;
};

constexpr Rgb WHITE = {200, 200, 200};
constexpr Rgb ORANGE = {255, 80, 0};
constexpr Rgb BLUE = {0, 50, 255};
constexpr Rgb PURPLE = {150, 0, 255};
constexpr Rgb MAGENTA = {255, 0, 150};
constexpr Rgb GREEN = {0, 255, 0};
constexpr Rgb RED = {255, 0, 0};
constexpr Rgb YELLOW = {255, 170, 0};
constexpr Rgb AMBER = {255, 110, 0};
constexpr Rgb CYAN = {0, 190, 255};

Rgb s_stageColor = WHITE;
int s_lastBar = -1;  // last progress bar drawn, in 1/16 LED steps

// The chain on the board is U1 U2 U3 U4 (top row, left to right), then U8 U7 U6 (bottom row,
// right to left), so LED 0..6 runs round the board and the progress bar follows it.
Adafruit_NeoPixel strip(NEOPIXEL_COUNT, PIN_NEOPIXEL, NEO_GRB + NEO_KHZ800);

// level 0..255 = share of NEOPIXEL_BRIGHTNESS
void px(uint16_t i, Rgb c, uint8_t level) {
  uint16_t k = (uint16_t)level * NEOPIXEL_BRIGHTNESS / 255;
  strip.setPixelColor(i, c.r * k / 255, c.g * k / 255, c.b * k / 255);
}

void fill(Rgb c, uint8_t level) {
  for (uint16_t i = 0; i < NEOPIXEL_COUNT; i++) px(i, c, level);
}

void show() { strip.show(); }  // ~30 us per LED with interrupts off

Rgb wheel(uint8_t pos) {
  if (pos < 85) return {(uint8_t)(255 - pos * 3), (uint8_t)(pos * 3), 0};
  if (pos < 170) {
    pos -= 85;
    return {0, (uint8_t)(255 - pos * 3), (uint8_t)(pos * 3)};
  }
  pos -= 170;
  return {(uint8_t)(pos * 3), 0, (uint8_t)(255 - pos * 3)};
}

void drawBar(uint8_t pct) {
  constexpr uint8_t BG = 30;  // dim background so the stage colour shows from the start
  int total = (int)pct * NEOPIXEL_COUNT * 255 / 100;
  if (total >> 4 == s_lastBar) return;
  s_lastBar = total >> 4;
  for (int i = 0; i < NEOPIXEL_COUNT; i++) {
    int lvl = constrain(total - i * 255, 0, 255);
    px(i, s_stageColor, lvl > BG ? lvl : BG);
  }
  show();
}

uint8_t breathe(uint32_t periodMs, uint8_t lo, uint8_t hi) {
  uint32_t t = millis() % periodMs;
  uint32_t tri = t < periodMs / 2 ? t : periodMs - t;  // 0 .. period/2 .. 0
  uint8_t lin = lo + (uint32_t)(hi - lo) * tri * 2 / periodMs;
  return Adafruit_NeoPixel::gamma8(lin);
}

// Draws the current animated pattern; returns quickly when nothing moves.
void animate() {
  uint32_t t = millis() - s_since;
  switch (s_show) {
    case SH_BOOT:
      if (t > 1200) {
        ready(s_image, s_auto, s_slot);
        return;
      }
      for (uint16_t i = 0; i < NEOPIXEL_COUNT; i++) px(i, wheel(t / 5 + i * 256 / NEOPIXEL_COUNT), 255);
      break;
    case SH_IDLE:
      if (!s_image) {
        fill(AMBER, (millis() / 500) & 1 ? 200 : 15);
      } else if (s_auto) {
        uint16_t head = (millis() / 140) % NEOPIXEL_COUNT;
        for (uint16_t i = 0; i < NEOPIXEL_COUNT; i++) {
          uint16_t behind = (head + NEOPIXEL_COUNT - i) % NEOPIXEL_COUNT;
          px(i, CYAN, behind == 0 ? 255 : behind == 1 ? 70 : behind == 2 ? 20 : 4);
        }
      } else {
        fill(BLUE, breathe(3000, 30, 220));
      }
      if (s_image && s_slot >= 1 && s_slot <= NEOPIXEL_COUNT) px(s_slot - 1, WHITE, 255);
      break;
    case SH_FAIL: {  // 3 blinks, then steady red
      static uint32_t drawnFor = 0;
      bool steady = t >= 1500;
      if (steady && drawnFor == s_since) return;
      drawnFor = steady ? s_since : 0;
      fill(RED, steady || !((t / 250) & 1) ? 255 : 0);
      break;
    }
    case SH_MODE:
      if (t > 800) ready(s_image, s_auto, s_slot);
      return;
    case SH_SLOT:
      if (t > 1500) ready(s_image, s_auto, s_slot);
      return;
    case SH_UPLOAD:
      if (t > 3000) ready(s_image, s_auto, s_slot);  // no data for a while: aborted
      return;
    default:
      return;  // static patterns
  }
  show();
}

}  // namespace

// ---------------------------------------------------------------- API

void begin() {
  strip.begin();
  strip.clear();
  strip.show();
  enter(SH_BOOT);
}

void loop() {
  static uint32_t last = 0;
  if (millis() - last < 20) return;  // 50 frames/s at most
  last = millis();
  animate();
}

void ready(bool imageStored, bool autoMode, uint8_t slot) {
  s_image = imageStored;
  s_auto = autoMode;
  s_slot = slot;
  if (s_show == SH_FAULT) return;                               // needs a restart
  if (s_show == SH_BOOT && millis() - s_since <= 1200) return;  // the boot sweep finishes first
  enter(SH_IDLE);
}

void stage(const char *name) {
  enter(SH_BUSY);
  if (!strcmp(name, "connect")) s_stageColor = WHITE;
  else if (!strcmp(name, "erase")) s_stageColor = ORANGE;
  else if (!strcmp(name, "program")) s_stageColor = BLUE;
  else if (!strcmp(name, "verify")) s_stageColor = PURPLE;
  else s_stageColor = MAGENTA;  // protect, or anything new
  s_lastBar = -1;
  drawBar(0);
}

void progress(const char *stageName, uint8_t pct) {
  if (s_show != SH_BUSY) stage(stageName);
  drawBar(pct);
}

void result(bool pass) {
  enter(pass ? SH_PASS : SH_FAIL);
  fill(pass ? GREEN : RED, 255);
  show();
}

void target(bool present) {
  if (present) {
    enter(SH_TARGET);
    fill(YELLOW, 255);
    show();
  } else {
    ready(s_image, s_auto, s_slot);
  }
}

void upload(uint32_t done, uint32_t total) {
  if (s_show != SH_UPLOAD) {
    s_stageColor = WHITE;
    s_lastBar = -1;
  }
  enter(SH_UPLOAD);  // also restarts the "no data" timeout
  drawBar(total ? (uint64_t)done * 100 / total : 0);
}

void modeChanged(bool autoMode) {
  s_auto = autoMode;
  enter(SH_MODE);
  fill(autoMode ? CYAN : BLUE, 255);
  show();
}

void slotSelected(uint8_t slot) {
  s_slot = slot;
  if (s_show == SH_FAULT || s_show == SH_BUSY) return;
  enter(SH_SLOT);
  strip.clear();
  if (slot >= 1 && slot <= NEOPIXEL_COUNT) px(slot - 1, WHITE, 255);
  show();
}

void fault() {
  enter(SH_FAULT);
  fill(MAGENTA, 255);
  show();
}

}  // namespace ind
