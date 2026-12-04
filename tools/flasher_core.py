"""Offline Programmer - shared PC code: image loading, the serial link and the programmer's line protocol.

Used by the desktop UI (flasher_ui.py) and the Keil flash tool (keil_flash.py). No GUI imports here.
Requires: Python 3.8+, pyserial
"""

import binascii
import csv
import datetime as dt
import os
import queue
import re
import threading
import time

import serial

DEFAULT_BAUD = 460800
CHUNK = 256
LOG_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flash_log.csv")

# Chip families the firmware supports ("SET family <key>"). Settings lists the family-specific
# programmer settings; mode, verify, run and settle are common to all.
FAMILIES = {
    "mm32": {"label": "MM32  ·  SWD", "name": "MM32", "iface": "SWD", "settings": ("erase", "protect", "swdelay")},
    "fortior": {"label": "Fortior  ·  FICE", "name": "Fortior FU68xx", "iface": "FICE",
                "settings": ("speed",)},
    "renesas": {"label": "Renesas RA  ·  SWD", "name": "Renesas RA2E1", "iface": "SWD",
                "settings": ("erase", "reset", "swdelay")},
}

# MM32
FLASH_BASE = 0x08000000

# Fortior FU68xx
FU68_FLASH_SIZE = 0x4000
OPT_ADDR = 0x3FFC  # Keil appends 4 option bytes here (mirrored into CCFG 0x401C..0x401E)
# Option bytes as Keil writes them (from captures). 0x3FFD bits 7:6 = LVR, 0x3FFE bit 5 = WDT enable.
OPT_DEFAULT = "00F000FF"
LVR_CHOICES = [("3.8 V", 0xC0), ("3.0 V", 0x80)]  # values verified against Keil captures
LVR_MASK = 0xC0
WDT_BIT = 0x20

# Renesas RA2E1 memory map (R7FA2E1A9 / A7 / A5: 128 / 64 / 32 KB code flash)
RA_CF_BASE, RA_CF_MAX = 0x00000000, 128 * 1024
RA_DF_BASE, RA_DF_SIZE = 0x40100000, 4 * 1024
RA_EXTRA_BASE, RA_EXTRA_END = 0x01010000, 0x01010040  # option-setting extra area: ID code, access window


def crc16_ccitt(data, crc=0xFFFF):
    """CRC-16/CCITT-FALSE, the algorithm of the FU68xx CRC unit Keil uses for verify."""
    return binascii.crc_hqx(bytes(data), crc)  # same polynomial (0x1021), unreflected, in C


def chip_crc(data, opt):
    """CRC the FU68xx reports after programming `data` (padded with 0x00) plus the option bytes."""
    img = bytes(data[:OPT_ADDR]) + bytes(OPT_ADDR - min(len(data), OPT_ADDR))
    return crc16_ccitt(bytes.fromhex(opt), crc16_ccitt(img))


# --------------------------------------------------------------------------- image loading

def intel_hex_mem(text):
    """Return {address: byte} for an Intel HEX file."""
    mem = {}
    upper = 0
    for ln, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise ValueError(f"line {ln}: missing ':'")
        try:
            rec = bytes.fromhex(line[1:])
        except ValueError:
            raise ValueError(f"line {ln}: invalid hex characters")
        if len(rec) < 5 or len(rec) != rec[0] + 5:
            raise ValueError(f"line {ln}: bad record length")
        if sum(rec) & 0xFF:
            raise ValueError(f"line {ln}: checksum error")
        count, addr, rtype, data = rec[0], (rec[1] << 8) | rec[2], rec[3], rec[4:4 + rec[0]]
        if rtype == 0x00:
            base = upper + addr
            for i, b in enumerate(data):
                mem[base + i] = b
        elif rtype == 0x01:
            break
        elif rtype == 0x02:
            upper = ((data[0] << 8) | data[1]) << 4
        elif rtype == 0x04:
            upper = ((data[0] << 8) | data[1]) << 16
        # 0x03 / 0x05 (start address) are irrelevant for programming
    return mem


