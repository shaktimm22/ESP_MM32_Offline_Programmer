# Offline Programmer (ESP8266)

A standalone production programmer built on an ESP8266 (the MultiFlasher PCB). One firmware programs three chip families, and you choose which one from the PC or web UI:

| Family | Chips | Interface | Details |
|---|---|---|---|
| **MM32** | MindMotion Cortex-M0: MM32F0010, F0020, F0140, SPIN160C … | SWD (bit-banged) | [docs/mm32/README.md](docs/mm32/README.md) |
| **Fortior** | Fortior FU68xx 8051 BLDC MCUs, 16 KB flash: FU6832, FU6862 … | FICE (reverse-engineered) | [docs/fortior/README.md](docs/fortior/README.md) |
| **Renesas** | Renesas RA2E1 Cortex-M23: R7FA2E1A9 / A7 / A5 (128 / 64 / 32 KB) | SWD (bit-banged), + RES | [docs/renesas/README.md](docs/renesas/README.md) |

- Up to **7 firmware images** are stored in the ESP8266's flash (LittleFS), so no PC or Keil is needed while programming. All of them are for the active chip family. Pick the one to program from the PC or the phone; the choice survives power-off (see [Stored firmware](#stored-firmware-library)).
- Programming starts on a **button press** or **automatically when a target is connected**.
- A Python UI (USB) or the built-in web page (Wi-Fi) selects the family, uploads the `.hex` / `.srec`, changes the settings and shows **PASS / FAIL / TOTAL**.

```
 PC (tools/flasher_ui.py) ──USB/UART 460800──> ESP8266 ──SWD / FICE──> MM32 / FU68xx / RA2E1 target
 Phone / laptop browser ──────Wi-Fi AP + HTTP─────────┘
```

## 1. Hardware

The firmware is for the **MultiFlasher PCB** ([schematic](docs/hardware/Schematic_MultiFlasher_2026-12-01.pdf), [pinouts and wiring diagrams](docs/hardware/README.md)): an ESP-12 module, 7 WS2812B status LEDs, two buttons, a TP4056 Li-ion charger and the target header.

All families use the same two target lines, so one fixture connector serves them all. Renesas can also use NRST:

| Header pin (prg / H2) | ESP-12 GPIO | MM32 | Fortior FU68xx | Renesas RA2E1 |
|---|---|---|---|---|
| CLK | 5 | **SWCLK** (F0010/F0020: PA15) | **FICEK** (RSTN pin) | **SWCLK** (P300) |
| DATA | 4 | **SWDIO** (F0010/F0020: PA14) | **FICED** (P1.2) | **SWDIO** (P108) |
| NRST | 2 | – | – | **RES** (optional, recommended; open drain) |
| GND | – | **GND** (required) | **GND** (required, close to the FICE pins) | **VSS** (required) |
| VDD | – | VDD, only if the programmer powers the target (J3 picks V_BAT through D1, or 3V3) | – (the FU68xx needs 5 V VDD5 to program) | VCC, only if the programmer powers the target |

On the board:

| Part | GPIO | Use |
|---|---|---|
| SW1 (KEY1) | 12 | **Start flashing** (button mode, or flash now in auto mode) |
| SW2 (KEY2) | 13 | **Switch start mode** between *button press* and *auto-detect board*. Saved, and the PC / web UI follow it (`@EVT MODE`) |
| U1–U4, U8, U7, U6 | 14 | 7 × WS2812B status LEDs, in that chain order (see below) |
| J1 / H1 | 0, 1, 3 | IO0, TX, RX: serial link to the PC and ESP8266 programming (see section 2) |

Status LEDs (LED 1 = U1, then round the board: U2, U3, U4, U8, U7, U6 = LED 7):

| Pattern | Meaning |
|---|---|
| Rainbow sweep | Starting up |
| Blue, breathing, one LED steady white | Ready, button mode: press SW1. The white LED is the selected firmware slot |
| One cyan dot running round, one LED white | Ready, auto mode: waiting for a board. The white LED is the selected slot |
| Only one LED white (1.5 s) | A firmware slot was selected from the PC or web UI |
| Amber, blinking | No firmware stored or selected |
| Yellow | Board detected (auto mode), flashing starts after the settle time |
| Bar filling up | Flashing. White = connect, orange = erase, blue = program, purple = verify, magenta = read-protect |
| White bar | Firmware image being uploaded from the PC or web UI |
| Green | **PASS**. Stays until the next flash, or until the board is removed in auto mode |
| Red, 3 blinks then steady | **FAIL** |
| Blue / cyan flash | SW2 switched to button / auto mode |
| Magenta | Filesystem error: the programmer needs to be re-flashed |

