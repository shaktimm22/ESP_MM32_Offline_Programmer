#pragma once
// Hardware pin map of the MultiFlasher PCB (docs/hardware/Schematic_MultiFlasher): ESP-12 module,
// 7 WS2812B status LEDs, SW1 / SW2 push buttons, target header prg/H2 = VDD, GND, CLK, DATA, NRST.
//
// All families use the same two target lines, so one fixture connector serves them all:
//   MM32 (SWD):     VCC, GND, SWCLK, SWDIO (no NRST)
//   Fortior (FICE): VDD5, GND, FICEK (RSTN), FICED (P1.2). The FU68xx I/O runs at VDD5 (5 V while
//                   programming), so put a level shifter (e.g. TXS0102) between the ESP8266 and the target.
//   Renesas (SWD):  VCC, GND, SWCLK (P300), SWDIO (P108), plus RES (optional, recommended).
// Only GPIO0..15 can be used for the target lines (GPIO16 is not on the fast GPIO registers).
// A pin set to -1 is not fitted.

// GPIO0 (IO0, 10k pull-up), GPIO2 (10k pull-up) and GPIO15 (10k pull-down) are the boot straps.
#ifndef PIN_SWCLK
#define PIN_SWCLK 5      // GPIO5  -> header CLK  (SWCLK / FICEK)
#endif
#ifndef PIN_SWDIO
#define PIN_SWDIO 4      // GPIO4 <-> header DATA (SWDIO / FICED)
#endif
#ifndef PIN_NRST
#define PIN_NRST 2       // GPIO2  -> header NRST (Renesas RES, open drain; 10k pull-up on the board)
#endif
#ifndef PIN_BUTTON
#define PIN_BUTTON 12    // GPIO12 = SW1 (KEY1): start flashing. Active low, 10k pull-up
#endif
#ifndef PIN_BUTTON2
#define PIN_BUTTON2 13   // GPIO13 = SW2 (KEY2): switch button / auto mode. Active low, 10k pull-up
#endif
#ifndef PIN_NEOPIXEL
#define PIN_NEOPIXEL 14  // GPIO14 = LED -> 100R -> DIN of the WS2812B chain U1..U4, U8, U7, U6
#endif

#ifndef PIN_FICEK
#define PIN_FICEK PIN_SWCLK
#endif
#ifndef PIN_FICED
#define PIN_FICED PIN_SWDIO
#endif

// Status LEDs (WS2812B) on PIN_NEOPIXEL
#ifndef NEOPIXEL_COUNT
#define NEOPIXEL_COUNT 7
#endif
#ifndef NEOPIXEL_BRIGHTNESS
#define NEOPIXEL_BRIGHTNESS 60  // 0..255. The LEDs run from the battery: 7 x full white is ~400 mA
#endif

#define FW_VERSION "3.0.0"
