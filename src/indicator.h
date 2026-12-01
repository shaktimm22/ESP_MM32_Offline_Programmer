#pragma once
// Status display: the 7 WS2812B LEDs of the MultiFlasher board (see pins.h). main.cpp reports what happens; this decides how it looks.
//
// WS2812B patterns:
//   boot                      rainbow sweep
//   ready, button mode        all blue, breathing slowly; the selected slot's LED steady white
//   ready, auto mode          one cyan dot running round (waiting for a board); slot LED white
//   no firmware selected      all amber, blinking
//   firmware slot selected    only the slot's LED (1 = U1 ... 7 = U6, round the board), white, 1.5 s
//   board detected (auto)     all yellow
//   flashing                  bar that fills with the stage's progress, over a dim background:
//                             connect = white, erase = orange, program = blue, verify = purple, protect = magenta
//   image upload from PC/web  white bar
//   PASS                      all green (until the next flash, or the board is removed in auto mode)
//   FAIL                      all red, blinks 3 times, then stays red
//   mode switched with SW2    blue (button mode) or cyan (auto mode) flash
//   filesystem error          all magenta
#include <Arduino.h>

namespace ind {

void begin();
void loop();  // animations; call from loop()

void ready(bool imageStored, bool autoMode, uint8_t slot);  // back to the idle pattern
void slotSelected(uint8_t slot);              // firmware slot 1..7 selected from the PC / web UI
void stage(const char *name);                 // a flashing stage started (connect, erase, program, ...)
void progress(const char *stage, uint8_t pct);
void result(bool pass);
void target(bool present);                    // auto mode: board detected / removed
void upload(uint32_t done, uint32_t total);   // image upload in progress
void modeChanged(bool autoMode);
void fault();                                 // filesystem error

}  // namespace ind