The LEDs run from the battery, so they are dimmed. Change the brightness with `-D NEOPIXEL_BRIGHTNESS=<0..255>` (default 60) and the patterns in [src/indicator.cpp](src/indicator.cpp).

To change the pins, edit [src/pins.h](src/pins.h), or override them with `-D PIN_xxx=` in `platformio.ini`. Set a pin to `-1` when it is not fitted, for example `PIN_NRST` (the Renesas RES line).

**Voltage:** the ESP8266 pins are 3.3 V only.
- **MM32** parts run from 2.0 V to 5.5 V. A 5 V board needs either power from the programmer's 3.3 V while programming, or a level shifter.
- **FU68xx** I/O runs at VDD5, which must be **5–5.5 V while the flash is written**. A **bidirectional level shifter is required**, for example a **TXS0102** (two channels, auto-direction): 3.3 V on the ESP8266 side, the target's VDD on the other.
- **RA2E1:** a 3.3 V board connects directly; a 5 V board needs a level shifter on SWCLK/SWDIO. RES needs none (it is only pulled low).
- A TXS0102 powered from the target's VDD works for all families, so a fixture can keep it permanently.

Keep the wires short (under 15 cm) and run a GND wire next to them. With long pogo-pin fixtures, raise **SWD clock delay** (MM32, Renesas) or **FICE timing** (Fortior).

## 2. Build and flash the ESP8266

This is a PlatformIO project (VS Code → PlatformIO → *Upload*), or from the command line:

```
pio run -e esp8266 -t upload
```

The MultiFlasher PCB has no USB-serial chip (its USB-C socket only charges the battery). Connect a 3.3 V USB-serial adapter to J1 (3V3, GND, IO0, TX, RX) or H1. To load the ESP8266 firmware, hold IO0 low (to GND) while the board powers up or resets, then upload. The PC UI uses the same adapter at 460800 baud; the web UI needs no cable.

- The filesystem is formatted automatically on first boot.
- Upgrading from firmware 1.x or 2.x keeps the active family's stored image as slot 1. The images stored for the other families are removed (the library holds one family), so upload them again if you switch.
- The ESP8266 runs at 160 MHz for exact bit timing.

## 3. PC application

```
pip install -r tools/requirements.txt
python tools/flasher_ui.py      (or double-click tools/run_ui.bat)
```

`run_ui.bat` is the easiest way to start the UI. It picks a Python that has tkinter and installs pyserial into it if needed. Do not use PlatformIO's built-in Python, which is first on the PATH in VS Code's PlatformIO terminal: it has no tkinter and fails with `No module named 'tkinter'`.

1. Pick the COM port at **460800** baud and press **Connect**.
2. Choose the **Chip family** (MM32, Fortior or Renesas RA). This switches the programmer straight away: the button, auto-detect and the web UI all use it.
3. **Browse** to the firmware: the Keil `.hex` (MM32, Fortior) or the e2 studio `.srec` / `.mot` / `.hex` (Renesas). The UI remembers the last file for each family.
4. Set the family-specific image options:
   - **MM32:** *For chip* (see [docs/mm32](docs/mm32/README.md)).
   - **Fortior:** *LVR / Watchdog / option bytes* (see [docs/fortior](docs/fortior/README.md)).
   - **Renesas:** none; the code flash / data flash layout comes from the file (see [docs/renesas](docs/renesas/README.md)).