def parse_intel_hex(text, fill=0xFF):
    """Return (base_address, bytearray) for an Intel HEX file; gaps are filled with `fill`."""
    mem = intel_hex_mem(text)
    if not mem:
        raise ValueError("no data records in file")
    lo, hi = min(mem), max(mem) + 1
    buf = bytearray(bytes([fill]) * (hi - lo))
    for a, b in mem.items():
        buf[a - lo] = b
    return lo, buf


def parse_srec(text):
    """Return {address: byte} for a Motorola S-record file (e2 studio .srec / .mot)."""
    mem = {}
    addr_len = {"1": 2, "2": 3, "3": 4}
    for ln, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if line[0] != "S" or len(line) < 4:
            raise ValueError(f"line {ln}: not an S-record")
        kind = line[1]
        try:
            rec = bytes.fromhex(line[2:])
        except ValueError:
            raise ValueError(f"line {ln}: invalid hex characters")
        if len(rec) != rec[0] + 1:
            raise ValueError(f"line {ln}: bad record length")
        if (sum(rec) & 0xFF) != 0xFF:
            raise ValueError(f"line {ln}: checksum error")
        if kind in addr_len:
            n = addr_len[kind]
            base = int.from_bytes(rec[1:1 + n], "big")
            for i, b in enumerate(rec[1 + n:-1]):
                mem[base + i] = b
        elif kind in "789":
            break
        # S0 header, S5/S6 counts: nothing to program
    return mem


def load_image(path, family):
    """Load an image for a chip family. Returns (base, bytes, layout); layout is {} except for Renesas."""
    if family == "renesas":
        return load_ra_image(path)
    loader = load_fu68_image if family == "fortior" else load_mm32_image
    return loader(path) + ({},)


def load_ra_image(path):
    """Renesas RA2E1: code flash bytes from 0x0, then data flash bytes from 0x40100000; gaps are 0xFF.
    Returns (0, bytes, {"cf": n, "df": n})."""
    with open(path, "rb") as f:
        raw = f.read()
    if path.lower().endswith(".bin"):
        mem = {RA_CF_BASE + i: b for i, b in enumerate(raw)}
    elif raw.lstrip()[:1] == b":":
        mem = intel_hex_mem(raw.decode("ascii", errors="replace"))
    elif raw.lstrip()[:1] == b"S":
        mem = parse_srec(raw.decode("ascii", errors="replace"))
    else:
        raise ValueError("not an Intel HEX, S-record or .bin file")
    if not mem:
        raise ValueError("no data records in file")
    cf, df, extra, other = {}, {}, {}, []
    for a, b in mem.items():
        if RA_CF_BASE <= a < RA_CF_BASE + RA_CF_MAX:
            cf[a - RA_CF_BASE] = b
        elif RA_DF_BASE <= a < RA_DF_BASE + RA_DF_SIZE:
            df[a - RA_DF_BASE] = b
        elif RA_EXTRA_BASE <= a < RA_EXTRA_END:
            extra[a] = b
        else:
            other.append(a)
    if other:
        raise ValueError(f"data at 0x{min(other):08X}-0x{max(other):08X} is outside the RA2E1 code flash "
                         f"(0x00000000), data flash (0x40100000) and option area")
    custom = sorted(a for a, b in extra.items() if b != 0xFF)
    if custom:
        raise ValueError(f"the file sets the ID code / access window at 0x{custom[0]:08X} (option-setting extra "
                         f"area). This programmer only supports the default (all 0xFF, unlocked) setting.")

    def blob(m, align):
        if not m:
            return b""
        size = max(m) + 1
        size += -size % align
        buf = bytearray(b"\xff" * size)
        for off, b in m.items():
            buf[off] = b
        return bytes(buf)

    cf_blob, df_blob = blob(cf, 4), blob(df, 1)
    return 0, cf_blob + df_blob, {"cf": len(cf_blob), "df": len(df_blob)}


def describe_ra_layout(layout):
    parts = [f"code flash {layout['cf']:,} B" if layout["cf"] else "no code flash data"]
    if layout["df"]:
        parts.append(f"data flash {layout['df']:,} B")
    return "   ·   ".join(parts)


def load_mm32_image(path):
    """MM32: (base, bytes) aligned/padded for halfword+word access; gaps are 0xFF (erased)."""
    if path.lower().endswith((".hex", ".ihx")):
        with open(path, "r", encoding="ascii", errors="replace") as f:
            base, data = parse_intel_hex(f.read())
    else:
        with open(path, "rb") as f:
            base, data = FLASH_BASE, bytearray(f.read())
    if base & 1:
        base -= 1
        data[0:0] = b"\xff"
    while len(data) % 4:
        data.append(0xFF)
    if not (FLASH_BASE <= base and base + len(data) <= FLASH_BASE + 0x100000):
        raise ValueError(f"image at 0x{base:08X} is outside MM32 flash (0x08000000). "
                         "Check the linker settings / IROM1 start in Keil.")
    return base, bytes(data)


def load_fu68_image(path):
    """Fortior FU68xx: the image as bytes from address 0x0000; gaps are 0x00 (erased)."""
    if path.lower().endswith((".hex", ".ihx")):
        with open(path, "r", encoding="ascii", errors="replace") as f:
            base, data = parse_intel_hex(f.read(), fill=0x00)
        data = bytearray(base) + data  # place at its address; flash starts at 0x0000
    else:
        with open(path, "rb") as f:
            data = bytearray(f.read())
    while data and data[-1] == 0:  # trailing 0x00 is the erased state anyway
        data.pop()
    if not data:
        raise ValueError("the image is empty")
    if len(data) > OPT_ADDR:
        if len(data) > FU68_FLASH_SIZE:
            raise ValueError(f"image ends at 0x{len(data) - 1:04X}, beyond the 16 KB flash of the FU68xx.")
        raise ValueError(f"image uses 0x{OPT_ADDR:04X}-0x3FFF, where the programmer writes the option bytes.")
    return 0, bytes(data)


# --------------------------------------------------------------------------- serial link

class LinkError(Exception):
    pass


class SerialLink:
    """Line-based link. '@OK'/'@ERR' lines answer requests, everything else is an event."""

    def __init__(self, on_line):
        self.ser = None
        self.on_line = on_line
        self.resp_q = queue.Queue()
        self.lock = threading.Lock()
        self.alive = False

    @property
    def is_open(self):
        return self.ser is not None and self.ser.is_open

    def open(self, port, baud):
        # A COM port name, or a pyserial URL such as socket://host:port (network serial bridges, tests).
        ser = serial.serial_for_url(port, do_not_open=True)
        ser.baudrate, ser.timeout = baud, 0.05
        # NodeMCU wires DTR/RTS to GPIO0/EN; keep them released so the ESP is not reset.
        ser.dtr = False
        ser.rts = False
        ser.open()
        self.ser = ser
        self.alive = True
        threading.Thread(target=self._reader, daemon=True).start()

    def close(self):
        self.alive = False
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None

    def _reader(self):
        buf = b""
        while self.alive:
            try:
                # Whatever has arrived, else wait for the first byte: read(512) would hold every short reply
                # back until the 50 ms timeout, which made each upload chunk cost 50 ms.
                chunk = self.ser.read(self.ser.in_waiting or 1)
            except Exception as e:
                self.on_line(f"@EVT LINKLOST {e}")
                self.alive = False
                break
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("ascii", errors="replace").strip()
                if not line:
                    continue
                if line.startswith("@OK") or line.startswith("@ERR"):
                    self.resp_q.put(line)
                else:
                    self.on_line(line)

    def request(self, cmd, timeout=3.0):
        """Send a command, return the reply payload (text after '@OK <CMD>'), raise LinkError on @ERR."""
        if not self.is_open:
            raise LinkError("not connected")
        name = cmd.split(" ", 1)[0].upper()
        with self.lock:
            while not self.resp_q.empty():
                self.resp_q.get_nowait()
            self.ser.write((cmd + "\n").encode("ascii"))
            deadline = time.time() + timeout
            while True:
                left = deadline - time.time()
                if left <= 0:
                    raise LinkError(f"{name}: no reply from programmer")
                try:
                    line = self.resp_q.get(timeout=left)
                except queue.Empty:
                    continue
                parts = line.split(" ", 2)
                if len(parts) < 2 or parts[1] != name:
                    continue
                payload = parts[2] if len(parts) > 2 else ""
                if parts[0] == "@ERR":
                    raise LinkError(f"{name}: {payload}")
                return payload