5. Press **Upload to programmer**. The image is CRC-checked and stored in a free slot of the programmer (or the slot with the same name, or the slot chosen in **To:**), selected, and kept through power-off. Repeat for up to 7 firmwares, then pick one under **Stored firmware** (see [below](#stored-firmware-library)).
6. Choose the **Start mode** and the other settings, then press **Save to programmer**:
   - **Button press:** press the button on the programmer to flash.
   - **Auto-detect board:** the programmer polls the target. When a board is connected, it waits *Auto-detect settle* ms and then flashes. It flashes again only after the board has been removed. This also applies to a board flashed with SW1 or **FLASH**.
7. Press **FLASH** (F5) or the button on the programmer. Every result is also appended to `tools/flash_log.csv`.

Once the image is uploaded, the PC can be unplugged. The programmer works from its battery or any 5 V USB supply, and the counters are kept on the device.

### Firmware catalog

With many product models, you pick a **model code**, not a file. The **firmware catalog** maps each model code (as printed on the product label) to its firmware file and settings. It is a plain folder, by default `Documents\Firmware Catalog`:

```
Firmware Catalog\
  catalog.csv                        one row per model: model, client, description, family, chip, version, file, file_crc, settings
  mm32\wt_cf36_10001_v1.1.3.hex      firmware files, copied in when a model is added
  fortior\wt_fan_teak_v1.3.hex
  renesas\ab_sw_4ch_v1.1.srec
```

**Adding a model:**
1. Set the model up as usual: chip family, firmware file, *For chip* (MM32) or option bytes (Fortior), and the settings.
2. **Catalog… → Add current setup…**, then enter the model code, a description and the firmware version.
3. To release a new firmware version, do the same with the same model code. The old row is replaced.

**Bulk import (many models on the same MCU):**
1. In the main window, set the chip family, *For chip* (MM32) or option bytes (Fortior), and the settings. Every imported model gets these.
2. **Catalog… → Bulk import…**, then select all the firmware files (Ctrl+A in the file dialog).
3. File names must be `<client prefix>_<model>_v<version>.<ext>`, for example `wt_cf36_10001_v1.1.3.hex` (client `wt`, model `cf36_10001`, version `1.1.3`). The client ends at the first `_` and the version starts at the last `_v`, so model codes may contain `_` and `-`.
4. A preview shows every file as **new**, **update** (v1.2 → v1.3), **unchanged**, **skipped** or **problem**. Click **Import** to add the new and updated models in one step.

Rules the preview applies:
- Files that are badly named, are not valid images for the family, or do not fit the chip are listed and not imported.
- If several versions of one model are selected, the newest wins (1.10 counts as newer than 1.9).
- A version older than the catalog's is skipped. To roll back on purpose, use *Add current setup…*.
- Operators scan the **model code** (`cf36_10001`); `wt_cf36_10001` is accepted too. A model code can belong to only one client: a file whose code another client already uses is refused, so a scan is never ambiguous.
- The programmer stores the image as `wt_cf36_10001_v1.1.3`. When a model is updated, its old firmware file is removed from the catalog folder.
- Descriptions are left empty for new models and kept for updated ones.

A model stores the image-related settings: verify, run, erase, read-protect (MM32), RES pin (Renesas) and option bytes (Fortior). The start mode, auto-detect settle time and SWD/FICE timing stay with the station.

**Loading a model** (*Product model* box):
- **Scan the product label with a USB barcode scanner**, type the code and press Enter, or pick it from the list. The UI loads that model's firmware and settings onto the programmer. If the programmer already holds it, nothing is uploaded, so switching models takes about a second.
- The programmer stores the image as `<client>_<model>_v<version>`, so the web UI and any PC that connects can see which model is loaded.
- Files, settings and tools stay available as before, so a model can still be adjusted, re-uploaded or flashed by hand.
- `tools/flash_log.csv` records the model and version for every board. A log from an older UI version is renamed to `flash_log_until_<date>.csv` the first time.

### Identify board: which firmware is on this board?

**Target tools → Identify board** connects to the board on the fixture, reads it and writes **nothing**. Afterwards the board runs again. It answers two questions:

1. **Which catalog firmware is on the chip.** The programmer computes checksums of the chip's flash, and the UI compares them with every catalog model of the selected family:
   - **MM32:** CRC32 of the image range.
   - **Renesas:** CRC32 of the code flash only, since firmware may rewrite its own data flash.
   - **Fortior:** the chip's own CRC-16, which includes the option bytes.

   This works for boards flashed on any PC, or before the log existed. If several models share one image, all of them are listed.
2. **What the flash log says about this chip.** The UI looks up the chip's unique ID in `tools/flash_log*.csv` and shows how often it was flashed here, when, the result, and the model and version.

| Family | Unique ID | Flash check |
|---|---|---|
| MM32 | 96-bit UID at `0x1FFFF7E8` (logged per board from firmware 2.2.0; older logs hold the DEV_ID) | Yes, unless the chip is **read-protected**. Then only the log can answer |
| Renesas RA2E1 | 128-bit UID | Yes (code flash) |
| Fortior FU68xx | None known over FICE | Yes (chip CRC) |

Identify only recognises firmware that is still in the catalog. A version replaced by an update is reported as "no catalog firmware matches", but the flash log still shows what it was.

**Safety checks:**
- Each row stores the CRC32 of its file. A file that was replaced or edited by hand is refused until the model is added again.
- MM32 models carry their chip (*For chip*), so the programmer rejects a board with a different chip.
- An unknown code shows **Unknown model** and nothing is changed.

**Sharing with another PC:**
- **Catalog… → Export .zip…** writes the list and all firmware into one file. On the other PC, **Import .zip…** adds new models and replaces models with the same code, after checking every file's CRC.
- You can also copy the whole folder, or point **Change folder…** at a USB stick or a OneDrive folder.

Keep the catalog out of this git repository: it holds product firmware.

### Stored firmware library

The programmer holds up to **7 firmware images** (slots 1–7), all for the active chip family. One slot is **selected**: that is what SW1, auto-detect and **FLASH** program. The **Stored firmware** card in the PC app and the web page lists the slots and can:

- **Select** a slot (also from a phone over Wi-Fi, with no PC). The white status LED shows which slot is selected.
- **Upload** into the first free slot. An image with the same name as a stored one replaces it. You can also pick a slot to overwrite.
- **Rename**, **Delete**, **Delete all**, and **Reset counts** of one slot.

Each slot keeps its own PASS / FAIL counts, and the totals across all slots are kept as well. Replacing a slot with a different image restarts that slot's counts.

**One family at a time:** the chip family cannot be changed while firmware is stored. Delete all stored firmware first (the UIs offer to do it). When a catalog model is chosen and its image is already in a slot, the PC app selects that slot instead of uploading again.

Settings (verify, run, erase, read-protect, RES pin, start mode, timing) are shared by all slots. Option bytes (Fortior) and *For chip* (MM32) belong to each image.

### Web UI (Wi-Fi)

The programmer also runs its own Wi-Fi network, with the same UI in a browser. Use it from a phone or laptop, with no USB cable or Python needed.

1. Join the Wi-Fi network **`MCU-Flasher-XXXX`** (XXXX = the end of the MAC address). It is open by default.
2. The phone or laptop should open the page by itself (captive portal). If it does not, browse to **http://mcu-flasher.local** or **http://192.168.4.1**.

The page has the same cards as the desktop app, including the chip family selector.
- The USB UI and the web UI can be used at the same time. Each follows the family the other one selects.
- While a flash is running, the web page only shows status.
- **Download results (.csv)** saves the PASS/FAIL results seen while the page was open.

To set a password, SSID or hostname, uncomment the `WIFI_AP_*` / `MDNS_HOSTNAME` flags in `platformio.ini` (the password needs 8–63 characters).

The page source is [web/index.html](web/index.html). Every build gzips it into `src/web_page.h` (via `tools/embed_web.py`), so no `uploadfs` is needed. Do not run `uploadfs`: it would erase the stored images and settings.

### Flash from Keil (F8)

Keil's **Flash → Download** (F8) can program the board on the fixture through this programmer, without the Fortior emulator or an MM32-LINK. Keil runs [tools/keil_flash.py](tools/keil_flash.py) as an *external flash tool*: it stores the HEX on the programmer, selects it, flashes the board and prints the result in Keil's *Build Output* window. MDK-ARM (MM32) and C51 (Fortior) are set up the same way.

Once per Keil project:
1. **Options for Target → Output:** tick **Create HEX File**.
2. **Options for Target → Utilities:** select **Use External Tool for Flash Programming**, then set:
   - **Command:** the full path of `tools\keil_flash.bat` in this repository.
   - **Arguments:** `--port COM5 "#H"`, with the COM port of the USB-serial adapter. Keil replaces `#H` with the full path of the HEX file. Keep the quotes, which paths with spaces need.
   - **Run Independent:** off. Keil then waits for the tool and shows its output.
3. Build (F7), then **Download** (F8).

On each download:
- The image is stored under its file name, in the same slot that an upload of that file from the PC UI uses (else the first free slot). When that slot already holds the same image, nothing is uploaded.
- That slot is selected, so SW1, auto-detect and the other UIs now program this firmware too.
- The board is flashed. Keil shows each stage, then `PASS` or `*** FAIL` with the reason. The result is appended to `tools/flash_log.csv`, as for a flash from the UI.

Options go before `"#H"`:

| Option | |
|---|---|
| `--port COMn` | The programmer's COM port. Without it, every port is tried. |
| `--host 192.168.4.1` | Use the programmer's Wi-Fi instead of USB. This PC must be connected to `MCU-Flasher-XXXX`. |
| `--chip MM32F0020` | MM32 *For chip*. Default: the value stored with this file's image, else `ANY`. |
| `--opt 00F000FF` | Fortior option bytes, matching the Keil *Fortior C51 FICE Driver Setting* (see [docs/fortior](docs/fortior/README.md)). Default: the value stored with this file's image, else `00F000FF`. |
| `--slot n` | Store in slot n, replacing what it holds. |
| `--upload-only` | Store and select the image, do not flash. |
| `--family mm32` | Stop unless the programmer is set to this family. A programmer with no stored firmware is switched. |

Notes:
- Only one program can use the COM port. Disconnect the PC UI before pressing F8, or use `--host`.
- Only the download goes through the programmer. To debug (breakpoints, stepping), use the MM32-LINK or the Fortior emulator as before. To keep both, add a second target under **Project → Manage → Project Items** and set only that one to the external tool.
- To flash after every build, put the same command line under **Options for Target → User → After Build/Rebuild** instead.
- `keil_flash.bat` picks a Python 3 and installs pyserial if needed. `keil_flash.py` also works from a command line or build script: exit code 0 = PASS, 1 = FAIL, 2 = not flashed (file, connection or option error).

## 4. UART protocol (for automation / other front-ends)

The link is 460800 8N1 and line-based (`\n`).
- Replies are `@OK <CMD> [data]` or `@ERR <CMD> <message>`.
- Asynchronous events are `@EVT ...`.
- Any line that does not start with `@` is ESP8266 boot noise and should be ignored.

All commands act on the **active family** (`SET family`) and the **selected slot** (`SELECT`). The family-specific commands are listed in each family's guide.

| Command | Reply data |
|---|---|
| `PING` | `FLASHER <ver>` |
| `INFO` | `fw= img= size= crc= name=` + the family's image fields (all for the selected slot) + `pass= fail=` (totals) + `slots= max= spass= sfail=` (selected slot's counts) + `free=` + all settings including `slot=` |
| `LIST` | `sel=<n> used=<k> max=7 free=<bytes> family=<name>`, then one `<n>:<size>:<crc>:<pass>:<fail>:<name>` per stored firmware |
| `SELECT <n>` | select slot n for programming; replies with the `INFO` string |
| `DELETE <n>\|all` | remove one or all stored firmware; replies with the `LIST` string |
| `RENAME <n> <name>` | rename a stored firmware; replies with the `LIST` string |
| `SET family mm32\|fortior\|renesas` | switch the active family (also sends `@EVT FAMILY <name>`). Refused while firmware is stored |
| `SET <key> <value>` | common keys: `mode button\|auto`, `verify 0\|1`, `run 0\|1`, `settle <ms>`; family keys in the family guides |
| `BEGIN [slot=<n>] <size> <crc32> <fields> <name>` | start an upload; replies `slot=<n>`. Without `slot=`, it replaces the slot with the same name, or takes the first free slot. MM32 fields: `<base> <target\|ANY>`. Fortior fields: `<option bytes, 8 hex>`. Renesas fields: `<cf bytes> <df bytes>` |
| `DATA <offset> <hex>` | up to 256 bytes per line, offsets must be sequential; replies with the bytes received so far |
| `END` | checks size and CRC32 (zlib), then stores the image in its slot and selects it; replies with the `INFO` string |
| `ABORT` | discard the upload |
| `FLASH` | replies immediately, then sends events |
| `DETECT` / `ERASE` / `RESET` | identify, erase, or reset and run the connected target |
| `IDENT <base> <len>...` | read-only board check: `chip= uid= crcs=<len>:<crc32>,...` (zlib CRC32 of `base..base+len`; MM32 also `protected=`, no `crcs` when read-protected). Fortior: `IDENT` → `chip= id= uid=- chipcrc=0x....` |
| `RESETCNT [<n>]` | zero the totals and every slot's counts, or only slot n's |

Events:
- `@EVT STATE connect|erase|program|verify|protect|idle`
- `@EVT PROGRESS <stage> <pct>`
- `@EVT CHIP <name> <id>`
- `@EVT RESULT PASS <ms> <chip> <id>`
- `@EVT RESULT FAIL <counted 0|1> <message>`
- `@EVT COUNT <total pass> <total fail> <slot> <slot pass> <slot fail>`
- `@EVT SLOTS <selected> <used> <name>`: the stored firmware or the selection changed (from any UI)
- `@EVT TARGET present|absent`
- `@EVT MODE button|auto`: the start mode was switched with SW2 on the programmer
- `@EVT FAMILY mm32|fortior|renesas`
- `@EVT BOOT FLASHER <ver> family=<name>`
- `@EVT WIFI ssid=<name> ip=<ip> url=<url> open|secured`

HTTP API (same line protocol):

| Route | |
|---|---|
| `POST /api/cmd` `c=<command>` | runs one command, returns `@OK ...` / `@ERR ...` |
| `GET /api/events?since=<seq>` | first line `<seq> <busy>`, then the `@EVT` lines after `<seq>` |
| `POST /api/upload?size=&crc=&fields=&name=[&slot=]` | multipart file with the binary image (`fields` and `slot` as in `BEGIN`); returns the `END` reply |

**Counting rules:**
- **PASS:** the target was programmed (and verified, if *Verify* is on).
- **FAIL:** a target answered but something went wrong.
- **Not counted:** no target responded at all, for example when the button was pressed with nothing connected. The UI still shows the message.

## 5. Layout

```
src/main.cpp              protocol, upload, button / auto-detect, results
src/indicator.cpp         status LEDs (7 x WS2812B)
src/pins.h                pin map of the MultiFlasher PCB
docs/hardware/            schematic, pinout document and diagrams (tools/hardware_diagrams.py)
src/family.h              interface each chip family implements
src/family_mm32.cpp       MM32 back end      -> mm32.cpp (flash controller), swd.cpp (SWD bit-bang)
src/family_fortior.cpp    FU68xx back end    -> fu68.cpp (command sequences), fice.cpp (FICE bit-bang)
src/family_renesas.cpp    RA2E1 back end     -> ra.cpp (MF4 flash sequencer), swd.cpp (shared with MM32)
src/ident.cpp             flash CRC32s for the IDENT board check (SWD families)
src/storage.cpp           LittleFS: one image per family, settings, counters, MM32 chip table
src/web.cpp               Wi-Fi AP, captive portal, HTTP API;  web/index.html = the page
tools/flasher_ui.py       PC UI
tools/flasher_core.py     image loading, serial link, protocol parsing (shared by the PC UI and keil_flash.py)
tools/keil_flash.py       Keil external flash tool (Flash > Download); keil_flash.bat starts it
tools/catalog.py          firmware catalog (model code -> firmware + settings), zip export / import
docs/<family>/            family guide and datasheets
re/, captures/fortior/    FICE reverse engineering; captures as .sal sessions or xz-compressed CSV exports
```

## 6. Troubleshooting

| Symptom | Fix |
|---|---|
| UI says "programmer did not answer" | Wrong COM port or baud rate. Close the serial monitor or any other program using the port. |
| UI says "the programmer runs old firmware" | The ESP8266 still has the 1.x single-family firmware. Upload this one with PlatformIO. |
| Every board fails with "No target" / "No SWD response" | Check that the right **chip family** is selected, then check GND, target power and the wiring. |
| ESP8266 resets when the UI connects | The UI keeps DTR/RTS released. If your USB-UART board still resets, add a 10 µF capacitor from EN to GND. |

Family-specific problems are covered in [docs/mm32](docs/mm32/README.md#troubleshooting), [docs/fortior](docs/fortior/README.md#first-bring-up-checklist) and [docs/renesas](docs/renesas/README.md#troubleshooting).