def is_bluetooth_port(port):
    """Windows creates virtual COM ports for paired Bluetooth devices; they are never the programmer."""
    text = f"{port.hwid} {port.description}".upper()
    return "BTHENUM" in text or "BLUETOOTH" in text


def parse_kv(text):
    out = {}
    for tok in text.split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = v
    return out


def parse_chips(text):
    chips = []
    for item in filter(None, text.split(",")):
        dev, name, kb, page, kind = item.split(":")
        chips.append({"id": int(dev, 16), "name": name, "kb": int(kb), "page": int(page),
                      "builtin": kind == "b"})
    return chips


SLOT_MAX = 7  # firmware slots of programmer firmware 3.x (LIST reports the real number as max=)


def parse_list(text):
    """LIST reply -> (header, slots). header: sel/used/max/free (ints) and family; slots: {n: {"size", "crc",
    "pass", "fail", "name"}} for the stored firmwares. Entries are "<n>:<size>:<crc>:<pass>:<fail>:<name>"."""
    head = {"sel": 0, "used": 0, "max": SLOT_MAX, "free": 0, "family": ""}
    slots = {}
    for tok in text.split():
        if "=" in tok and ":" not in tok.split("=", 1)[0]:
            k, v = tok.split("=", 1)
            if k == "family":
                head[k] = v
            elif k in head:
                try:
                    head[k] = int(v, 0)
                except ValueError:
                    pass
            continue
        parts = tok.split(":", 5)
        if len(parts) != 6:
            continue
        try:
            n, size, crc, sp, sf = int(parts[0]), int(parts[1]), int(parts[2], 16), int(parts[3]), int(parts[4])
        except ValueError:
            continue
        slots[n] = {"size": size, "crc": crc, "pass": sp, "fail": sf,
                    "name": "" if parts[5] == "-" else parts[5]}
    return head, slots


def parse_count(line):
    """'@EVT COUNT <pass> <fail> [<slot> <slot pass> <slot fail>]' -> (pass, fail, slot, slot pass, slot fail);
    the slot values are None from firmware without firmware slots."""
    try:
        nums = [int(x) for x in line.split()[2:7]]
    except ValueError:
        return None
    if len(nums) < 2:
        return None
    if len(nums) < 5:
        return nums[0], nums[1], None, None, None
    return tuple(nums)


def device_name(name):
    """A name as the programmer stores it: one token, no ':' (storage::sanitizeName), max 47 characters."""
    return re.sub(r"[\s:]", "_", name)[:47]


# --------------------------------------------------------------------------- flash log

LOG_HEADER = ["timestamp", "result", "family", "chip", "chip_id", "ms", "message", "image", "model", "version"]


def append_log(row, path=LOG_CSV):
    """Append one result to the flash log (`row` = LOG_HEADER without the timestamp). A log with another header
    (from an older UI) is first kept as flash_log_until_<date>.csv. Raises OSError."""
    if os.path.exists(path):
        with open(path, "r", newline="") as f:
            old = next(csv.reader(f), [])
        if old != LOG_HEADER:
            os.replace(path, path.replace(".csv", f"_until_{dt.date.today():%Y%m%d}.csv"))
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(LOG_HEADER)
        w.writerow([dt.datetime.now().isoformat(timespec="seconds")] + list(row))
