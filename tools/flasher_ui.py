"""Offline Programmer - desktop UI (MM32 and Renesas RA2E1 over SWD, Fortior FU68xx over FICE).

Talks to the ESP8266 programmer over UART. Selects the chip family, loads an
Intel HEX / S-record / BIN file, uploads it to the programmer's flash, configures the
programmer, and shows live pass/fail counters.

Product models: scan or type a model code; its firmware and settings come from the firmware
catalog (see catalog.py) and are loaded onto the programmer.

Requires: Python 3.8+, pyserial  (pip install pyserial)
"""

import binascii
import csv
import datetime as dt
import glob
import json
import os
import queue
import re
import threading
import time
import tkinter as tk
import zlib
from tkinter import filedialog, messagebox, ttk

import serial
import serial.tools.list_ports

import catalog as cat

APP_TITLE = "Offline Programmer"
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
COMMON_SETTINGS = ("mode", "verify", "run", "settle")
SETTING_DEFAULTS = {"mode": "button", "verify": "1", "run": "1", "settle": "500", "erase": "chip", "protect": "0",
                    "swdelay": "0", "speed": "100", "reset": "1"}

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
        ser = serial.Serial()
        ser.port, ser.baudrate, ser.timeout = port, baud, 0.05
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
                chunk = self.ser.read(512)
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


# --------------------------------------------------------------------------- UI

PREFS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui_prefs.json")

C = {
    # dark theme (slate)
    "bg": "#0e131b", "card": "#161d28", "border": "#273244", "text": "#e6eaf0", "muted": "#8c99ad",
    "accent": "#3b82f6", "accent_hover": "#2563eb", "accent_glow": "#60a5fa", "accent_soft": "#172a46",
    "accent_text": "#93c5fd",
    "ok": "#22c55e", "ok_hover": "#16a34a", "ok_soft": "#0f2a1d", "ok_text": "#4ade80",
    "err": "#ef4444", "err_hover": "#dc2626", "err_soft": "#341719", "err_text": "#f87171",
    "warn": "#fbbf24", "warn_soft": "#33280e", "idle_soft": "#1c2433",
    "header": "#090d13", "header_text": "#e6eaf0", "header_muted": "#7c899c", "disabled": "#4b5567",
    "btn": "#263142", "btn_hover": "#303d52", "btn_pressed": "#3a4962", "btn_border": "#3d4c64",
    "btn_dis": "#1b2230", "btn_dis_border": "#262f3f", "btn_dis_text": "#5d6a7d", "acc_dis": "#2a3446",
    "field": "#0f1520", "field_border": "#334155", "log_bg": "#0f1520", "log_time": "#5d6a7d",
    "pill_on_bg": "#0f2a1d", "pill_on_fg": "#4ade80", "pill_off_bg": "#341719", "pill_off_fg": "#fca5a5",
}
FONT = "Segoe UI"
MONO = "Consolas"


def load_prefs():
    try:
        with open(PREFS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_prefs(prefs):
    try:
        with open(PREFS_FILE, "w", encoding="utf-8") as f:
            json.dump(prefs, f, indent=2)
    except OSError:
        pass


class SearchPicker(ttk.Frame):
    """A text field with a drop-down list that narrows letter by letter as you type. Typing stays in the
    field (so a barcode scanner works as before); Up / Down move through the list, Enter or a click picks.

    find(text) -> [(label, value)] the rows for what was typed (all rows for "").
    on_pick(value) is called for a picked row; on_enter(text) for Enter with no row highlighted."""

    ROWS = 10

    def __init__(self, parent, textvariable, find, on_pick, on_enter, font):
        super().__init__(parent, style="Card.TFrame")
        self.var, self.find, self.on_pick, self.on_enter = textvariable, find, on_pick, on_enter
        self.rows = []
        self.current = None  # value to highlight when the full list opens (the model last picked)
        self.entry = ttk.Entry(self, textvariable=textvariable, font=font)
        self.entry.pack(side="left", fill="x", expand=True)
        self.arrow = ttk.Button(self, text="▾", width=3, command=self.toggle)
        self.arrow.pack(side="left", padx=(2, 0), fill="y")
        self.popup = tk.Toplevel(self)
        self.popup.withdraw()
        self.popup.overrideredirect(True)
        self.popup.configure(bg=C["accent"])
        self.listbox = tk.Listbox(self.popup, font=font, activestyle="none", relief="flat", bd=0,
                                  highlightthickness=0, bg=C["field"], fg=C["text"], exportselection=False,
                                  selectbackground=C["accent"], selectforeground="#ffffff")
        self.scrollbar = ttk.Scrollbar(self.popup, command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=self.scrollbar.set)
        self.listbox.pack(side="left", fill="both", expand=True, padx=(1, 0), pady=1)
        self.listbox.bind("<ButtonRelease-1>", lambda e: self._pick(self.listbox.nearest(e.y)))
        self.listbox.bind("<Motion>", lambda e: self._highlight(self.listbox.nearest(e.y)))
        e = self.entry
        e.bind("<KeyRelease>", self._on_key)
        e.bind("<Down>", lambda ev: self._move(1))
        e.bind("<Up>", lambda ev: self._move(-1))
        e.bind("<Next>", lambda ev: self._move(self.ROWS))
        e.bind("<Prior>", lambda ev: self._move(-self.ROWS))
        e.bind("<Return>", self._on_return)
        e.bind("<KP_Enter>", self._on_return)
        e.bind("<Escape>", lambda ev: self.close() if self.is_open() else None)
        e.bind("<FocusIn>", lambda ev: e.select_range(0, "end"))
        e.bind("<FocusOut>", lambda ev: self.after(150, self._close_unless_focused))
        top = self.winfo_toplevel()
        top.bind("<Configure>", lambda ev: self.close() if ev.widget is top else None, add="+")
        self.bind_all("<Button-1>", lambda ev: None if str(ev.widget).startswith(str(self)) else self.close(),
                      add="+")

    # ---- public
    def focus_set(self):
        self.entry.focus_set()

    def select_all(self):
        self.entry.select_range(0, "end")
        self.entry.icursor("end")

    def is_open(self):
        return self.popup.winfo_viewable()

    def open(self, text=None):
        self._fill(self.var.get().strip() if text is None else text)
        if not self.rows:
            self.close()
            return
        x, y = self.winfo_rootx(), self.winfo_rooty() + self.winfo_height()
        self.listbox.configure(height=min(len(self.rows), self.ROWS))
        if len(self.rows) > self.ROWS:
            self.scrollbar.pack(side="right", fill="y", padx=(0, 1), pady=1, before=self.listbox)
        else:
            self.scrollbar.pack_forget()
        self.popup.update_idletasks()
        self.popup.geometry(f"{self.winfo_width()}x{self.listbox.winfo_reqheight() + 2}+{x}+{y}")
        self.popup.deiconify()
        self.popup.lift()

    def close(self):
        self.popup.withdraw()

    def toggle(self):
        if self.is_open():
            self.close()
        else:
            self.open("")  # the arrow shows the whole list, with the current model highlighted
            idx = next((i for i, (_, v) in enumerate(self.rows) if v is self.current), None)
            if idx is not None:
                self._highlight(idx)
        self.entry.focus_set()

    # ---- internals
    def _fill(self, text):
        self.rows = self.find(text)
        self.listbox.delete(0, "end")
        for label, _ in self.rows:
            self.listbox.insert("end", "  " + label)

    def _highlight(self, idx):
        if not self.rows:
            return
        idx = max(0, min(idx, len(self.rows) - 1))
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(idx)
        self.listbox.see(idx)

    def _selected(self):
        sel = self.listbox.curselection()
        return sel[0] if sel else None

    def _on_key(self, ev):
        if ev.keysym in ("Return", "KP_Enter", "Up", "Down", "Prior", "Next", "Escape", "Tab",
                         "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Left", "Right",
                         "Home", "End"):
            return
        if self.var.get().strip():
            self.open()
        else:
            self.close()

    def _move(self, step):
        if not self.is_open():
            self.open()
            return "break"
        cur = self._selected()
        self._highlight((-1 if step > 0 else len(self.rows)) + step if cur is None else cur + step)
        return "break"

    def _on_return(self, ev):
        idx = self._selected() if self.is_open() else None
        if idx is not None:
            self._pick(idx)
        else:
            self.close()
            self.on_enter(self.var.get())
        return "break"

    def _pick(self, idx):
        if not (0 <= idx < len(self.rows)):
            return
        label, value = self.rows[idx]
        self.close()
        self.var.set(label)
        self.entry.focus_set()
        self.select_all()
        self.on_pick(value)

    def _close_unless_focused(self):
        try:
            focus = self.focus_get()
        except (KeyError, tk.TclError):
            focus = None
        if focus not in (self.entry, self.listbox):
            self.close()


class App(tk.Tk):
    STATE_TEXT = {
        "connect": "Connecting to target", "erase": "Erasing", "program": "Programming",
        "verify": "Verifying", "protect": "Setting read protection",
    }
    LOG_MIN = 130  # px the activity log keeps before the page starts to scroll
    DEST_AUTO = "Same name / new slot"

    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        # Sizes are in Windows' scaled pixels: at 150% display scale a 1920x1080 laptop has only
        # 1280x720 of them. Never ask for more than the screen; the body scrolls when it does not fit.
        screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"{min(1200, screen_w - 40)}x{min(960, screen_h - 80)}")
        self.minsize(min(720, screen_w - 40), min(480, screen_h - 120))
        if screen_h < 1000 or screen_w < 1240:
            self.state("zoomed")  # small or scaled-up screens: use the whole screen
        self.configure(bg=C["bg"])
        self.ui_q = queue.Queue()
        self.link = SerialLink(self.ui_q.put)
        self.prefs = load_prefs()
        files = self.prefs.setdefault("files", {})  # last file per family
        if "last_file" in self.prefs:  # prefs from the single-family UI
            files.setdefault(self.prefs.get("family", "mm32"), self.prefs.pop("last_file"))
        self.family = self.prefs.get("family", "mm32")
        if self.family not in FAMILIES:
            self.family = "mm32"
        self.image = None          # (path, base, data, crc), loaded for self.family
        self.image_layout = {}     # Renesas: {"cf": code flash bytes, "df": data flash bytes} of self.image
        self.chips = []
        self.dev_info = {}
        self.last_detect = None
        self.busy = False          # a PC-side request is running
        self.device_busy = False   # the programmer is flashing
        self.suppress_set = False  # don't echo settings back while loading them
        self.conn_widgets = []     # enabled only while connected
        self.tool_btns = []
        self.pulse_on = False
        self.catalog_dir = self.prefs.get("catalog_dir") or cat.default_dir()
        self.models = []
        self.active_model = None   # catalog model whose image the programmer holds
        self.slots = {}            # firmware library on the programmer: {n: {"size", "crc", "pass", "fail", "name"}}
        self.slot_head = {}        # LIST header: sel, used, max, free, family
        self.slots_supported = None  # None: unknown (not connected), False: old firmware without LIST
        self._refresh_after = None
        for old in ("production", "pin_hash"):  # production mode was removed
            self.prefs.pop(old, None)
        self._load_catalog()

        self._styles()
        self._build()
        self.refresh_ports()
        self._set_connected(False)
        self._show_family(self.family)
        self.bind("<F5>", lambda e: self.flash_now())
        self.bind("<Control-o>", lambda e: self.browse())
        self.after(50, self._drain)
        self.after(700, self._pulse)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ================================================================ styling
    def _styles(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        base = (FONT, 10)
        s.configure(".", font=base, background=C["bg"], foreground=C["text"], bordercolor=C["border"],
                    lightcolor=C["border"], darkcolor=C["border"], troughcolor=C["idle_soft"],
                    focuscolor=C["accent"], selectbackground=C["accent"], selectforeground="#ffffff",
                    fieldbackground=C["field"], insertcolor=C["text"], arrowcolor=C["text"])
        s.configure("TFrame", background=C["bg"])
        s.configure("Card.TFrame", background=C["card"])
        s.configure("Header.TFrame", background=C["header"])
        s.configure("TLabel", background=C["bg"], foreground=C["text"])
        s.configure("Card.TLabel", background=C["card"])
        s.configure("Muted.TLabel", background=C["card"], foreground=C["muted"], font=(FONT, 9))
        s.configure("CardTitle.TLabel", background=C["card"], font=(FONT, 11, "bold"))
        s.configure("Step.TLabel", background=C["accent_soft"], foreground=C["accent_text"],
                    font=(FONT, 9, "bold"), padding=(7, 1))
        s.configure("FileName.TLabel", background=C["card"], font=(FONT, 15, "bold"))
        s.configure("Header.TLabel", background=C["header"], foreground=C["header_text"])
        s.configure("HeaderTitle.TLabel", background=C["header"], foreground="#ffffff", font=(FONT, 15, "bold"))
        s.configure("HeaderSub.TLabel", background=C["header"], foreground=C["header_muted"], font=(FONT, 9))

        def button(style, bg, hover, pressed, border, fg, dis_bg, dis_fg, dis_border, **extra):
            s.configure(style, background=bg, foreground=fg, bordercolor=border, lightcolor=bg, darkcolor=bg,
                        relief="flat", **extra)
            fills = [("disabled", dis_bg), ("pressed", pressed), ("active", hover)]
            s.map(style, background=fills, lightcolor=fills, darkcolor=fills,
                  bordercolor=[("disabled", dis_border), ("active", hover if border == bg else C["accent"])],
                  foreground=[("disabled", dis_fg)])

        # Secondary buttons: slate fill with a visible border.
        button("TButton", C["btn"], C["btn_hover"], C["btn_pressed"], C["btn_border"], C["text"],
               C["btn_dis"], C["btn_dis_text"], C["btn_dis_border"], padding=(12, 6), font=(FONT, 10, "bold"))
        for name, bg, hover in (("Accent", C["accent"], C["accent_hover"]),
                                ("Pulse", C["accent_glow"], C["accent"]),
                                ("Ok", C["ok"], C["ok_hover"]),
                                ("Danger", C["err"], C["err_hover"])):
            button(f"{name}.TButton", bg, hover, hover, bg, "#ffffff", C["acc_dis"], C["btn_dis_text"],
                   C["acc_dis"], padding=(16, 7), font=(FONT, 10, "bold"))
        button("Flash.TButton", C["accent"], C["accent_hover"], C["accent_hover"], C["accent"], "#ffffff",
               C["acc_dis"], C["btn_dis_text"], C["acc_dis"], padding=(20, 14), font=(FONT, 16, "bold"))
        button("Header.TButton", C["btn"], C["btn_hover"], C["btn_pressed"], C["btn_border"], "#ffffff",
               C["header"], C["btn_dis_text"], C["btn_dis_border"], padding=(6, 1), font=(FONT, 12, "bold"))
        s.configure("Link.TButton", background=C["card"], foreground=C["accent_text"], padding=(4, 2),
                    bordercolor=C["card"], lightcolor=C["card"], darkcolor=C["card"], relief="flat",
                    font=(FONT, 9, "underline"))
        s.map("Link.TButton", background=[("active", C["accent_soft"])],
              lightcolor=[("active", C["accent_soft"])], darkcolor=[("active", C["accent_soft"])],
              bordercolor=[("active", C["accent_soft"])], foreground=[("disabled", C["btn_dis_text"])])

        for style in ("Card.TCheckbutton", "Card.TRadiobutton"):
            s.configure(style, background=C["card"], foreground=C["text"], indicatorbackground=C["field"],
                        indicatorforeground=C["accent_text"], upperbordercolor=C["field_border"],
                        lowerbordercolor=C["field_border"])
            s.map(style, background=[("active", C["card"])],
                  indicatorbackground=[("disabled", C["btn_dis"]), ("pressed", C["btn"])],
                  foreground=[("disabled", C["btn_dis_text"])])
        s.configure("Seg.Toolbutton", background=C["btn"], foreground=C["text"], padding=(14, 5),
                    font=(FONT, 9, "bold"), anchor="center", bordercolor=C["btn_border"], relief="flat",
                    lightcolor=C["btn"], darkcolor=C["btn"])
        seg = [("disabled", C["btn_dis"]), ("selected", C["accent"]), ("active", C["btn_hover"])]
        s.map("Seg.Toolbutton", background=seg, lightcolor=seg, darkcolor=seg,
              bordercolor=[("disabled", C["btn_dis_border"]), ("selected", C["accent"])],
              foreground=[("disabled", C["btn_dis_text"]), ("selected", "#ffffff")])

        for style in ("TCombobox", "Header.TCombobox"):
            s.configure(style, padding=4, arrowsize=14, fieldbackground=C["field"], background=C["btn"],
                        foreground=C["text"], arrowcolor=C["text"], bordercolor=C["field_border"],
                        lightcolor=C["field"], darkcolor=C["field"])
            s.map(style, fieldbackground=[("readonly", C["field"]), ("disabled", C["btn_dis"])],
                  background=[("active", C["btn_hover"]), ("disabled", C["btn_dis"])],
                  foreground=[("disabled", C["btn_dis_text"]), ("readonly", C["text"])],
                  arrowcolor=[("disabled", C["btn_dis_text"])],
                  selectbackground=[("readonly", C["field"])], selectforeground=[("readonly", C["text"])])
        self.option_add("*TCombobox*Listbox.font", base)
        self.option_add("*TCombobox*Listbox.background", C["field"])
        self.option_add("*TCombobox*Listbox.foreground", C["text"])
        self.option_add("*TCombobox*Listbox.selectBackground", C["accent"])
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        for style in ("TEntry", "TSpinbox"):
            s.configure(style, fieldbackground=C["field"], foreground=C["text"], bordercolor=C["field_border"],
                        lightcolor=C["field"], darkcolor=C["field"], insertcolor=C["text"], padding=3,
                        arrowsize=12, background=C["btn"], arrowcolor=C["text"])
            s.map(style, fieldbackground=[("disabled", C["btn_dis"])], foreground=[("disabled", C["btn_dis_text"])],
                  bordercolor=[("focus", C["accent"])], arrowcolor=[("disabled", C["btn_dis_text"])])
        s.configure("Vertical.TScrollbar", background=C["btn"], troughcolor=C["log_bg"], bordercolor=C["log_bg"],
                    lightcolor=C["btn"], darkcolor=C["btn"], arrowcolor=C["muted"])
        s.map("Vertical.TScrollbar", background=[("active", C["btn_hover"])])
        s.configure("Treeview", background=C["field"], fieldbackground=C["field"], foreground=C["text"],
                    bordercolor=C["border"], rowheight=24)
        s.map("Treeview", background=[("selected", C["accent"])], foreground=[("selected", "#ffffff")])
        s.configure("Treeview.Heading", background=C["btn"], foreground=C["text"], relief="flat",
                    font=(FONT, 9, "bold"), lightcolor=C["btn"], darkcolor=C["btn"], bordercolor=C["border"])
        s.map("Treeview.Heading", background=[("active", C["btn_hover"])])
        s.configure("Horizontal.TProgressbar", thickness=10, background=C["accent"], troughcolor=C["idle_soft"],
                    bordercolor=C["idle_soft"], lightcolor=C["accent"], darkcolor=C["accent"])
        s.configure("Ok.Horizontal.TProgressbar", background=C["ok"], lightcolor=C["ok"], darkcolor=C["ok"])
        s.configure("Err.Horizontal.TProgressbar", background=C["err"], lightcolor=C["err"], darkcolor=C["err"])

    def _card(self, parent, title, step=None, action=None):
        """White card with a title row. Returns the body frame."""
        outer = tk.Frame(parent, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        head = ttk.Frame(outer, style="Card.TFrame", padding=(14, 10, 14, 0))
        head.pack(fill="x")
        if step:
            ttk.Label(head, text=step, style="Step.TLabel").pack(side="left", padx=(0, 8))
        ttk.Label(head, text=title, style="CardTitle.TLabel").pack(side="left")
        if action:
            txt, fn = action
            b = ttk.Button(head, text=txt, style="Link.TButton", command=fn)
            b.pack(side="right")
            self.conn_widgets.append(b)
        body = ttk.Frame(outer, style="Card.TFrame", padding=(14, 8, 14, 12))
        body.pack(fill="both", expand=True)
        outer.body = body
        return outer

    def _track(self, *widgets):
        self.conn_widgets.extend(widgets)
        return widgets[0]

    # ================================================================ layout
    def _build(self):
        self._build_menu()
        # ---- header
        self.header = header = ttk.Frame(self, style="Header.TFrame", padding=(18, 12))
        header.pack(fill="x")
        self.header_title = title = ttk.Frame(header, style="Header.TFrame")
        title.pack(side="left")
        ttk.Label(title, text="Offline Programmer", style="HeaderTitle.TLabel").pack(anchor="w")
        self.header_sub = ttk.Label(title, text="", style="HeaderSub.TLabel")
        self.header_sub.pack(anchor="w")

        self.header_conn = conn = ttk.Frame(header, style="Header.TFrame")
        conn.pack(side="right")
        self.header_narrow = False
        self.status_pill = tk.Label(conn, text="●  Disconnected", bg=C["pill_off_bg"], fg=C["pill_off_fg"],
                                    font=(FONT, 9, "bold"), padx=10, pady=4)
        self.status_pill.pack(side="right", padx=(12, 0))
        self.conn_btn = ttk.Button(conn, text="Connect", style="Accent.TButton", command=self.toggle_connect,
                                   width=12)
        self.conn_btn.pack(side="right", padx=(10, 0))
        self.baud_var = tk.StringVar(value=str(self.prefs.get("baud", DEFAULT_BAUD)))
        self.baud_cb = ttk.Combobox(conn, textvariable=self.baud_var, width=8, style="Header.TCombobox",
                                    values=["115200", "230400", "460800", "921600"], state="readonly")
        self.baud_cb.pack(side="right")
        ttk.Label(conn, text="Baud", style="Header.TLabel").pack(side="right", padx=(12, 6))
        self.refresh_btn = ttk.Button(conn, text="↻", width=3, style="Header.TButton", command=self.refresh_ports)
        self.refresh_btn.pack(side="right", padx=(6, 0))
        self.port_var = tk.StringVar()
        self.port_cb = ttk.Combobox(conn, textvariable=self.port_var, width=24, state="readonly",
                                    style="Header.TCombobox")
        self.port_cb.pack(side="right")
        ttk.Label(conn, text="Port", style="Header.TLabel").pack(side="right", padx=(0, 6))
        self.bind("<Return>", lambda e: None if self.link.is_open else self.toggle_connect())

        # ---- hint banner (visible while disconnected)
        self.hint = tk.Frame(self, bg=C["accent_soft"])
        tk.Label(self.hint, text="①", bg=C["accent_soft"], fg=C["accent_text"], font=(FONT, 14, "bold")).pack(
            side="left", padx=(18, 8), pady=6)
        self.hint_lbl = tk.Label(self.hint, bg=C["accent_soft"], fg=C["text"], font=(FONT, 10),
                                 text="Plug in the programmer, choose its COM port (e.g. USB-SERIAL CH340) "
                                      "and press Connect.")
        self.hint_lbl.pack(side="left")
        self.hint.pack(fill="x")

        # ---- body: scrolls when the window is smaller than its content (large display scaling)
        area = ttk.Frame(self)
        area.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(area, bg=C["bg"], highlightthickness=0, bd=0, yscrollincrement=20)
        self.vbar = ttk.Scrollbar(area, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = body = ttk.Frame(self.canvas, padding=(16, 14, 16, 14))
        self.body_win = self.canvas.create_window(0, 0, window=body, anchor="nw")
        self.left_col = left = ttk.Frame(body)
        self.right_col = right = ttk.Frame(body)
        self.layout_wide = None

        self._build_device_card(left)
        self._build_slots_card(left)
        self._build_file_card(left)
        self._build_settings_card(left)
        self._build_model_card(right)
        self._build_status_card(right)
        self._build_counter_card(right)
        self._build_tools_card(right)
        self._build_log(body)
        self._set_columns(True)
        body.bind("<Configure>", lambda e: self._fit_body())
        self.canvas.bind("<Configure>", lambda e: self._fit_body())
        self.bind_all("<MouseWheel>", self._on_wheel, add="+")
        # A wheel turn over a combobox or number field would change its value: scroll the page instead.
        self.unbind_class("TCombobox", "<MouseWheel>")
        self.unbind_class("TSpinbox", "<MouseWheel>")

    def _build_menu(self):
        g = self._guarded
        bar = tk.Menu(self)
        fm = tk.Menu(bar, tearoff=False)
        fm.add_command(label="New catalog…", command=g(self.catalog_new), accelerator="Ctrl+Shift+N")
        fm.add_command(label="Open catalog…", command=g(self.catalog_open))
        fm.add_separator()
        fm.add_command(label="Export catalog (.zip)…", command=g(self.catalog_export))
        fm.add_command(label="Import models from a .zip…", command=g(self.catalog_import))
        fm.add_separator()
        fm.add_command(label="Catalog settings…", command=g(self.catalog_settings))
        fm.add_command(label="Show catalog folder", command=g(self.catalog_show_folder))
        fm.add_separator()
        fm.add_command(label="Open firmware file…", command=self.browse, accelerator="Ctrl+O")
        fm.add_separator()
        fm.add_command(label="Exit", command=self._on_close)
        bar.add_cascade(label="File", menu=fm)

        cm = tk.Menu(bar, tearoff=False)
        cm.add_command(label="Manage catalog…", command=self.catalog_dialog, accelerator="Ctrl+M")
        cm.add_separator()
        cm.add_command(label="Add firmware…", command=g(self.catalog_add_firmware))
        cm.add_command(label="Add current setup of this window…", command=g(self.catalog_add_current))
        cm.add_separator()
        cm.add_command(label="Update firmware of loaded model…", command=g(self.catalog_update_firmware))
        cm.add_command(label="Edit loaded model…", command=g(self.catalog_edit))
        cm.add_command(label="Update, edit or delete models…", command=self.catalog_dialog)
        cm.add_separator()
        cm.add_command(label="Find model", command=self._find_model, accelerator="Ctrl+F")
        cm.configure(postcommand=lambda: [cm.entryconfigure(
            label, state="normal" if self.active_model else "disabled")
            for label in ("Update firmware of loaded model…", "Edit loaded model…")])
        bar.add_cascade(label="Catalog", menu=cm)

        pm = tk.Menu(bar, tearoff=False)
        pm.add_command(label="Connect", command=self.toggle_connect)
        pm.add_command(label="Refresh ports", command=self.refresh_ports)
        pm.add_separator()
        pm.add_command(label="Flash target", command=self.flash_now, accelerator="F5")
        pm.add_command(label="Reset counters", command=self.reset_counters)
        pm.configure(postcommand=lambda: (
            pm.entryconfigure(0, label="Disconnect" if self.link.is_open else "Connect"),
            [pm.entryconfigure(i, state="normal" if self.link.is_open else "disabled") for i in (3, 4)]))
        bar.add_cascade(label="Programmer", menu=pm)

        hm = tk.Menu(bar, tearoff=False)
        hm.add_command(label="Keyboard shortcuts", command=lambda: messagebox.showinfo(
            APP_TITLE, "F5\tFlash target\nCtrl+O\tOpen firmware file\nCtrl+F\tFind model (type to search, ↑ ↓ "
                       "to choose, Enter to load)\nCtrl+M\tManage catalog\nCtrl+Shift+N\tNew catalog\n\nIn the catalog "
                       "window:\nCtrl+N\tAdd firmware\nCtrl / Shift + click\tSelect several models\nCtrl+A\tSelect "
                       "all\nCtrl+U\tUpdate firmware of selected\nF2\tEdit selected\nDel\tDelete selected\n"
                       "Enter\tLoad selected onto the programmer"))
        bar.add_cascade(label="Help", menu=hm)
        self.configure(menu=bar)
        self.bind("<Control-m>", lambda e: self.catalog_dialog())
        self.bind("<Control-N>", lambda e: g(self.catalog_new)())  # Ctrl+Shift+N
        self.bind("<Control-f>", lambda e: self._find_model())

    def _find_model(self):
        self.model_cb.focus_set()
        self.model_cb.select_all()
        self.model_cb.open("")

    def _fit_dialog(self, win, w, h):
        """Size a dialog, but never larger than the screen (large display scaling)."""
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        win.geometry(f"{min(w, sw - 40)}x{min(h, sh - 100)}")

    def _set_columns(self, wide):
        """Two columns side by side, or one column (status and FLASH first) on narrow windows."""
        if wide == self.layout_wide:
            return
        self.layout_wide = wide
        b = self.body
        for r in range(3):
            b.rowconfigure(r, weight=0, minsize=0)
        if wide:
            b.columnconfigure(0, weight=5, uniform="col")
            b.columnconfigure(1, weight=6, uniform="col")
            self.left_col.grid(row=0, column=0, columnspan=1, sticky="nsew", padx=(0, 8), pady=0)
            self.right_col.grid(row=0, column=1, columnspan=1, sticky="nsew", padx=(8, 0), pady=0)
            self.log_card.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(10, 0))
            b.rowconfigure(1, weight=1, minsize=self.LOG_MIN)
        else:
            b.columnconfigure(0, weight=1, uniform="")
            b.columnconfigure(1, weight=0, uniform="")
            self.right_col.grid(row=0, column=0, columnspan=2, sticky="nsew", padx=0, pady=0)
            self.left_col.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=0, pady=(10, 0))
            self.log_card.grid(row=2, column=0, columnspan=2, sticky="nsew", pady=(10, 0))
            b.rowconfigure(2, weight=1, minsize=self.LOG_MIN)

    def _fit_body(self):
        """Body as wide as the window and at least as tall; scrollbar only when it does not fit."""
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        if cw < 50:
            return
        self._set_columns(cw >= 980)
        narrow = cw < 900  # the connection controls go on their own line under the title
        if narrow != self.header_narrow:
            self.header_narrow = narrow
            self.header_title.pack_forget()
            self.header_conn.pack_forget()
            if narrow:
                self.header_title.pack(side="top", anchor="w")
                self.header_conn.pack(side="top", anchor="w", pady=(10, 0))
            else:
                self.header_title.pack(side="left")
                self.header_conn.pack(side="right")
        # The activity log may shrink to LOG_MIN to avoid scrolling (it has its own scrollbar); once the
        # page has to scroll anyway, the log gets its normal height back.
        full = self.body.winfo_reqheight()
        need = full - max(0, self.log_card.winfo_reqheight() - self.LOG_MIN)
        if need > ch + 1:
            need = full
        h = max(ch, need)
        self.canvas.itemconfigure(self.body_win, width=cw, height=h)
        self.canvas.configure(scrollregion=(0, 0, cw, h))
        if need > ch + 1:
            if not self.vbar.winfo_ismapped():
                self.vbar.pack(side="right", fill="y", before=self.canvas)
        elif self.vbar.winfo_ismapped():
            self.vbar.pack_forget()
            self.canvas.yview_moveto(0)

    def _on_wheel(self, e):
        """Mouse wheel anywhere on the page scrolls it. The log and lists scroll themselves until they reach
        their end, then the page scrolls on. Works from the pointer position, since Windows may send the
        wheel to the widget with the keyboard focus instead of the one under the pointer."""
        try:
            w = self.winfo_containing(e.x_root, e.y_root)
        except (KeyError, tk.TclError):  # pointer over a Tk-internal window (drop-down list)
            return
        if w is None:
            return
        step = -1 if e.delta > 0 else 1
        if isinstance(w, (tk.Text, tk.Listbox, ttk.Treeview)):
            first, last = w.yview()
            if (step < 0 and first > 0) or (step > 0 and last < 1):
                if w is not e.widget:  # otherwise its own binding has scrolled it
                    w.yview_scroll(3 * step, "units")
                return
        if w.winfo_toplevel() is not self or not self.vbar.winfo_ismapped():
            return  # a dialog, or the page fits the window
        self.model_cb.close()
        self.canvas.yview_scroll(3 * step, "units")

    def _build_model_card(self, parent):
        card = self._card(parent, "Product model", "2")
        card.pack(fill="x", pady=(0, 10))
        b = card.body
        row = ttk.Frame(b, style="Card.TFrame")
        row.pack(fill="x")
        self.model_var = tk.StringVar()
        self.model_btn = self._track(ttk.Button(row, text="Load model", style="Accent.TButton",
                                                command=self.select_model))
        self.model_btn.pack(side="right", padx=(8, 0))
        self.model_cb = SearchPicker(row, self.model_var, self._model_rows, self.select_model, self.select_model,
                                     font=(MONO, 13))
        self.model_cb.pack(side="left", fill="x", expand=True)
        ttk.Label(b, text="Type part of a model code, client or description to search  ·  ↓ shows the list",
                  style="Muted.TLabel").pack(anchor="w", pady=(4, 0))
        self.model_name = ttk.Label(b, text="", style="FileName.TLabel")
        self.model_name.pack(anchor="w", pady=(8, 0))
        self.model_detail = ttk.Label(b, text="", style="Muted.TLabel")
        self.model_detail.pack(anchor="w")
        self._fill_model_list()
        self._show_active_model()

    def _build_device_card(self, parent):
        card = self._card(parent, "On the programmer", action=("Refresh", self.refresh_device))
        card.pack(fill="x")
        self.device_card = card
        b = card.body
        self.family_row = row = ttk.Frame(b, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 8))
        ttk.Label(row, text="Chip family", style="Card.TLabel").pack(side="left", padx=(0, 12))
        self.family_var = tk.StringVar(value=self.family)
        self.family_btns = []
        for key, fam in FAMILIES.items():
            btn = ttk.Radiobutton(row, text=fam["label"], value=key, variable=self.family_var,
                                  style="Seg.Toolbutton", command=self.pick_family)
            btn.pack(side="left")
            self.family_btns.append(btn)
        self.family_lock = ttk.Label(row, text="", style="Muted.TLabel")
        self.family_lock.pack(side="left", padx=(12, 0))
        self.dev_name = ttk.Label(b, text="—", style="FileName.TLabel")
        self.dev_name.pack(anchor="w")
        self.dev_detail = ttk.Label(b, text="Connect to see the stored firmware.", style="Muted.TLabel")
        self.dev_detail.pack(anchor="w", pady=(2, 6))
        self.match_lbl = tk.Label(b, text="", font=(FONT, 9, "bold"), bg=C["card"], padx=8, pady=2)
        self.match_lbl.pack(anchor="w")

    def _build_slots_card(self, parent):
        """The programmer's firmware library: up to 7 images of the active family, one of them selected."""
        card = self._card(parent, "Stored firmware")
        card.pack(fill="x", pady=(10, 0))
        self.slots_card = card
        b = card.body
        self.slots_lbl = ttk.Label(b, text="Connect to see the firmware stored on the programmer.",
                                   style="Muted.TLabel")
        self.slots_lbl.pack(anchor="w", pady=(0, 6))
        cols = ("slot", "name", "size", "crc", "pass", "fail")
        self.slot_tree = tree = ttk.Treeview(b, columns=cols, show="headings", height=SLOT_MAX,
                                             selectmode="browse")
        for col, text, width, anchor, stretch in (("slot", "Slot", 54, "center", False),
                                                  ("name", "Firmware", 180, "w", True),
                                                  ("size", "Size", 84, "e", False),
                                                  ("crc", "CRC", 96, "center", False),
                                                  ("pass", "Pass", 56, "e", False),
                                                  ("fail", "Fail", 56, "e", False)):
            tree.heading(col, text=text, anchor=anchor)
            tree.column(col, width=width, minwidth=40, anchor=anchor, stretch=stretch)
        tree.tag_configure("sel", background=C["accent_soft"], foreground=C["accent_text"], font=(FONT, 10, "bold"))
        tree.tag_configure("empty", foreground=C["btn_dis_text"])
        tree.pack(fill="x")
        tree.bind("<<TreeviewSelect>>", lambda e: self._update_slot_buttons())
        tree.bind("<Double-1>", lambda e: self.slot_select() if tree.identify_row(e.y) else None)
        tree.bind("<Return>", lambda e: (self.slot_select(), "break")[1])
        tree.bind("<F2>", lambda e: self.slot_rename())
        tree.bind("<Delete>", lambda e: self.slot_delete())
        row = ttk.Frame(b, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 0))
        self.slot_select_btn = ttk.Button(row, text="Select", style="Accent.TButton", command=self.slot_select)
        self.slot_select_btn.pack(side="left")
        self.slot_rename_btn = ttk.Button(row, text="Rename…", command=self.slot_rename)
        self.slot_rename_btn.pack(side="left", padx=(6, 0))
        self.slot_reset_btn = ttk.Button(row, text="Reset counts", command=self.slot_reset_counts)
        self.slot_reset_btn.pack(side="left", padx=(6, 0))
        self.slot_delete_all_btn = ttk.Button(row, text="Delete all", command=self.slot_delete_all)
        self.slot_delete_all_btn.pack(side="right")
        self.slot_delete_btn = ttk.Button(row, text="Delete", command=self.slot_delete)
        self.slot_delete_btn.pack(side="right", padx=(0, 6))

    def _build_file_card(self, parent):
        card = self._card(parent, "Load firmware file")
        card.pack(fill="x", pady=10)
        self.file_card = card
        b = card.body
        row = ttk.Frame(b, style="Card.TFrame")
        row.pack(fill="x")
        self.path_var = tk.StringVar(value="No file selected")
        ttk.Label(row, textvariable=self.path_var, style="Card.TLabel", font=(FONT, 10, "bold")).pack(
            side="left", fill="x", expand=True)
        ttk.Button(row, text="Browse…", command=self.browse).pack(side="right")
        self.img_lbl = ttk.Label(b, text="Intel HEX (.hex) or binary (.bin) from Keil", style="Muted.TLabel")
        self.img_lbl.pack(anchor="w", pady=(2, 8))

        # Fortior: option bytes Keil sets in "Fortior C51 FICE Driver Setting" (written to 0x3FFC..0x3FFF).
        self.opt_row = row = ttk.Frame(b, style="Card.TFrame")
        ttk.Label(row, text="LVR", style="Card.TLabel").pack(side="left")
        self.lvr_var = tk.StringVar()
        lvr = ttk.Combobox(row, textvariable=self.lvr_var, width=8, state="readonly",
                           values=[n for n, _ in LVR_CHOICES] + ["custom"])
        lvr.pack(side="left", padx=(6, 14))
        self.wdt_var = tk.BooleanVar()
        ttk.Checkbutton(row, text="Watchdog enable", variable=self.wdt_var, style="Card.TCheckbutton").pack(
            side="left")
        ttk.Label(row, text="Option bytes", style="Card.TLabel").pack(side="left", padx=(14, 6))
        self.opt_var = tk.StringVar(value=self.prefs.get("opt", OPT_DEFAULT))
        ttk.Entry(row, textvariable=self.opt_var, width=10, font=(MONO, 10)).pack(side="left")
        self._opt_sync = False
        self.lvr_var.trace_add("write", lambda *a: self._opt_from_controls())
        self.wdt_var.trace_add("write", lambda *a: self._opt_from_controls())
        self.opt_var.trace_add("write", lambda *a: self._controls_from_opt())

        self.upload_row = row = ttk.Frame(b, style="Card.TFrame")
        row.pack(fill="x")
        self.upload_btn = self._track(ttk.Button(row, text="Upload to programmer", style="Accent.TButton",
                                                 command=self.upload))
        self.upload_btn.pack(side="right")
        # Which firmware slot the upload goes to: by default the slot with the same name, else the first free one.
        self.dest_box = ttk.Frame(row, style="Card.TFrame")
        self.dest_box.pack(side="right", padx=(0, 8))
        ttk.Label(self.dest_box, text="To", style="Card.TLabel").pack(side="left")
        self.dest_var = tk.StringVar(value=self.DEST_AUTO)
        self.dest_cb = self._track(ttk.Combobox(self.dest_box, textvariable=self.dest_var, width=22,
                                                state="readonly", values=[self.DEST_AUTO]))
        self.dest_cb.pack(side="left", padx=(6, 0))
        # MM32: which chip the image is for. Fortior: the CRC the chip must report.
        self.target_box = ttk.Frame(row, style="Card.TFrame")
        ttk.Label(self.target_box, text="For chip", style="Card.TLabel").pack(side="left")
        self.target_var = tk.StringVar(value=self.prefs.get("target", "ANY"))
        self.target_cb = self._track(ttk.Combobox(self.target_box, textvariable=self.target_var, width=14,
                                                  state="readonly", values=["ANY"]))
        self.target_cb.pack(side="left", padx=8)
        self.crc_lbl = ttk.Label(row, text="", style="Muted.TLabel")
        self.up_prog = ttk.Progressbar(b, maximum=100)
        self.up_prog.pack(fill="x", pady=(10, 0))
        self._controls_from_opt()

    # ---- Fortior option bytes <-> LVR / watchdog controls
    def _opt_bytes(self):
        """The 4 option bytes from the entry, or None when it is not 8 hex digits."""
        text = self.opt_var.get().strip().replace(" ", "")
        if not re.fullmatch(r"[0-9A-Fa-f]{8}", text):
            return None
        return bytearray(bytes.fromhex(text))

    def _opt_from_controls(self):
        if self._opt_sync:
            return
        opt = self._opt_bytes() or bytearray(bytes.fromhex(OPT_DEFAULT))
        lvr = dict(LVR_CHOICES).get(self.lvr_var.get())
        if lvr is not None:
            opt[1] = (opt[1] & ~LVR_MASK & 0xFF) | lvr
        opt[2] = (opt[2] | WDT_BIT) if self.wdt_var.get() else (opt[2] & ~WDT_BIT & 0xFF)
        self._opt_sync = True
        self.opt_var.set(opt.hex().upper())
        self._opt_sync = False
        self._update_crc()

    def _controls_from_opt(self):
        if self._opt_sync:
            return
        opt = self._opt_bytes()
        self._opt_sync = True
        if opt:
            names = {v: n for n, v in LVR_CHOICES}
            self.lvr_var.set(names.get(opt[1] & LVR_MASK, "custom"))
            self.wdt_var.set(bool(opt[2] & WDT_BIT))
        self._opt_sync = False
        self._update_crc()

    def _update_crc(self):
        if not hasattr(self, "crc_lbl") or self.family != "fortior":
            return
        opt = self._opt_bytes()
        if opt is None:
            self.crc_lbl.configure(text="Option bytes must be 8 hex digits, e.g. 00F000FF")
        elif self.image:
            self.crc_lbl.configure(text=f"Expected chip CRC 0x{chip_crc(self.image[2], opt.hex()):04X}")
        else:
            self.crc_lbl.configure(text="")
        if hasattr(self, "match_lbl"):
            self._update_match()

    def _build_settings_card(self, parent):
        card = self._card(parent, "Programmer settings")
        card.pack(fill="both", expand=True)
        self.settings_card = card
        b = card.body
        b.columnconfigure(1, weight=1)

        # Rows that only apply to some families: family -> widgets to grid / grid_remove.
        # `family` is one family key or a tuple of them.
        self.family_rows = {key: [] for key in FAMILIES}

        def owners(family):
            return (family,) if isinstance(family, str) else family or ()

        def label(row, text, family=None):
            lbl = ttk.Label(b, text=text, style="Card.TLabel")
            lbl.grid(row=row, column=0, sticky="w", padx=(0, 18), pady=3)
            for fam in owners(family):
                self.family_rows[fam].append(lbl)

        def cell(row, family=None):
            f = ttk.Frame(b, style="Card.TFrame")
            f.grid(row=row, column=1, sticky="w", pady=3)
            for fam in owners(family):
                self.family_rows[fam].append(f)
            return f

        def seg(row, text, var, options, family=None):
            label(row, text, family)
            f = cell(row, family)
            for value, opt in options:
                self._track(ttk.Radiobutton(f, text=opt, value=value, variable=var, width=17,
                                            style="Seg.Toolbutton")).pack(side="left")

        self.mode_var = tk.StringVar(value="button")
        self.erase_var = tk.StringVar(value="chip")
        seg(0, "Start flashing by", self.mode_var, [("button", "Button press"), ("auto", "Auto-detect board")])
        seg(1, "Erase", self.erase_var, [("chip", "Full chip"), ("pages", "Only image pages")], "mm32")
        seg(1, "Erase", self.erase_var, [("chip", "Full chip"), ("blocks", "Only image blocks")], "renesas")

        label(2, "After programming")
        checks = cell(2)
        self.verify_var = tk.BooleanVar(value=True)
        self.run_var = tk.BooleanVar(value=True)
        self.protect_var = tk.BooleanVar(value=False)
        self.verify_chk = self._track(ttk.Checkbutton(checks, text="Verify", variable=self.verify_var,
                                                      style="Card.TCheckbutton"))
        self.verify_chk.pack(side="left", padx=(0, 16))
        self._track(ttk.Checkbutton(checks, text="Run firmware", variable=self.run_var,
                                    style="Card.TCheckbutton")).pack(side="left", padx=(0, 16))
        self.protect_chk = self._track(ttk.Checkbutton(checks, text="Read-protect", variable=self.protect_var,
                                                       style="Card.TCheckbutton"))
        self.protect_chk.pack(side="left", padx=(0, 16))
        self.reset_var = tk.BooleanVar(value=True)
        self.reset_chk = self._track(ttk.Checkbutton(checks, text="Use RES pin", variable=self.reset_var,
                                                     style="Card.TCheckbutton"))

        def number(row, text, var, lo, hi, step, hint, family=None):
            label(row, text, family)
            f = cell(row, family)
            self._track(ttk.Spinbox(f, from_=lo, to=hi, increment=step, width=7, textvariable=var)).pack(
                side="left")
            ttk.Label(f, text=hint, style="Muted.TLabel").pack(side="left", padx=(10, 0))

        self.swdelay_var = tk.StringVar(value="0")
        self.speed_var = tk.StringVar(value="100")
        self.settle_var = tk.StringVar(value="500")
        number(3, "SWD clock delay", self.swdelay_var, 0, 250, 1, "0 = fastest; raise for long wires",
               ("mm32", "renesas"))
        number(3, "FICE timing", self.speed_var, 50, 1000, 10, "% of emulator timing; raise (e.g. 200) for long wires",
               "fortior")
        number(4, "Auto-detect settle", self.settle_var, 0, 10000, 100, "ms to wait after a board is detected")

        tk.Frame(b, bg=C["border"], height=1).grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 6))
        foot = ttk.Frame(b, style="Card.TFrame")
        foot.grid(row=6, column=0, columnspan=2, sticky="ew")
        self.saved_lbl = tk.Label(foot, text="", bg=C["card"], fg=C["muted"], font=(FONT, 9, "bold"),
                                  wraplength=230, justify="left")
        self.saved_lbl.pack(side="left")
        self.save_btn = ttk.Button(foot, text="Save to programmer", style="Accent.TButton", command=self.save_settings)
        self.save_btn.pack(side="right")
        self.revert_btn = ttk.Button(foot, text="Undo changes", command=self.revert_settings)
        self.revert_btn.pack(side="right", padx=(0, 8))

        self._saved_settings = None
        self.setting_vars = {"mode": self.mode_var, "verify": self.verify_var, "run": self.run_var,
                             "settle": self.settle_var, "erase": self.erase_var, "protect": self.protect_var,
                             "swdelay": self.swdelay_var, "speed": self.speed_var, "reset": self.reset_var}
        for var in self.setting_vars.values():
            var.trace_add("write", lambda *a: self._update_settings_state())

    def _build_status_card(self, parent):
        outer = tk.Frame(parent, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        outer.pack(fill="x")
        self.banner = tk.Frame(outer, bg=C["idle_soft"])
        self.banner.pack(fill="x")
        self.state_lbl = tk.Label(self.banner, text="Not connected", bg=C["idle_soft"], fg=C["muted"],
                                  font=(FONT, 24, "bold"), anchor="w")
        self.state_lbl.pack(fill="x", padx=18, pady=(14, 0))
        self.result_lbl = tk.Label(self.banner, text="", bg=C["idle_soft"], fg=C["muted"], font=(FONT, 10),
                                   anchor="w", justify="left", wraplength=560)
        self.result_lbl.pack(fill="x", padx=18, pady=(2, 12))
        inner = ttk.Frame(outer, style="Card.TFrame", padding=(18, 12, 18, 14))
        inner.pack(fill="x")
        self.prog = ttk.Progressbar(inner, maximum=100)
        self.prog.pack(fill="x")
        self.flash_btn = self._track(ttk.Button(inner, text="⚡  FLASH TARGET", style="Flash.TButton",
                                                command=self.flash_now))
        self.flash_btn.pack(fill="x", pady=(12, 4))
        self.flash_hint = ttk.Label(inner, text="", style="Muted.TLabel")
        self.flash_hint.pack(anchor="w")

    def _build_counter_card(self, parent):
        card = self._card(parent, "Production counters  ·  all firmware", action=("Reset counters",
                                                                                  self.reset_counters))
        card.pack(fill="x", pady=10)
        b = card.body
        for c in range(4):
            b.columnconfigure(c, weight=1, uniform="cnt")

        def tile(col, title, fg, bg):
            f = tk.Frame(b, bg=bg)
            f.grid(row=0, column=col, sticky="nsew", padx=4)
            tk.Label(f, text=title, bg=bg, fg=fg, font=(FONT, 9, "bold")).pack(pady=(8, 0))
            lbl = tk.Label(f, text="0", bg=bg, fg=fg, font=(FONT, 26, "bold"))
            lbl.pack(pady=(0, 6))
            return lbl

        self.pass_lbl = tile(0, "PASS", C["ok_text"], C["ok_soft"])
        self.fail_lbl = tile(1, "FAIL", C["err_text"], C["err_soft"])
        self.total_lbl = tile(2, "TOTAL", C["text"], C["idle_soft"])
        self.yield_lbl = tile(3, "YIELD", C["accent_text"], C["accent_soft"])
        self.slot_count_lbl = ttk.Label(b, text="", style="Muted.TLabel")
        self.slot_count_lbl.grid(row=1, column=0, columnspan=4, sticky="w", padx=4, pady=(8, 0))
        self.counts = (0, 0, None, None, None)

    def _build_tools_card(self, parent):
        card = self._card(parent, "Target tools")
        card.pack(fill="both", expand=True)
        self.tools_body = card.body
        for c in range(3):
            self.tools_body.columnconfigure(c, weight=1)

    def _build_tool_buttons(self):
        for btn in self.tool_btns:
            self.conn_widgets.remove(btn)
            btn.destroy()
        if self.family == "mm32":
            items = [("Identify board", self.identify), ("Detect chip", self.detect),
                     ("Reset target", self.reset_target), ("Chip table…", self.chips_dialog),
                     ("Erase chip", self.erase_chip), ("Unlock (remove RDP)", self.unlock)]
        else:  # Fortior, Renesas
            items = [("Identify board", self.identify), ("Detect chip", self.detect),
                     ("Reset & run target", self.reset_target), ("Erase chip", self.erase_chip)]
        self.tool_btns = []
        for i, (txt, fn) in enumerate(items):
            btn = self._track(ttk.Button(self.tools_body, text=txt, command=fn))
            btn.grid(row=i // 3, column=i % 3, sticky="ew", padx=3, pady=3)
            self.tool_btns.append(btn)

    def _build_log(self, parent):
        card = self._card(parent, "Activity log")
        self.log_card = card  # placed by _set_columns
        b = card.body
        self.cmdrow = cmdrow = ttk.Frame(b, style="Card.TFrame")
        cmdrow.pack(side="bottom", fill="x", pady=(6, 0))
        ttk.Label(cmdrow, text="Command", style="Muted.TLabel").pack(side="left")
        self.cmd_var = tk.StringVar()
        cmd_entry = self._track(ttk.Entry(cmdrow, textvariable=self.cmd_var, font=(MONO, 9)))
        cmd_entry.pack(side="left", fill="x", expand=True, padx=6)
        cmd_entry.bind("<Return>", lambda e: self.send_raw())
        self._track(ttk.Button(cmdrow, text="Send", command=self.send_raw)).pack(side="left")
        self.log = tk.Text(b, height=7, font=(MONO, 9), state="disabled", wrap="none", relief="flat",
                           bg=C["log_bg"], fg=C["text"], padx=8, pady=6, highlightthickness=0,
                           insertbackground=C["text"], selectbackground=C["accent"])
        sb = ttk.Scrollbar(b, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.log.tag_configure("err", foreground=C["err_text"])
        self.log.tag_configure("ok", foreground=C["ok_text"])
        self.log.tag_configure("dim", foreground=C["muted"])
        self.log.tag_configure("time", foreground=C["log_time"])

    # ================================================================ helpers
    def write_log(self, text, tag=None):
        self.log.configure(state="normal")
        self.log.insert("end", f"{dt.datetime.now():%H:%M:%S}  ", "time")
        self.log.insert("end", f"{text}\n", tag)
        self.log.see("end")
        self.log.configure(state="disabled")

    def run_bg(self, title, fn, *args, quiet=False):
        """Run a blocking link operation off the UI thread."""
        if not self.link.is_open:
            if not quiet:
                messagebox.showwarning(APP_TITLE, "Connect to the programmer first.")
            return
        if self.busy:
            if not quiet:
                messagebox.showinfo(APP_TITLE, "Another operation is still running.")
            return
        self.busy = True

        def worker():
            try:
                fn(*args)
            except Exception as e:  # noqa: BLE001 - report everything to the user
                self.ui_q.put(("error", f"{title}: {e}"))
            finally:
                self.ui_q.put(("idle", None))

        threading.Thread(target=worker, daemon=True).start()

    def call(self, fn, *args, **kwargs):
        """Schedule fn on the UI thread from a worker."""
        self.ui_q.put(("call", (fn, args, kwargs)))

    def _set_banner(self, title, msg="", kind="idle"):
        bg, fg = {"idle": (C["idle_soft"], C["text"]), "busy": (C["accent_soft"], C["accent_text"]),
                  "ok": (C["ok_soft"], C["ok_text"]), "err": (C["err_soft"], C["err_text"]),
                  "off": (C["idle_soft"], C["muted"])}[kind]
        for w in (self.banner, self.state_lbl, self.result_lbl):
            w.configure(bg=bg)
        self.state_lbl.configure(text=title, fg=fg)
        self.result_lbl.configure(text=msg, fg=fg if kind in ("ok", "err") else C["muted"])
        self.prog.configure(style={"ok": "Ok.Horizontal.TProgressbar",
                                   "err": "Err.Horizontal.TProgressbar"}.get(kind, "Horizontal.TProgressbar"))

    def _update_flash_hint(self):
        if not self.link.is_open:
            self.flash_hint.configure(text="Connect the programmer first.")
        elif self.dev_info.get("img") != "1" and self.slots_supported and self.slot_head.get("used"):
            self.flash_hint.configure(text="No firmware selected — select one under Stored firmware, or load a "
                                           "model.")
        elif self.dev_info.get("img") != "1":
            self.flash_hint.configure(text="No firmware on the programmer yet — load a model or upload a file.")
        elif (self._saved_settings or {}).get("mode") == "auto":
            self.flash_hint.configure(text="Auto-detect is on: place a board on the fixture and it is flashed "
                                           "automatically.  F5 flashes now.")
        else:
            self.flash_hint.configure(text="Press FLASH (F5) or the button on the programmer.")

    def _update_enabled(self):
        on = self.link.is_open and not self.device_busy
        for w in self.conn_widgets:
            try:
                if isinstance(w, ttk.Combobox):
                    w.state(["!disabled", "readonly"] if on else ["disabled"])
                else:
                    w.state(["!disabled"] if on else ["disabled"])
            except tk.TclError:
                pass
        for btn in self.family_btns:
            btn.state(["disabled"] if self.device_busy else ["!disabled"])
        self._update_upload_button()
        self._update_settings_state()
        self._update_slot_buttons()

    # ================================================================ chip family
    def pick_family(self):
        """The user picked a family: switch the programmer (if connected), then the UI."""
        fam = self.family_var.get()
        if fam == self.family:
            return
        if not self.link.is_open:
            self._show_family(fam)
            return
        if self.busy or self.device_busy:
            self.family_var.set(self.family)
            return
        if self.slot_head.get("used"):  # the programmer holds firmware of the current family only
            self.family_var.set(self.family)
            self._family_refused(fam)
            return

        def work():
            try:
                self.link.request(f"SET family {fam}")
            except LinkError as e:
                self.call(self.family_var.set, self.family)
                if "delete them first" in str(e):
                    self._read_device()  # the slot list is out of date: it was empty a moment ago
                    self.call(self.after, 100, self._family_refused, fam, str(e))  # once this worker is done
                    return
                raise
            except Exception:
                self.call(self.family_var.set, self.family)
                raise
            self.ui_q.put(("log", (f"Chip family set to {FAMILIES[fam]['name']}", "ok")))
            self._read_device()
        self.run_bg("Chip family", work)

    def _family_refused(self, fam, reason=None):
        """The programmer keeps firmware of one chip family: offer to delete it all and switch."""
        self.family_var.set(self.family)
        if reason:
            self.write_log(f"Chip family not changed: {reason}", "err")
        used = self.slot_head.get("used") or "some"
        cur = FAMILIES[self.family]["name"]
        if not messagebox.askyesno(
                APP_TITLE, f"The programmer holds {used} {cur} firmware(s). It stores firmware of one chip family "
                           f"only, so the family cannot change while firmware is stored.\n\nDelete ALL stored "
                           f"firmware and switch to {FAMILIES[fam]['name']}?\n\nThis cannot be undone.",
                icon="warning", default="no"):
            return

        def work():
            self.link.request("DELETE all")
            self.ui_q.put(("log", (f"All stored {cur} firmware deleted", "ok")))
            self.link.request(f"SET family {fam}")
            self.ui_q.put(("log", (f"Chip family set to {FAMILIES[fam]['name']}", "ok")))
            self._read_device()
        self.run_bg("Chip family", work)

    def _show_family(self, fam):
        """Show the widgets, settings and file of a family."""
        self.family = fam
        self.family_var.set(fam)
        self.prefs["family"] = fam
        save_prefs(self.prefs)
        self._update_header()
        mm32 = fam == "mm32"
        self.opt_row.pack_forget()
        self.crc_lbl.pack_forget()
        self.target_box.pack_forget()
        if mm32:
            self.target_box.pack(side="left")
            self.img_lbl.configure(text="Intel HEX (.hex) or binary (.bin) from Keil")
        elif fam == "fortior":
            self.opt_row.pack(fill="x", pady=(0, 8), before=self.upload_row)
            self.crc_lbl.pack(side="left")
            self.img_lbl.configure(text="Intel HEX (.hex) from Keil (C51)")
        else:
            self.img_lbl.configure(text="S-record (.srec / .mot) or Intel HEX (.hex) from e2 studio")
        # A row can belong to several families: show it if the active family owns it.
        shown = set(self.family_rows[fam])
        for widgets in self.family_rows.values():
            for w in widgets:
                if w in shown:
                    w.grid()
                else:
                    w.grid_remove()
        self.protect_chk.pack_forget()
        self.reset_chk.pack_forget()
        if mm32:
            self.protect_chk.pack(side="left", padx=(0, 16))
        elif fam == "renesas":
            self.reset_chk.pack(side="left", padx=(0, 16))
        self.verify_chk.configure(text="Verify (chip CRC)" if fam == "fortior" else "Verify")
        self._build_tool_buttons()

        # The selected file belongs to a family; load this family's last one.
        self.image = None
        self.path_var.set("No file selected")
        last = self.prefs["files"].get(fam)
        if last and os.path.exists(last):
            self._load_file(last, quiet=True)
        self._update_crc()
        self._update_match()
        self._update_enabled()

    # ================================================================ connection
    def refresh_ports(self):
        ports = sorted((p for p in serial.tools.list_ports.comports() if not is_bluetooth_port(p)),
                       key=lambda p: p.device)
        values = [f"{p.device} - {p.description}" for p in ports]
        self.port_cb["values"] = values
        want = self.prefs.get("port")
        current = self.port_var.get()
        if current not in values:
            match = next((v for v in values if want and v.startswith(want + " ")), None)
            self.port_var.set(match or (values[0] if values else ""))
        if not values:
            self.port_var.set("")
            self.hint_lbl.configure(text="No serial port found. Plug in the programmer's USB cable, then press ⟳.")

    def toggle_connect(self):
        if self.link.is_open:
            self.link.close()
            self._set_connected(False)
            return
        port = self.port_var.get().split(" - ")[0]
        if not port:
            messagebox.showwarning(APP_TITLE, "Select the programmer's COM port first.")
            return
        try:
            self.link.open(port, int(self.baud_var.get()))
        except Exception as e:
            messagebox.showerror(APP_TITLE, f"Cannot open {port}:\n{e}\n\nIs another program (serial monitor, "
                                            f"PlatformIO upload) using the port?")
            return
        self.prefs.update(port=port, baud=int(self.baud_var.get()))
        save_prefs(self.prefs)
        self.conn_btn.configure(text="Connecting…", style="Accent.TButton")
        self.conn_btn.state(["disabled"])
        self.run_bg("Connect", self._handshake)

    def _handshake(self):
        time.sleep(0.3)
        ver = None
        for _ in range(3):
            try:
                ver = self.link.request("PING", timeout=1.5)
                break
            except LinkError:
                pass
        if ver is None:
            self.call(self._connect_failed)
            raise LinkError("the programmer did not answer. Check the COM port and baud rate "
                            "(the firmware uses 460800).")
        if not ver.startswith("FLASHER "):
            self.call(self._connect_failed)
            raise LinkError(f"the programmer runs old firmware ({ver}). Upload the current firmware "
                            f"with PlatformIO first.")
        self.ui_q.put(("log", (f"Connected to {ver}", "ok")))
        self.call(self._set_connected, True)
        self._read_device()

    def _read_device(self, chips=None):
        """(worker) Read INFO, the firmware library (LIST) and the MM32 chip table, and show them.
        chips: an MM32 chip table already read (skips CHIPS)."""
        info = parse_kv(self.link.request("INFO"))
        if chips is None and info.get("family") == "mm32":
            chips = parse_chips(self.link.request("CHIPS"))
        self.call(self._apply_device_info, info, chips, self._read_list())

    def _read_list(self):
        """(worker) The firmware library as (header, slots), or False when the programmer firmware has none."""
        if self.slots_supported is False:
            return False
        try:
            return parse_list(self.link.request("LIST"))
        except LinkError as e:
            if "no reply" in str(e):
                raise
            return False  # "@ERR LIST unknown command": firmware before 3.0 (one image only)

    def _refresh_soon(self, delay=150):
        """Re-read INFO and LIST quietly once the link is free (library changed, maybe from the web UI)."""
        if self._refresh_after is not None or not self.link.is_open:
            return

        def go():
            self._refresh_after = None
            if not self.link.is_open:
                return
            if self.busy or self.device_busy:
                self._refresh_soon(300)
                return
            self.run_bg("Refresh", self._read_device, quiet=True)
        self._refresh_after = self.after(delay, go)

    def _connect_failed(self):
        self.link.close()
        self._set_connected(False)

    def refresh_device(self):
        self.run_bg("Refresh", self._read_device, quiet=True)

    def _set_connected(self, on):
        self.conn_btn.state(["!disabled"])
        self.port_cb.state(["disabled"] if on else ["!disabled", "readonly"])
        self.baud_cb.state(["disabled"] if on else ["!disabled", "readonly"])
        self.refresh_btn.state(["disabled"] if on else ["!disabled"])
        if on:
            self.conn_btn.configure(text="Disconnect", style="TButton")
            self.status_pill.configure(text="●  Connected", bg=C["pill_on_bg"], fg=C["pill_on_fg"])
            self.hint.pack_forget()
            self._set_banner("Ready", "Programmer connected.", "idle")
        else:
            self.device_busy = False
            self.conn_btn.configure(text="Connect", style="Accent.TButton")
            self.status_pill.configure(text="●  Disconnected", bg=C["pill_off_bg"], fg=C["pill_off_fg"])
            if not self.hint.winfo_ismapped():
                self.hint.pack(fill="x", after=self.header)
            self._set_banner("Not connected", "Connect the programmer to begin.", "off")
            self.dev_info = {}
            self._saved_settings = None
            self.dev_name.configure(text="—")
            self.dev_detail.configure(text="Connect to see the stored firmware.")
            self.match_lbl.configure(text="", bg=C["card"])
            self.slots, self.slot_head, self.slots_supported = {}, {}, None
            self._fill_slots()
            self.slot_count_lbl.configure(text="")
        self._update_enabled()

    def _pulse(self):
        """Gently pulse the Connect button while disconnected so it is the obvious first step."""
        if not self.link.is_open and "disabled" not in self.conn_btn.state():
            self.pulse_on = not self.pulse_on
            self.conn_btn.configure(style="Pulse.TButton" if self.pulse_on else "Accent.TButton")
        self.after(700, self._pulse)

    def _apply_device_info(self, info, chips=None, listing=None):
        """Show INFO. listing: the LIST result as (header, slots), False for firmware without a library,
        None when not read this time."""
        fam = info.get("family", self.family)
        if fam in FAMILIES and fam != self.family:
            self._show_family(fam)  # the programmer decides; it may have been switched from the web UI
        old = self.dev_info
        self.dev_info = info
        if listing is False:
            self.slots_supported = False
            self.slots, self.slot_head = {}, {}
        elif listing:
            self.slots_supported = True
            self.slot_head, self.slots = listing
        elif self.slots_supported and "slots" in info:
            self.slot_head["used"] = int(info.get("slots", 0))
            self.slot_head["sel"] = int(info.get("slot", self.slot_head.get("sel", 0)))
            if self.slot_head["used"] != len(self.slots) or (self.slot_head["sel"] or 1) not in (self.slots or {1: 0}):
                self._refresh_soon()  # the list shown is out of date
        self._fill_slots()
        if chips is not None:
            self.chips = chips
            names = ["ANY"] + [c["name"] for c in chips]
            self.target_cb["values"] = names
            if self.target_var.get() not in names:
                self.target_var.set("ANY")

        if info.get("img") == "1":
            name = info.get("name", "-")
            size = f"{int(info.get('size', 0)):,} bytes"
            if self.family == "mm32":
                what = f"{size} @ {info.get('base')}   ·   CRC {info.get('crc')}   ·   for {info.get('target')}"
                log = f"{size}, CRC {info.get('crc')}, for {info.get('target')}"
            elif self.family == "renesas":
                layout = describe_ra_layout({"cf": int(info.get("cf", 0)), "df": int(info.get("df", 0))})
                what = f"{size}   ·   {layout}   ·   CRC {info.get('crc')}"
                log = f"{size}, {layout}, CRC {info.get('crc')}"
            else:
                what = f"{size}   ·   options {info.get('opt')}   ·   chip CRC {info.get('chipcrc')}"
                log = f"{size}, options {info.get('opt')}, chip CRC {info.get('chipcrc')}"
            slot = info.get("slot")
            if self.slots_supported and slot and slot != "0":
                what = f"slot {slot}   ·   {what}"
            self.dev_name.configure(text=name if name != "-" else "(unnamed image)")
            self.dev_detail.configure(text=f"{what}   ·   fw {info.get('fw')}")
            if (old.get("name"), old.get("crc"), old.get("slot")) != (name, info.get("crc"), slot):
                where = f" (slot {slot})" if self.slots_supported and slot else ""
                self.write_log(f"Programmer uses {name}{where} for {FAMILIES[self.family]['name']} ({log})")
        elif self.slots_supported and self.slot_head.get("used"):
            n = self.slot_head["used"]
            self.dev_name.configure(text="No firmware selected")
            self.dev_detail.configure(text=f"{n} firmware{'s' if n > 1 else ''} stored — select one under "
                                           f"Stored firmware, or load a product model.")
        else:
            self.dev_name.configure(text="No firmware stored")
            self.dev_detail.configure(text=f"No {FAMILIES[self.family]['name']} image yet. Load a product model, "
                                           f"or a firmware file in engineer mode.")
        self._match_active_model()  # the image name tells which catalog model it is (Model.image_name)

        if "mode" in info:
            self._saved_settings = {k: info.get(k, SETTING_DEFAULTS[k]) for k in self._setting_keys()}
            self._show_settings(self._saved_settings)
        try:
            sp = int(info["spass"]) if "spass" in info else None
            sf = int(info["sfail"]) if "sfail" in info else None
            slot = int(info["slot"]) if "slot" in info and sp is not None else None
            self._set_counts(int(info.get("pass", 0)), int(info.get("fail", 0)), slot, sp, sf)
        except ValueError:
            pass
        self._update_family_lock()
        self._update_match()
        self._update_enabled()

    def _set_counts(self, p, f, slot=None, sp=None, sf=None):
        """Totals in the tiles; the selected firmware's own counters (firmware 3.x) on the line below."""
        self.counts = (p, f, slot, sp, sf)
        self.pass_lbl.configure(text=str(p))
        self.fail_lbl.configure(text=str(f))
        self.total_lbl.configure(text=str(p + f))
        self.yield_lbl.configure(text=f"{100.0 * p / (p + f):.0f}%" if p + f else "–")
        if sp is None:
            self.slot_count_lbl.configure(text="")
            return
        if slot and slot in self.slots:  # keep the list's numbers in step with the event
            s = self.slots[slot]
            if (s["pass"], s["fail"]) != (sp, sf):
                s["pass"], s["fail"] = sp, sf
                self._fill_slots()
        if not slot:
            self.slot_count_lbl.configure(text="Selected firmware: none")
            return
        name = self.slots.get(slot, {}).get("name") or self.dev_info.get("name", "")
        yld = f"{100.0 * sp / (sp + sf):.0f}%" if sp + sf else "–"
        self.slot_count_lbl.configure(text=f"Selected firmware  ·  slot {slot}  {name}:   PASS {sp}   ·   FAIL {sf}"
                                           f"   ·   TOTAL {sp + sf}   ·   YIELD {yld}")

    def _update_family_lock(self):
        used = self.slot_head.get("used") if self.slots_supported else 0
        self.family_lock.configure(text=f"🔒  locked while {used} firmware{'s are' if used > 1 else ' is'} stored"
                                   if used else "")

    # ================================================================ firmware library (slots)
    def _slot_label(self, n):
        s = self.slots.get(n)
        return f"Slot {n}  ·  {s['name'] or '(unnamed)'}" if s else f"Slot {n}  ·  empty"

    def _fill_slots(self):
        """Show the library in the Stored firmware card (and the upload destinations)."""
        if not hasattr(self, "dest_box"):  # still building the window
            return
        tree = self.slot_tree
        if self.slots_supported is False:  # programmer firmware before 3.0: one image, no library
            if self.slots_card.winfo_manager():
                self.slots_card.pack_forget()
            self.dest_box.pack_forget()
            return
        if not self.slots_card.winfo_manager():
            self.slots_card.pack(fill="x", pady=(10, 0), after=self.device_card)
        if not self.dest_box.winfo_manager():
            self.dest_box.pack(side="right", padx=(0, 8), after=self.upload_btn)
        keep = tree.selection()
        tree.delete(*tree.get_children())
        head = self.slot_head
        n_max = head.get("max") or SLOT_MAX
        sel = head.get("sel", 0)
        for n in range(1, n_max + 1):
            s = self.slots.get(n)
            if s:
                vals = ("▶ " + str(n) if n == sel else str(n), s["name"] or "(unnamed)", f"{s['size']:,}",
                        f"0x{s['crc']:08X}", s["pass"], s["fail"])
                tags = ("sel",) if n == sel else ()
            else:
                vals = (str(n), "empty" if self.slots_supported else "", "", "", "", "")
                tags = ("empty",)
            tree.insert("", "end", iid=str(n), values=vals, tags=tags)
        keep = [i for i in keep if tree.exists(i)]
        if keep:
            tree.selection_set(keep)
        if not self.slots_supported:
            self.slots_lbl.configure(text="Connect to see the firmware stored on the programmer.")
        else:
            used = head.get("used", len(self.slots))
            fam = FAMILIES.get(head.get("family") or self.family, {}).get("name", self.family)
            free = head.get("free", 0)
            self.slots_lbl.configure(text=f"{used} / {n_max} slots used   ·   {free / 1024:,.0f} KB free   ·   "
                                          f"{fam}   ·   double-click to select the firmware FLASH programs")
        self.dest_cb["values"] = [self.DEST_AUTO] + [self._slot_label(n) for n in range(1, n_max + 1)]
        if self.dest_var.get() != self.DEST_AUTO:
            m = re.match(r"Slot (\d+)", self.dest_var.get())
            self.dest_var.set(self._slot_label(int(m.group(1))) if m and int(m.group(1)) <= n_max
                              else self.DEST_AUTO)
        self._update_slot_buttons()

    def _picked_slot(self):
        sel = self.slot_tree.selection()
        return int(sel[0]) if sel else None

    def _update_slot_buttons(self):
        if not hasattr(self, "slot_select_btn"):
            return
        on = self.link.is_open and not self.device_busy and bool(self.slots_supported)
        n = self._picked_slot()
        full = on and n in self.slots
        self.slot_select_btn.state(["!disabled"] if full and n != self.slot_head.get("sel") else ["disabled"])
        for btn in (self.slot_rename_btn, self.slot_reset_btn, self.slot_delete_btn):
            btn.state(["!disabled"] if full else ["disabled"])
        self.slot_delete_all_btn.state(["!disabled"] if on and self.slots else ["disabled"])

    def _slot_op(self, title, cmd, log, after=None):
        """Send one library command off the UI thread, then re-read the programmer."""
        def work():
            self.link.request(cmd)
            self.ui_q.put(("log", (log, "ok")))
            self._read_device(chips=(self.chips or None) if self.family == "mm32" else None)
            if after:
                self.call(after)
        self.run_bg(title, work)

    def _slot_ready(self):
        """The slot picked in the list, if it holds firmware and the programmer is free."""
        n = self._picked_slot()
        if n is None or n not in self.slots or not self.link.is_open or self.device_busy:
            return None
        return n

    def slot_select(self):
        n = self._slot_ready()
        if n is None or n == self.slot_head.get("sel"):
            return
        name = self.slots[n]["name"]
        self._slot_op("Select firmware", f"SELECT {n}", f"Selected slot {n}: {name}",
                      after=lambda: self._set_banner(f"✓  {name} selected", f"Slot {n}.  Place a board and press "
                                                                            f"FLASH.", "ok"))

    def slot_rename(self):
        n = self._slot_ready()
        if n is None:
            return
        old = self.slots[n]["name"]
        name = self._ask_text("Rename firmware", f"New name for slot {n}  ({old or 'unnamed'}).\nSpaces and ':' "
                                                 f"become '_'; at most 47 characters.", old)
        if name is None:
            return
        name = device_name(name.strip())
        if not name or name == old:
            return
        if any(s["name"] == name for k, s in self.slots.items() if k != n):
            if not messagebox.askyesno(APP_TITLE, f"Slot {next(k for k, s in self.slots.items() if s['name'] == name)}"
                                                  f" is already called {name}. Uploads by name replace the first of "
                                                  f"them.\n\nUse the name anyway?"):
                return
        self._slot_op("Rename firmware", f"RENAME {n} {name}", f"Slot {n} renamed: {old} → {name}")

    def slot_reset_counts(self):
        n = self._slot_ready()
        if n is None:
            return
        s = self.slots[n]
        if messagebox.askyesno(APP_TITLE, f"Reset the PASS / FAIL counts of slot {n} ({s['name']})?\n\n"
                                          f"PASS {s['pass']}  ·  FAIL {s['fail']}.  The totals stay."):
            self._slot_op("Reset counts", f"RESETCNT {n}", f"Counts of slot {n} ({s['name']}) reset")

    def slot_delete(self):
        n = self._slot_ready()
        if n is None:
            return
        s = self.slots[n]
        extra = ("\n\nIt is the selected firmware: FLASH has nothing to program until another one is selected."
                 if n == self.slot_head.get("sel") else "")
        if messagebox.askyesno(APP_TITLE, f"Delete slot {n} ({s['name']}, {s['size']:,} bytes) from the "
                                          f"programmer?{extra}", icon="warning", default="no"):
            self._slot_op("Delete firmware", f"DELETE {n}", f"Slot {n} ({s['name']}) deleted")

    def slot_delete_all(self):
        if not self.slots or not self.link.is_open or self.device_busy:
            return
        n = len(self.slots)
        if messagebox.askyesno(APP_TITLE, f"Delete ALL {n} firmware{'s' if n > 1 else ''} stored on the "
                                          f"programmer?\n\nThis cannot be undone.", icon="warning", default="no"):
            self._slot_op("Delete all firmware", "DELETE all", f"All {n} stored firmwares deleted")

    def _ask_text(self, title, prompt, value=""):
        """Small dark dialog asking for one line of text. Returns it, or None if cancelled."""
        win = tk.Toplevel(self)
        win.title(title)
        win.configure(bg=C["card"])
        win.transient(self)
        win.resizable(False, False)
        body = ttk.Frame(win, style="Card.TFrame", padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=title, style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(body, text=prompt, style="Muted.TLabel", justify="left").pack(anchor="w", pady=(4, 10))
        var = tk.StringVar(value=value)
        entry = ttk.Entry(body, textvariable=var, width=44, font=(MONO, 10))
        entry.pack(fill="x")
        result = []

        def ok():
            result.append(var.get())
            win.destroy()
        btns = ttk.Frame(body, style="Card.TFrame")
        btns.pack(fill="x", pady=(14, 0))
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(btns, text="OK", style="Accent.TButton", command=ok).pack(side="right", padx=6)
        win.bind("<Return>", lambda e: ok())
        win.bind("<Escape>", lambda e: win.destroy())
        entry.focus_set()
        entry.select_range(0, "end")
        win.grab_set()
        self.wait_window(win)
        return result[0] if result else None

    def _stored_crc(self):
        try:
            return int(self.dev_info.get("crc", "0"), 16) if self.dev_info.get("img") == "1" else None
        except ValueError:
            return None

    def _same_data(self):
        return bool(self.image) and self._stored_crc() == self.image[3]

    def _same_opt(self):
        """Fortior: the stored option bytes equal the ones entered. Always true for MM32."""
        if self.family != "fortior":
            return True
        opt = self._opt_bytes()
        return opt is not None and self.dev_info.get("opt", "").upper() == opt.hex().upper()

    def _update_match(self):
        if not self.link.is_open or not self.image or self._stored_crc() is None:
            self.match_lbl.configure(text="", bg=C["card"])
        elif self._same_data() and self._same_opt():
            self.match_lbl.configure(text="✓  Same as the file selected below", bg=C["ok_soft"], fg=C["ok_text"])
        elif self._same_data():
            self.match_lbl.configure(text="⚠  Same file, but different option bytes — press Apply options",
                                     bg=C["warn_soft"], fg=C["warn"])
        else:
            other = next((n for n, s in sorted(self.slots.items()) if s["crc"] == self.image[3]), None)
            text = (f"⚠  The file selected below is stored in slot {other}, but not selected — double-click it "
                    f"under Stored firmware" if other else
                    "⚠  Different from the file selected below — upload it to store it")
            self.match_lbl.configure(text=text, bg=C["warn_soft"], fg=C["warn"])
        self._update_upload_button()

    def _update_upload_button(self):
        if self._same_data() and self._same_opt():
            self.upload_btn.configure(text="Upload again", style="TButton")
        elif self._same_data():
            self.upload_btn.configure(text="Apply options", style="Accent.TButton")
        else:
            self.upload_btn.configure(text="Upload to programmer", style="Accent.TButton")
        if not self.image or (self.family == "fortior" and self._opt_bytes() is None):
            self.upload_btn.state(["disabled"])
        elif self.link.is_open and not self.device_busy:
            self.upload_btn.state(["!disabled"])

    # ================================================================ image
    def browse(self):
        start = os.path.dirname(self.prefs.get("last_file", "")) or None
        path = filedialog.askopenfilename(
            title="Select firmware", initialdir=start,
            filetypes=[("Firmware", "*.hex *.ihx *.srec *.mot *.s19 *.s28 *.s37 *.bin"), ("All files", "*.*")])
        if path:
            self._load_file(path)

    def _load_file(self, path, quiet=False):
        try:
            base, data, layout = load_image(path, self.family)
        except Exception as e:
            if not quiet:
                messagebox.showerror(APP_TITLE, f"Cannot load image for {FAMILIES[self.family]['name']}:\n{e}")
            return
        crc = zlib.crc32(data)
        self.image = (path, base, data, crc)
        self.image_layout = layout
        self.path_var.set(os.path.basename(path))
        if self.family == "mm32":
            span = f"0x{base:08X} – 0x{base + len(data) - 1:08X}"
        elif self.family == "renesas":
            span = describe_ra_layout(layout)
        else:
            span = f"0x0000 – 0x{len(data) - 1:04X}"
        self.img_lbl.configure(text=f"{len(data):,} bytes   ·   {span}   ·   CRC 0x{crc:08X}   ·   "
                                    f"{os.path.dirname(path)}")
        self.prefs["files"][self.family] = path
        save_prefs(self.prefs)
        self.write_log(f"Selected {os.path.basename(path)} ({len(data):,} bytes, {span})")
        self._update_crc()
        self._update_match()
        self._update_enabled()

    def upload(self):
        if not self.image:
            messagebox.showwarning(APP_TITLE, "Select a firmware file first.")
            return
        if self.dev_info.get("family") != self.family:
            messagebox.showerror(APP_TITLE, "The programmer is set to another chip family. Press Refresh.")
            return
        path, base, data, crc = self.image
        if self.family == "mm32":
            target = self.target_var.get() or "ANY"
            chip = next((c for c in self.chips if c["name"] == target), None)
            if chip and base + len(data) > FLASH_BASE + chip["kb"] * 1024:
                messagebox.showerror(APP_TITLE,
                                     f"Image ({len(data):,} bytes) does not fit {target} ({chip['kb']} KB).")
                return
            self.prefs["target"] = target
            fields = f"0x{base:08X} {target}"
        elif self.family == "renesas":
            fields = f"{self.image_layout['cf']} {self.image_layout['df']}"
        else:
            opt = self._opt_bytes()
            if opt is None:
                messagebox.showerror(APP_TITLE, "Option bytes must be 8 hex digits, e.g. 00F000FF.")
                return
            fields = opt.hex().upper()
            self.prefs["opt"] = fields
            if self._same_data() and not self._same_opt():
                def work():
                    info = self.link.request(f"OPT {fields}")
                    self.ui_q.put(("log", (f"Option bytes set to {fields}", "ok")))
                    self.call(self._apply_device_info, parse_kv(info))
                save_prefs(self.prefs)
                self.run_bg("Apply options", work)
                return
        name = self._file_image_name(path)
        slot = self._upload_slot(name)
        if slot is None:
            return
        save_prefs(self.prefs)
        self.run_bg("Upload", self._upload_worker, path, data, fields, name, None, slot)

    @staticmethod
    def _file_image_name(path):
        return device_name(os.path.basename(path)[:40])

    def _upload_slot(self, name):
        """The slot an upload of `name` goes to: 0 = the programmer decides (the slot with the same name, else
        the first free one), n = that slot. None when the user cancels or nothing is free."""
        if not self.slots_supported:
            return 0
        m = re.match(r"Slot (\d+)", self.dest_var.get())
        if m:
            n = int(m.group(1))
            s = self.slots.get(n)
            if s and s["name"] != name and not messagebox.askyesno(
                    APP_TITLE, f"Slot {n} holds {s['name'] or '(unnamed)'} ({s['size']:,} bytes, PASS {s['pass']} / "
                               f"FAIL {s['fail']}).\n\nReplace it with {name}?", icon="warning", default="no"):
                return None
            return n
        if any(s["name"] == name for s in self.slots.values()):
            return 0  # replaces the firmware with the same name
        n_max = self.slot_head.get("max") or SLOT_MAX
        if len(self.slots) >= n_max:
            messagebox.showerror(APP_TITLE, f"All {n_max} firmware slots on the programmer are used.\n\nDelete one "
                                            f"under Stored firmware, or choose a slot to overwrite next to the "
                                            f"upload button.")
            return None
        return 0

    def _upload_worker(self, path, data, fields, name=None, chips=None, slot=0):
        """fields: the family part of BEGIN (MM32 "<base> <target>", Fortior "<option bytes>",
        Renesas "<code flash bytes> <data flash bytes>"). name: stored image name (default: file name).
        slot: firmware slot to write (0: the slot with the same name, else the first free one)."""
        name = name or self._file_image_name(path)
        crc = zlib.crc32(data)
        try:
            reply = self.link.request(f"BEGIN {'slot=%d ' % slot if slot else ''}{len(data)} 0x{crc:08X} "
                                      f"{fields} {name}")
        except LinkError as e:
            if "slots are used" in str(e):
                raise LinkError(f"all firmware slots on the programmer are used. Delete one under Stored "
                                f"firmware (or upload to a chosen slot), then try again.") from None
            raise
        into = parse_kv(reply).get("slot")
        if into:
            self.ui_q.put(("log", (f"Uploading {name} to slot {into}", "dim")))
        t0 = time.time()
        try:
            for off in range(0, len(data), CHUNK):
                self.link.request(f"DATA {off} {data[off:off + CHUNK].hex()}", timeout=3)
                self.ui_q.put(("upload", min(100, (off + CHUNK) * 100 // len(data))))
            info = self.link.request("END", timeout=5)
        except Exception:
            try:
                self.link.request("ABORT")
            except LinkError:
                pass
            raise
        self.ui_q.put(("log", (f"Uploaded {name}: {len(data):,} bytes in {time.time() - t0:.1f}s, "
                               f"CRC 0x{crc:08X} verified ({fields})", "ok")))
        if self.slots_supported:
            self._read_device(chips=(self.chips if chips is None else chips) or None)  # INFO and the new LIST
        else:
            self.call(self._apply_device_info, parse_kv(info), self.chips if chips is None else chips)

    # ================================================================ settings
    def _setting_keys(self):
        return COMMON_SETTINGS + FAMILIES[self.family]["settings"]

    def _current_settings(self):
        """The active family's settings as shown, in the programmer's text form."""
        out = {}
        for key in self._setting_keys():
            var = self.setting_vars[key]
            if isinstance(var, tk.BooleanVar):
                out[key] = str(int(var.get()))
            elif key in ("mode", "erase"):
                out[key] = var.get()
            else:
                try:
                    out[key] = str(int(var.get()))
                except ValueError:
                    out[key] = SETTING_DEFAULTS[key]
        return out

    def _show_settings(self, st):
        self.suppress_set = True
        try:
            for key, value in st.items():
                var = self.setting_vars[key]
                var.set(value == "1" if isinstance(var, tk.BooleanVar) else value)
        finally:
            self.suppress_set = False
        self._update_settings_state()

    def _changed_settings(self):
        if not self._saved_settings:
            return {}
        cur = self._current_settings()
        return {k: v for k, v in cur.items() if self._saved_settings.get(k) != v}

    def _update_settings_state(self):
        if self.suppress_set:
            return
        self._update_flash_hint()
        changed = self._changed_settings()
        ready = self.link.is_open and not self.device_busy and self._saved_settings is not None
        if not ready:
            self.saved_lbl.configure(text="Connect to view and change the programmer settings.", fg=C["muted"])
        elif changed:
            n = len(changed)
            self.saved_lbl.configure(text=f"●  {n} unsaved change{'s' if n > 1 else ''}", fg=C["warn"])
        else:
            self.saved_lbl.configure(text="✓  Saved on the programmer", fg=C["ok_text"])
        for btn in (self.save_btn, self.revert_btn):
            btn.state(["!disabled"] if ready and changed else ["disabled"])

    def save_settings(self):
        changed = self._changed_settings()
        if not changed:
            return

        def work():
            for key, value in changed.items():
                self.link.request(f"SET {key} {value}")
            info = parse_kv(self.link.request("INFO"))
            self.ui_q.put(("log", ("Settings saved: " + ", ".join(f"{k}={v}" for k, v in changed.items()), "ok")))
            self.call(self._apply_device_info, info, self.chips)

        self.run_bg("Save settings", work)

    def revert_settings(self):
        if self._saved_settings:
            self._show_settings(self._saved_settings)

    def _safe(self, fn, title):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            self.ui_q.put(("log", (f"{title}: {e}", "err")))

    # ================================================================ tools
    def flash_now(self):
        if self.device_busy:
            return
        if self.link.is_open and self.dev_info.get("img") != "1":
            if self.slots_supported and self.slot_head.get("used"):
                messagebox.showinfo(APP_TITLE, "No firmware is selected. Select one under Stored firmware "
                                               "(double-click it), or load a product model.")
            else:
                messagebox.showinfo(APP_TITLE, "The programmer has no firmware yet. Upload one first.")
            return
        self.run_bg("Flash", lambda: self.link.request("FLASH"))

    def detect(self):
        def work():
            info = parse_kv(self.link.request("DETECT", timeout=10))
            if "part" in info:  # Renesas
                known = info.get("part") != "UNKNOWN"
                msg = (f"{info.get('part')}  ·  {info.get('flash')} KB code flash  ·  UID {info.get('uid')}  ·  "
                       f"SWD delay {info.get('swdelay')}  ·  via RES: {'yes' if info.get('reset') == '1' else 'no'}")
                self.ui_q.put(("log", (f"Detected {msg}  (access window {info.get('aws')}-{info.get('awe')})",
                                       "ok" if known else "err")))
                self.call(self._set_banner, "Chip detected" if known else "Unknown part number", msg,
                          "ok" if known else "err")
                return
            if "devid" not in info:  # Fortior
                msg = f"{info.get('chip')}  ·  ID {info.get('id')}  ·  FICE timing {info.get('speed')}%"
                self.ui_q.put(("log", (f"Detected {msg}", "ok")))
                self.call(self._set_banner, "Chip detected", msg, "ok")
                return
            self.last_detect = info
            msg = (f"{info.get('chip')}  ·  DEV_ID {info.get('devid')}  ·  UID {info.get('uid', '-')}  ·  "
                   f"{info.get('flash')} KB flash  ·  "
                   f"read-protected: {'yes' if info.get('protected') == '1' else 'no'}  ·  "
                   f"SWD delay {info.get('swdelay')}")
            self.ui_q.put(("log", (f"Detected {msg}", "ok")))
            kind = "err" if info.get("chip") == "UNKNOWN" else "ok"
            self.call(self._set_banner, "Chip detected" if kind == "ok" else "Unknown chip", msg, kind)
            if kind == "err":
                self.call(self._ask_identify, info.get("devid", ""))

        self.run_bg("Detect", work)

    # ---- identify: which firmware is on this board? (reads only, nothing is written)
    def _signature(self, m):
        """What the chip reports for model m: ("crc32", base, length, crc) or ("chipcrc", crc16). Cached."""
        cache = self.__dict__.setdefault("_sig_cache", {})
        key = (m.file, m.file_crc, m.settings)
        if key not in cache:
            base, data, layout = load_image(cat.firmware_path(self.catalog_dir, m), m.family)
            if m.family == "fortior":
                cache[key] = ("chipcrc", chip_crc(data, m.settings_dict().get("opt", OPT_DEFAULT)))
            elif m.family == "renesas":  # code flash only: the firmware may rewrite its data flash
                cache[key] = ("crc32", 0, layout["cf"], zlib.crc32(data[:layout["cf"]])) if layout["cf"] else None
            else:
                cache[key] = ("crc32", base, len(data), zlib.crc32(data))
        return cache[key]

    def _ident_request(self, args):
        try:
            return parse_kv(self.link.request(f"IDENT {args}".strip(), timeout=30))
        except LinkError as e:
            if "unknown command" in str(e):
                raise LinkError("the programmer firmware is too old for Identify. Upload firmware 2.2.0 or "
                                "newer with PlatformIO.") from None
            raise

    def _flash_history(self, uid):
        """flash_log*.csv rows of this chip ID, oldest first."""
        rows = []
        if not uid or uid == "-":
            return rows
        for path in glob.glob(os.path.join(os.path.dirname(LOG_CSV), "flash_log*.csv")):
            try:
                with open(path, newline="") as f:
                    rows += [r for r in csv.DictReader(f) if (r.get("chip_id") or "").upper() == uid.upper()]
            except OSError:
                pass
        return sorted(rows, key=lambda r: r.get("timestamp", ""))

    def identify(self):
        fam = self.family

        def work():
            self.call(self._set_banner, "Identifying board…", "Reading the chip. Nothing is written.", "busy")
            sigs, broken = [], []
            for m in self.models:
                if m.family == fam:
                    try:
                        sig = self._signature(m)
                        if sig:
                            sigs.append((m, sig))
                    except Exception:  # noqa: BLE001 - a missing / changed file must not stop the check
                        broken.append(m.model)
            info, crcs = {}, {}
            if fam == "fortior":
                info = self._ident_request("")
                chip = int(info.get("chipcrc", "-1"), 16)
                matches = [m for m, s in sigs if s[1] == chip]
            else:
                by_base = {}
                for m, s in sigs:
                    by_base.setdefault(s[1], set()).add(s[2])
                if not by_base:
                    by_base = {FLASH_BASE if fam == "mm32" else 0: set()}
                for base, lens in by_base.items():
                    lens = sorted(lens)
                    for i in range(0, max(len(lens), 1), 60):  # keep each command line short
                        part = self._ident_request(f"0x{base:08X} " + " ".join(map(str, lens[i:i + 60])))
                        info = info or part
                        for item in filter(None, part.get("crcs", "").split(",")):
                            n, crc = item.split(":")
                            crcs[(base, int(n))] = int(crc, 16)
                matches = [m for m, s in sigs if crcs.get((s[1], s[2])) == s[3]]
            history = self._flash_history(info.get("uid"))
            self.call(self._show_identity, fam, info, matches, len(sigs), broken, history)

        self.run_bg("Identify", work)

    def _show_identity(self, fam, info, matches, checked, broken, history):
        name = FAMILIES[fam]["name"]
        uid = info.get("uid", "-")
        chip = info.get("chip", name)
        lines = [f"{chip}  ·  UID {uid}" if uid != "-" else f"{chip}  ·  no unique ID"]
        if matches:
            names = ", ".join(f"{m.model} v{m.version}" + (f" ({m.client})" if m.client else "") for m in matches)
            title, kind = f"✓  {matches[0].model}  v{matches[0].version}", "ok"
            lines.append(f"Firmware on the chip: {names}" + ("   (same image)" if len(matches) > 1 else ""))
        elif info.get("protected") == "1":
            title, kind = "Read-protected chip", "idle"
            lines.append("The flash cannot be read back; only the flash log can tell what was programmed.")
        else:
            title, kind = "No catalog firmware matches", "err"
            lines.append(f"The flash matches none of the {checked} {name} models in the catalog "
                         f"(blank chip, another version, or firmware from elsewhere).")
        if history:
            last = history[-1]
            what = f"{last.get('model')} v{last.get('version')}" if last.get("model") else last.get("image", "?")
            lines.append(f"Flash log: {len(history)} entr{'y' if len(history) == 1 else 'ies'}, last "
                         f"{last.get('timestamp', '').replace('T', ' ')}  {last.get('result')}  {what}")
        elif uid != "-":
            lines.append("Flash log: this chip was never flashed at this station.")
        if broken:
            lines.append(f"Not checked (file missing or changed): {', '.join(broken[:5])}"
                         + (" …" if len(broken) > 5 else ""))
        if not matches and history and info.get("protected") == "1":
            title = f"Read-protected  ·  log says {what}"
        self._set_banner(title, "\n".join(lines), kind)
        for i, line in enumerate([title] + lines):
            self.write_log(("Identify: " if i == 0 else "    ") + line, "ok" if kind == "ok" and i < 2 else None)

    def reset_target(self):
        def work():
            self.link.request("RESET", timeout=10)
            self.ui_q.put(("log", ("Target reset" if self.family == "mm32" else
                                   "Target reset and released — the firmware runs", "ok")))  # Fortior, Renesas
        self.run_bg("Reset", work)

    def erase_chip(self):
        question = {"mm32": "Mass-erase the connected target?",
                    "renesas": "Erase the whole code flash and data flash of the connected target?"}.get(
            self.family, "Erase the whole flash of the connected target?")
        if messagebox.askyesno(APP_TITLE, question):
            def work():
                self.link.request("ERASE", timeout=15)
                self.ui_q.put(("log", ("Target erased", "ok")))
            self.run_bg("Erase", work)

    def unlock(self):
        if messagebox.askyesno(APP_TITLE, "Remove read protection?\n\nThis ERASES the whole target flash. "
                                          "Power-cycle the target afterwards."):
            def work():
                msg = self.link.request("UNLOCK", timeout=20)
                self.ui_q.put(("log", (f"Unlock: {msg}", "ok")))
            self.run_bg("Unlock", work)

    def send_raw(self):
        """Send a raw protocol command (e.g. 'READ 0x08000000 16', 'FICE A P D15 S3 R X') and log the reply."""
        cmd = self.cmd_var.get().strip()
        if not cmd:
            return
        self.cmd_var.set("")
        self.write_log(f"> {cmd}", "dim")

        def work():
            reply = self.link.request(cmd, timeout=20)
            self.ui_q.put(("log", (reply or "OK", "ok")))
        self.run_bg(cmd.split()[0].upper(), work)

    def reset_counters(self):
        extra = " (the totals and the counts of every stored firmware)" if self.slots_supported else ""
        if messagebox.askyesno(APP_TITLE, f"Reset PASS / FAIL counters on the programmer{extra}?"):
            def work():
                self.link.request("RESETCNT")
                if self.slots_supported:
                    self._read_device(chips=self.chips or None)  # the per-firmware counts in the list
            self.run_bg("Reset counters", work)

    def _update_header(self):
        f = FAMILIES[self.family]
        self.header_sub.configure(text=f"{f['name']}  ·  {f['iface']} production flasher  ·  ESP8266")

    # ================================================================ product models (catalog)
    def _load_catalog(self):
        self.project = cat.load_project(self.catalog_dir)
        try:
            self.models = cat.load(self.catalog_dir)
        except Exception as e:  # noqa: BLE001
            self.models = []
            self.after(300, self.write_log, f"Cannot read the firmware catalog in {self.catalog_dir}: {e}", "err")
        self.title(f"{APP_TITLE}  —  {self.project.name}")

    def _fill_model_list(self):
        self.model_labels = {m.label(): m for m in self.models}  # drop-down text -> model
        if self.active_model and self.active_model.label() not in self.model_labels:
            self.active_model = None  # deleted or edited in the catalog
        if hasattr(self, "model_cb"):
            self.model_cb.current = self.active_model
            if self.model_var.get() and self.model_var.get() not in self.model_labels:
                self.model_var.set(self.active_model.label() if self.active_model else "")

    def _search_models(self, text):
        """Catalog models matching what was typed, best first: exact code, code starts with it, code or
        client_code contains it, then client or description contains it."""
        text = text.strip()
        if not text:
            return sorted(self.models, key=cat.sort_key)
        if text in self.model_labels:  # the label of the model shown in the field
            text = self.model_labels[text].model
        text = text.lower()
        key = cat.normalize(text)
        ranked = []
        for m in self.models:
            full = cat.normalize(f"{m.client}_{m.model}") if m.client else m.key
            if m.key == key or full == key:
                rank = 0
            elif m.key.startswith(key) or full.startswith(key):
                rank = 1
            elif key in m.key or key in full:
                rank = 2
            elif text in m.description.lower() or text in m.client.lower():
                rank = 3
            else:
                continue
            ranked.append((rank, cat.sort_key(m), m))
        return [m for _, _, m in sorted(ranked, key=lambda r: r[:2])]

    def _model_rows(self, text):
        return [(m.label(), m) for m in self._search_models(text)]

    def _match_active_model(self):
        info = self.dev_info
        self.active_model = next((m for m in self.models if info.get("img") == "1" and m.family == self.family
                                  and m.image_name() == info.get("name")), None)
        self.model_cb.current = self.active_model
        if self.active_model and self.focus_get() is not self.model_cb.entry:
            self.model_var.set(self.active_model.label())  # show the model the programmer holds
        self._show_active_model()

    def _show_active_model(self):
        if not hasattr(self, "model_name"):
            return
        m = self.active_model
        if m:
            self.model_name.configure(text=f"{m.model}   v{m.version}" if m.version else m.model)
            parts = [f"client {m.client}" if m.client else "", m.description, FAMILIES[m.family]["name"]]
            if m.chip and m.chip != "ANY":
                parts.append(m.chip)
            parts.append(m.settings or "default settings")
            self.model_detail.configure(text="   ·   ".join(p for p in parts if p))
        elif not self.models:
            self.model_name.configure(text=f"“{self.project.name}” has no models yet")
            self.model_detail.configure(text="Catalog → Add firmware to add models, File → New catalog to start "
                                             "another one, or File → Open catalog to open a saved .zip.")
        elif self.link.is_open and self.dev_info.get("img") == "1":
            self.model_name.configure(text="Scan or type a model code")
            self.model_detail.configure(text=f"The programmer holds {self.dev_info.get('name')}, which is not a "
                                             f"catalog model.")
        else:
            self.model_name.configure(text="Scan or type a model code")
            self.model_detail.configure(text=f"{len(self.models)} models in “{self.project.name}”  ·  "
                                             f"{self.catalog_dir}")
        if hasattr(self, "flash_hint"):
            self._update_flash_hint()

    def select_model(self, code=None):
        """Load a product model from the catalog onto the programmer (barcode scan / Enter / pick).
        code: a Model, a model code or a drop-down label; None takes the text in the model field."""
        if isinstance(code, cat.Model):
            code = code.label()
        raw = code if code is not None else self.model_var.get()
        picked = getattr(self, "model_labels", {}).get(raw)  # chosen from the drop-down
        text = picked.model if picked else raw.strip()
        if not text:
            self.model_cb.focus_set()
            self.model_cb.open("")
            return
        m = picked or cat.find(self.models, text)
        if not m:
            hits = self._search_models(text)
            m = hits[0] if len(hits) == 1 else None  # typed part of a code that only one model has
        if not m:
            self._set_banner("Unknown model", f"'{text}' is not in the firmware catalog "
                                              f"({len(self.models)} models).", "err")
            self.write_log(f"Unknown model code '{text}'", "err")
            self.bell()
            self.model_cb.select_all()
            return
        if not self.link.is_open:
            messagebox.showwarning(APP_TITLE, "Connect to the programmer first.")
            return
        if self.busy or self.device_busy:
            messagebox.showinfo(APP_TITLE, "Wait for the current operation to finish.")
            return
        try:
            path = cat.firmware_path(self.catalog_dir, m)
            base, data, layout = load_image(path, m.family)
        except Exception as e:  # noqa: BLE001
            self._set_banner("Cannot load model", str(e), "err")
            self.write_log(f"{m.model}: {e}", "err")
            self.bell()
            return
        self.model_var.set(m.label())  # the field shows the model being loaded; typing or a scan replaces it
        self.model_cb.select_all()
        wipe = False
        if self.slots_supported and self.slots:
            if self.dev_info.get("family") != m.family:
                # The programmer keeps firmware of one chip family only.
                cur = FAMILIES.get(self.dev_info.get("family"), {}).get("name", self.dev_info.get("family"))
                n = len(self.slots)
                if not messagebox.askyesno(
                        APP_TITLE, f"{m.model} is a {FAMILIES[m.family]['name']} model, but the programmer holds "
                                   f"{n} {cur} firmware{'s' if n > 1 else ''}, and it stores one chip family "
                                   f"only.\n\nDelete ALL stored firmware and load {m.model}?\n\nThis cannot be "
                                   f"undone.", icon="warning", default="no"):
                    return
                wipe = True
            elif (len(self.slots) >= (self.slot_head.get("max") or SLOT_MAX)
                  and not any(s["name"] == m.image_name() for s in self.slots.values())):
                messagebox.showerror(APP_TITLE, f"All firmware slots on the programmer are used, and none holds "
                                                f"{m.model}.\n\nDelete one under Stored firmware, then load the "
                                                f"model again.")
                return
        self._set_banner(f"Loading {m.model}…", m.description, "busy")
        self.run_bg(f"Load {m.model}", self._model_worker, m, path, base, data, layout, wipe)

    def _model_worker(self, m, path, base, data, layout, wipe=False):
        try:
            if wipe:
                self.link.request("DELETE all")
                self.ui_q.put(("log", ("All stored firmware deleted (other chip family)", "ok")))
            self._load_model(m, path, base, data, layout)
        except Exception as e:
            self.call(self._set_banner, f"✕  {m.model} not loaded", str(e), "err")
            self.call(self.refresh_device)
            raise

    def _load_model(self, m, path, base, data, layout):
        """(worker) Switch family, upload the image unless already stored, apply the model's settings."""
        if self.dev_info.get("family") != m.family:
            self.link.request(f"SET family {m.family}")
        info = parse_kv(self.link.request("INFO"))
        chips = parse_chips(self.link.request("CHIPS")) if m.family == "mm32" else None
        st = m.settings_dict()
        if m.family == "mm32":
            target = m.chip or "ANY"
            if target != "ANY":
                chip = next((c for c in chips if c["name"] == target), None)
                if not chip:
                    raise LinkError(f"the programmer's chip table has no {target} (model {m.model}).")
                if base + len(data) > FLASH_BASE + chip["kb"] * 1024:
                    raise LinkError(f"the image ({len(data):,} bytes) does not fit {target} ({chip['kb']} KB).")
            fields = f"0x{base:08X} {target}"
        elif m.family == "renesas":
            fields = f"{layout['cf']} {layout['df']}"
        else:
            fields = st.get("opt", OPT_DEFAULT).upper()
        name = m.image_name()
        crc = zlib.crc32(data)
        slot = 0
        listing = self._read_list()
        if listing:
            # Library (firmware 3.x): a slot holding this exact image is selected instead of uploaded again.
            head, slots = listing
            slot = next((n for n, s in sorted(slots.items()) if s["name"] == name and s["crc"] == crc), 0)
            if slot and slot != head.get("sel"):
                info = parse_kv(self.link.request(f"SELECT {slot}"))
                self.ui_q.put(("log", (f"{m.model}: already stored in slot {slot} — selected it", "ok")))
            elif not slot and len(slots) >= head.get("max", SLOT_MAX) and not any(
                    s["name"] == name for s in slots.values()):
                raise LinkError("all firmware slots on the programmer are used. Delete one under Stored firmware, "
                                "then load the model again.")
        try:
            stored_crc = int(info.get("crc", ""), 16)
        except ValueError:
            stored_crc = None
        stored = (info.get("img") == "1" and info.get("name") == name and stored_crc == crc
                  and (m.family != "mm32" or info.get("target") == fields.split()[1]))
        if not stored:
            # into the slot found above (other MM32 target), else the same-name slot or the first free one
            self._upload_worker(path, data, fields, name=name, chips=chips, slot=slot)
        elif m.family == "fortior" and info.get("opt", "").upper() != fields:
            self.link.request(f"OPT {fields}")
        changed = []
        for key, value in st.items():
            if key != "opt" and info.get(key) != value:
                self.link.request(f"SET {key} {value}")
                changed.append(f"{key}={value}")
        if changed:
            self.ui_q.put(("log", (f"{m.model} settings applied: {', '.join(changed)}", "ok")))
        info = parse_kv(self.link.request("INFO"))
        self.call(self._apply_device_info, info, chips, self._read_list() if listing is not False else False)
        how = ("Firmware loaded onto the programmer" if not stored else
               f"Already stored in slot {slot} — selected" if slot and listing and slot != listing[0].get("sel")
               else "Already on the programmer")
        self.call(self._model_ready, m, path, how)

    def _model_ready(self, m, path, how):
        if m.family == "mm32":
            self.target_var.set(m.chip or "ANY")
        elif m.family == "fortior":
            self.opt_var.set(m.settings_dict().get("opt", OPT_DEFAULT).upper())
        self._load_file(path, quiet=True)
        self.active_model = m
        self.model_cb.current = m
        self.model_var.set(m.label())
        self.prefs["model"] = m.model
        save_prefs(self.prefs)
        self._show_active_model()
        self._set_banner(f"✓  {m.model} ready", f"{how}.  Place a board and press FLASH.", "ok")
        self.write_log(f"Model {m.model} v{m.version} ready ({m.description})", "ok")
        self.model_cb.focus_set()
        self.model_cb.select_all()

    def _model_form(self, parent, title, summary, code="", client="", description="", version="", settings=None,
                    family=None, ok_text="Save model"):
        """Ask for model code, client prefix, description and version (and the settings, when editing a model
        of `family`). Returns a tuple, or None if cancelled."""
        win = tk.Toplevel(parent)
        win.title(title)
        win.configure(bg=C["card"])
        win.transient(parent)
        win.resizable(False, False)
        body = ttk.Frame(win, style="Card.TFrame", padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=title, style="CardTitle.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(body, text=summary, style="Muted.TLabel", justify="left").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(4, 12))
        vars_ = []
        rows = [("Model code", code, "as printed on the product label / barcode"),
                ("Client prefix", client, "optional, e.g. wt"),
                ("Description", description, "e.g. Ceiling fan, teak, white"),
                ("Firmware version", version, "e.g. 1.1.3")]
        if settings is not None:
            rows.append(("Settings", settings, "key=value, for " + FAMILIES[family]["name"] + ": " +
                         ", ".join(cat.MODEL_SETTINGS[family])))
        for i, (lbl, value, hint) in enumerate(rows):
            ttk.Label(body, text=lbl, style="Card.TLabel").grid(row=2 + 2 * i, column=0, sticky="w", padx=(0, 12))
            var = tk.StringVar(value=value)
            entry = ttk.Entry(body, textvariable=var, width=42)
            entry.grid(row=2 + 2 * i, column=1, sticky="w", pady=(4, 0))
            ttk.Label(body, text=hint, style="Muted.TLabel").grid(row=3 + 2 * i, column=1, sticky="w")
            vars_.append(var)
            if i == 0:
                entry.focus_set()
        result = []

        def ok():
            values = tuple(v.get().strip() for v in vars_)
            code_, client_, desc, ver = values[:4]
            if not code_ or not ver:
                messagebox.showerror(APP_TITLE, "Enter the model code and the firmware version.", parent=win)
                return
            if "_" in client_ or " " in client_:
                messagebox.showerror(APP_TITLE, "The client prefix cannot contain '_' or spaces.", parent=win)
                return
            if settings is not None:
                try:
                    cat.check_settings(family, cat.parse_settings(values[4]))
                except ValueError as e:
                    messagebox.showerror(APP_TITLE, f"Settings: {e}", parent=win)
                    return
            result.append(values)
            win.destroy()

        btns = ttk.Frame(body, style="Card.TFrame")
        btns.grid(row=20, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(btns, text=ok_text, style="Accent.TButton", command=ok).pack(side="right", padx=6)
        win.bind("<Escape>", lambda e: win.destroy())
        win.bind("<Return>", lambda e: ok())
        win.grab_set()
        self.wait_window(win)
        return result[0] if result else None

    def _check_image(self, path, fam, chip):
        """Raise ValueError unless the file is a valid image for the family (and fits the MM32 chip)."""
        try:
            base, data, _ = load_image(path, fam)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"not a valid {FAMILIES[fam]['name']} image: {e}") from None
        if fam == "mm32" and chip and chip != "ANY":
            c = next((c for c in self.chips if c["name"] == chip), None)
            if c and base + len(data) > FLASH_BASE + c["kb"] * 1024:
                raise ValueError(f"{len(data):,} bytes do not fit {chip} ({c['kb']} KB)")

    def _bulk_plan(self, paths, fam, chip, settings):
        """Check bulk import files. Returns rows (file, client, model, version, result, kind) and the
        (Model, path) to add. kind: new / update / same / skip / error."""
        rows, best, clash = [], {}, set()
        for path in paths:
            fname = os.path.basename(path)
            parsed = cat.parse_filename(path)
            if not parsed:
                rows.append([fname, "", "", "", "name is not <client>_<model>_v<version>", "error"])
                continue
            client, model, version = parsed
            try:
                self._check_image(path, fam, chip)
            except ValueError as e:
                rows.append([fname, client, model, version, str(e), "error"])
                continue
            row = [fname, client, model, version, "", "new", path]
            rows.append(row)
            key = cat.normalize(model)
            if key in best and best[key][1].lower() != client.lower():
                # Two clients with one model code: a scan could not tell them apart, so import neither.
                row[4], row[5] = f"model code also selected for client {best[key][1]}", "error"
                clash.add(key)
                continue
            if key in best:  # several versions of one model: the newest wins
                old = best[key]
                newer, older = (row, old) if cat.version_key(version) > cat.version_key(old[3]) else (old, row)
                older[4], older[5] = f"skipped: v{newer[3]} of this model is also selected", "skip"
                best[key] = newer
            else:
                best[key] = row
        items = []
        for key, row in best.items():
            fname, client, model, version, _, _, path = row
            if key in clash:
                row[4], row[5] = "model code also selected for another client", "error"
                continue
            old = cat.find(self.models, model)
            crc = f"{cat.file_crc(path):08X}"
            if old and old.client and old.client.lower() != client.lower():
                row[4], row[5] = f"model code already used by client {old.client} (v{old.version})", "error"
                continue
            if old and cat.same_entry(old, client, fam, chip, version, settings, crc):
                row[4], row[5] = "unchanged (already in the catalog)", "same"
                continue
            if old and cat.version_key(version) < cat.version_key(old.version):
                row[4], row[5] = f"skipped: the catalog has newer v{old.version}", "skip"
                continue
            if old:
                change = f"v{old.version} → v{version}" if old.version != version else "same version, new file/settings"
                if old.family != fam:
                    change += f" (was {old.family})"
                row[4], row[5] = f"update: {change}", "update"
            else:
                row[4] = "new model"
            items.append((cat.Model(model=model, client=client, description=old.description if old else "",
                                    family=fam, chip=chip, version=version, settings=settings), path))
        return [r[:6] for r in rows], items

    def _bulk_preview(self, parent, paths, fam, chip, settings, summary, on_done):
        rows, items = self._bulk_plan(paths, fam, chip, settings)
        win = tk.Toplevel(parent)
        win.title("Bulk import")
        win.configure(bg=C["card"])
        win.transient(parent)
        self._fit_dialog(win, 900, 520)
        body = ttk.Frame(win, style="Card.TFrame", padding=14)
        body.pack(fill="both", expand=True)
        counts = {k: sum(1 for r in rows if r[5] == k) for k in ("new", "update", "same", "skip", "error")}
        ttk.Label(body, text=f"{len(paths)} files   ·   {counts['new']} new   ·   {counts['update']} updated   ·   "
                             f"{counts['same']} unchanged   ·   {counts['skip']} skipped   ·   {counts['error']} with "
                             f"problems", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(body, text=summary, style="Muted.TLabel", justify="left").pack(anchor="w", pady=(4, 8))
        frame = ttk.Frame(body, style="Card.TFrame")
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=("file", "client", "model", "version", "result"), show="headings")
        for col, txt, w in (("file", "File", 240), ("client", "Client", 60), ("model", "Model code", 140),
                            ("version", "Version", 70), ("result", "Result", 360)):
            tree.heading(col, text=txt)
            tree.column(col, width=w, anchor="w")
        tree.tag_configure("error", foreground=C["err_text"])
        tree.tag_configure("skip", foreground=C["warn"])
        tree.tag_configure("same", foreground=C["muted"])
        tree.tag_configure("new", foreground=C["ok_text"])
        tree.tag_configure("update", foreground=C["accent_text"])
        order = {"error": 0, "skip": 1, "new": 2, "update": 3, "same": 4}
        for r in sorted(rows, key=lambda r: (order[r[5]], r[1].upper(), r[2].upper())):
            tree.insert("", "end", values=r[:5], tags=(r[5],))
        sb = ttk.Scrollbar(frame, command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        def do_import():
            try:
                self.models = cat.add_many(self.catalog_dir, self.models, items)
            except Exception as e:  # noqa: BLE001
                messagebox.showerror(APP_TITLE, f"Import failed: {e}", parent=win)
                return
            self.write_log(f"Catalog bulk import: {counts['new']} new, {counts['update']} updated "
                           f"({FAMILIES[fam]['name']}{', ' + chip if chip else ''}; {settings})", "ok")
            win.destroy()
            on_done()

        btns = ttk.Frame(body, style="Card.TFrame")
        btns.pack(side="bottom", fill="x", pady=(10, 0), before=frame)  # stays visible on short screens
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
        imp = ttk.Button(btns, text=f"Import {len(items)} models", style="Accent.TButton", command=do_import)
        imp.pack(side="right", padx=6)
        if not items:
            imp.state(["disabled"])
        win.grab_set()

    # ---- catalog actions (menu bar and the catalog window)
    def _guarded(self, fn, parent=None):
        """fn as a menu / button command: errors are shown instead of lost."""
        def run(*args):
            try:
                fn(*args)
            except Exception as e:  # noqa: BLE001
                messagebox.showerror(APP_TITLE, str(e), parent=parent or self._catalog_parent())
        return run

    def _catalog_parent(self):
        win = getattr(self, "catalog_win", None)
        return win if win is not None and win.winfo_exists() else self

    def _catalog_changed(self, select=()):
        """The catalog list, folder or project changed: refresh the model field and the catalog window."""
        self.title(f"{APP_TITLE}  —  {self.project.name}")
        self._fill_model_list()
        self._match_active_model()
        if self._catalog_parent() is not self:
            self.catalog_win.refill(select)

    def _switch_catalog(self, folder):
        self.catalog_dir = os.path.normpath(folder)
        self._load_catalog()
        self.prefs["catalog_dir"] = self.catalog_dir
        save_prefs(self.prefs)
        self.write_log(f"Catalog “{self.project.name}”: {self.catalog_dir} ({len(self.models)} models)", "ok")
        self._catalog_changed()

    def _project_summary(self, pr):
        if not pr.family:
            return "MCU and settings not set yet (Catalog settings…)"
        parts = [FAMILIES[pr.family]["name"]]
        if pr.family == "mm32":
            parts.append(f"chip {pr.chip or 'ANY'}")
        return "   ·   ".join(parts + [pr.settings or "default settings"])

    def _project_dialog(self, parent, project=None):
        """The New catalog dialog (project None), or the settings of the open catalog.
        Returns (folder, Project), or None if cancelled."""
        new = project is None
        pr = project or cat.Project(family=self.family)
        locked = not new and bool(self.models)  # the models' family cannot change under them
        win = tk.Toplevel(parent)
        win.title("New catalog" if new else "Catalog settings")
        win.configure(bg=C["card"])
        win.transient(parent)
        win.resizable(False, False)
        body = ttk.Frame(win, style="Card.TFrame", padding=(20, 16))
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text="New catalog" if new else f"Settings of “{pr.name}”",
                  style="CardTitle.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(body, style="Muted.TLabel", justify="left", wraplength=560, text=(
            "A catalog is a project: one folder that holds the firmware of your product models. Save it as a .zip "
            "with File → Export catalog and open that .zip on any PC with File → Open catalog."
            if new else "The settings apply to models added from now on. When you save, you can apply them to "
                        "the models already in the catalog too.")).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        row = [2]

        def section(text):
            ttk.Label(body, text=text, style="Step.TLabel").grid(row=row[0], column=0, columnspan=3, sticky="w",
                                                                 pady=(16, 6))
            row[0] += 1

        def field(text, widget, hint=None, extra=None):
            ttk.Label(body, text=text, style="Card.TLabel").grid(row=row[0], column=0, sticky="nw", padx=(0, 14),
                                                                 pady=3)
            widget.grid(row=row[0], column=1, sticky="ew", pady=3)
            if extra:
                extra.grid(row=row[0], column=2, sticky="w", padx=(6, 0), pady=3)
            row[0] += 1
            if hint is not None:
                hint.grid(row=row[0], column=1, columnspan=2, sticky="w")
                row[0] += 1

        # ---- 1. name and location
        section("1   Name and location")
        if new:
            base, n = "New Catalog", 1
            while os.path.exists(os.path.join(cat.default_parent(), f"{base} {n}" if n > 1 else base)):
                n += 1
            pr.name = f"{base} {n}" if n > 1 else base
        name_var = tk.StringVar(value=pr.name)
        name_entry = ttk.Entry(body, textvariable=name_var, width=46)
        field("Catalog name", name_entry)
        place_var = tk.StringVar(value=cat.default_parent())
        where = ttk.Label(body, text="", style="Muted.TLabel")
        if new:
            def browse():
                path = filedialog.askdirectory(parent=win, title="Where to save the new catalog",
                                               initialdir=place_var.get() if os.path.isdir(place_var.get())
                                               else os.path.expanduser("~"))
                if path:
                    place_var.set(os.path.normpath(path))
            field("Save in", ttk.Entry(body, textvariable=place_var, width=46), where,
                  ttk.Button(body, text="Browse…", command=browse))

            def show_where(*_):
                where.configure(text="Folder:  " + os.path.join(place_var.get().strip(),
                                                                cat.safe_folder_name(name_var.get().strip())))
            name_var.trace_add("write", show_where)
            place_var.trace_add("write", show_where)
            show_where()
        else:
            field("Folder", ttk.Label(body, text=self.catalog_dir, style="Muted.TLabel"))

        # ---- 2. microcontroller
        section("2   Microcontroller")
        fam_var = tk.StringVar(value=pr.family or self.family)
        fam_row = ttk.Frame(body, style="Card.TFrame")
        for key, fam in FAMILIES.items():
            rb = ttk.Radiobutton(fam_row, text=fam["label"], value=key, variable=fam_var, style="Seg.Toolbutton")
            rb.pack(side="left")
            if locked and pr.family:
                rb.state(["disabled"])
        field("Chip family", fam_row,
              ttk.Label(body, text="Fixed: the catalog already has models.", style="Muted.TLabel")
              if locked and pr.family else None)
        chip_names = ["ANY"] + [c["name"] for c in self.chips]
        chip_var = tk.StringVar(value=pr.chip or (self.target_var.get() if self.family == "mm32" else "") or "ANY")
        chip_cb = ttk.Combobox(body, textvariable=chip_var, values=chip_names, width=20)
        chip_lbl = ttk.Label(body, text="Chip", style="Card.TLabel")
        chip_hint = ttk.Label(body, style="Muted.TLabel", text="ANY = any MM32 chip.  " + (
            "The list shows the chips the programmer knows." if self.chips else
            "Connect the programmer to list the chips it knows."))
        chip_row = row[0]
        row[0] += 2

        # ---- 3. settings
        section("3   Programming settings for its models")
        sets = ttk.Frame(body, style="Card.TFrame")
        sets.grid(row=row[0], column=0, columnspan=3, sticky="ew")
        sets.columnconfigure(1, weight=1)
        row[0] += 1
        values = {}  # setting key -> tk variable

        def defaults(fam):
            if pr.family == fam and pr.settings:
                return cat.parse_settings(pr.settings)
            st = dict(SETTING_DEFAULTS)
            if fam == self.family:
                st.update(self._current_settings())
            st["opt"] = self.opt_var.get().strip().upper() or OPT_DEFAULT
            return st

        def show_family(*_):
            fam = fam_var.get()
            for w in sets.winfo_children():
                w.destroy()
            values.clear()
            st = defaults(fam)
            for w in (chip_lbl, chip_cb, chip_hint):
                w.grid_remove()
            if fam == "mm32":
                chip_lbl.grid(row=chip_row, column=0, sticky="w", padx=(0, 14), pady=3)
                chip_cb.grid(row=chip_row, column=1, sticky="w", pady=3)
                chip_hint.grid(row=chip_row + 1, column=1, columnspan=2, sticky="w")
            r = 0
            keys = cat.MODEL_SETTINGS[fam]
            if "erase" in keys:
                ttk.Label(sets, text="Erase", style="Card.TLabel").grid(row=r, column=0, sticky="w", padx=(0, 14),
                                                                        pady=3)
                values["erase"] = var = tk.StringVar(value=st.get("erase", "chip"))
                seg = ttk.Frame(sets, style="Card.TFrame")
                seg.grid(row=r, column=1, sticky="w", pady=3)
                other = "pages" if fam == "mm32" else "blocks"
                for value, text in (("chip", "Full chip"), (other, f"Only image {other}")):
                    ttk.Radiobutton(seg, text=text, value=value, variable=var, width=17,
                                    style="Seg.Toolbutton").pack(side="left")
                r += 1
            ttk.Label(sets, text="After programming", style="Card.TLabel").grid(row=r, column=0, sticky="w",
                                                                                padx=(0, 14), pady=3)
            checks = ttk.Frame(sets, style="Card.TFrame")
            checks.grid(row=r, column=1, sticky="w", pady=3)
            for key, text in (("verify", "Verify"), ("run", "Run firmware"), ("protect", "Read-protect"),
                              ("reset", "Use RES pin")):
                if key in keys:
                    values[key] = var = tk.BooleanVar(value=st.get(key, SETTING_DEFAULTS.get(key, "0")) == "1")
                    ttk.Checkbutton(checks, text=text, variable=var, style="Card.TCheckbutton").pack(
                        side="left", padx=(0, 16))
            r += 1
            if "opt" in keys:
                ttk.Label(sets, text="Option bytes", style="Card.TLabel").grid(row=r, column=0, sticky="w",
                                                                               padx=(0, 14), pady=3)
                values["opt"] = var = tk.StringVar(value=st.get("opt", OPT_DEFAULT).upper())
                ttk.Entry(sets, textvariable=var, width=12, font=(MONO, 10)).grid(row=r, column=1, sticky="w",
                                                                                   pady=3)
                ttk.Label(sets, text=f"8 hex digits (LVR, watchdog), default {OPT_DEFAULT}",
                          style="Muted.TLabel").grid(row=r + 1, column=1, sticky="w")
        fam_var.trace_add("write", show_family)
        show_family()
        result = []

        def ok():
            fam = fam_var.get()
            st = {}
            for key in cat.MODEL_SETTINGS[fam]:
                var = values[key]
                st[key] = ("1" if var.get() else "0") if isinstance(var, tk.BooleanVar) else var.get().strip()
            if "opt" in st:
                st["opt"] = st["opt"].replace(" ", "").upper()
            chip = (chip_var.get().strip() or "ANY") if fam == "mm32" else ""
            out = cat.Project(name=name_var.get().strip(), family=fam, chip=chip,
                              settings=cat.format_settings(st), created=pr.created)
            try:
                out.check()
            except ValueError as e:
                messagebox.showerror(APP_TITLE, str(e)[:1].upper() + str(e)[1:] + ".", parent=win)
                return
            folder = self.catalog_dir
            if new:
                place = place_var.get().strip()
                if not place:
                    messagebox.showerror(APP_TITLE, "Choose where to save the catalog.", parent=win)
                    return
                folder = os.path.join(place, cat.safe_folder_name(out.name))
                if os.path.exists(os.path.join(folder, cat.CATALOG_CSV)):
                    messagebox.showerror(APP_TITLE, f"There is already a catalog in\n{folder}\n\nChoose another "
                                                    f"name, or open it with File → Open catalog.", parent=win)
                    return
                if os.path.isdir(folder) and os.listdir(folder) and not messagebox.askyesno(
                        APP_TITLE, f"{folder} already exists and is not empty.\n\nMake the catalog there anyway? "
                                   f"The files already in it are not changed.", parent=win):
                    return
            result.append((folder, out))
            win.destroy()

        btns = ttk.Frame(body, style="Card.TFrame")
        btns.grid(row=row[0] + 2, column=0, columnspan=3, sticky="e", pady=(18, 0))
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(btns, text="Create catalog" if new else "Save", style="Accent.TButton", command=ok).pack(
            side="right", padx=6)
        win.bind("<Return>", lambda e: ok() if not isinstance(e.widget, ttk.Combobox) else None)
        win.bind("<Escape>", lambda e: win.destroy())
        name_entry.focus_set()
        name_entry.select_range(0, "end")
        win.grab_set()
        self.wait_window(win)
        return result[0] if result else None

    def catalog_new(self):
        """File → New catalog: name, folder, MCU and settings, then an empty catalog to add firmware to."""
        got = self._project_dialog(self._catalog_parent())
        if not got:
            return
        folder, project = got
        cat.create(folder, project)
        self._switch_catalog(folder)
        self.catalog_dialog()
        self.catalog_win.refill()

    def catalog_settings(self):
        """File → Catalog settings: name, MCU, chip and the settings new models get."""
        parent = self._catalog_parent()
        got = self._project_dialog(parent, cat.load_project(self.catalog_dir))
        if not got:
            return
        _, pr = got
        cat.save_project(self.catalog_dir, pr)
        self.project = pr
        self.write_log(f"Catalog settings saved: {pr.name}  ({self._project_summary(pr)})", "ok")
        same = [m for m in self.models if m.family == pr.family and (m.chip, m.settings) != (pr.chip, pr.settings)]
        if same and messagebox.askyesno(
                APP_TITLE, f"{len(same)} models in the catalog have another chip or other settings.\n\nGive them "
                           f"the new ones too?\n\n{self._project_summary(pr)}", parent=parent):
            self.models, n = cat.apply_settings(self.catalog_dir, self.models, pr.family, pr.chip, pr.settings)
            self.write_log(f"Catalog: new settings applied to {n} models. Load a model again to put them on the "
                           f"programmer.", "ok")
        self._catalog_changed()

    def catalog_open(self):
        """File → Open catalog: a saved catalog .zip, or the catalog.json / catalog.csv of a catalog folder."""
        parent = self._catalog_parent()
        path = filedialog.askopenfilename(
            parent=parent, title="Open catalog", initialdir=os.path.dirname(self.catalog_dir),
            filetypes=[("Catalog (.zip, catalog.json, catalog.csv)", "*.zip catalog.json catalog.csv"),
                       ("All files", "*.*")])
        if not path:
            return
        if not path.lower().endswith(".zip"):
            self._switch_catalog(os.path.dirname(path))
            return
        pr = cat.read_zip_project(path)
        count = len(cat.read_zip(path))
        base = os.path.join(cat.default_parent(), cat.safe_folder_name(pr.name))
        folder, n = base, 2
        while os.path.exists(folder):
            folder, n = f"{base} ({n})", n + 1
        answer = messagebox.askyesnocancel(
            APP_TITLE, f"Open “{pr.name}” ({count} models)?\n\nIt is unpacked into its own catalog folder:\n{folder}"
                       f"\n\nYes: use this folder.   No: choose another folder.", parent=parent)
        if answer is None:
            return
        if answer is False:
            place = filedialog.askdirectory(parent=parent, title=f"Where to unpack “{pr.name}”",
                                            initialdir=cat.default_parent() if os.path.isdir(cat.default_parent())
                                            else os.path.expanduser("~"))
            if not place:
                return
            folder = os.path.join(place, cat.safe_folder_name(pr.name))
        pr, models = cat.open_zip(path, folder)
        self.write_log(f"Opened {os.path.basename(path)}: {len(models)} models", "ok")
        self._switch_catalog(folder)

    def catalog_show_folder(self):
        os.makedirs(self.catalog_dir, exist_ok=True)
        os.startfile(self.catalog_dir)

    def catalog_export(self, models=None):
        """File → Export catalog: the project with all its models (or the ones given) as one .zip."""
        parent = self._catalog_parent()
        models = self.models if models is None else models
        part = "" if len(models) == len(self.models) else f" ({len(models)} models)"
        path = filedialog.asksaveasfilename(parent=parent, title=f"Export “{self.project.name}”{part}",
                                            defaultextension=".zip", filetypes=[("Catalog", "*.zip")],
                                            initialfile=f"{cat.safe_folder_name(self.project.name)}{part} "
                                                        f"{dt.date.today():%Y-%m-%d}.zip")
        if not path:
            return
        n = cat.export_zip(self.catalog_dir, models, path, self.project)
        self.write_log(f"Catalog exported: {n} models -> {path}", "ok")
        messagebox.showinfo(APP_TITLE, f"Saved “{self.project.name}” with {n} models and their firmware files "
                                       f"to\n{path}\n\nOpen it on any PC with File → Open catalog.", parent=parent)

    def catalog_import(self):
        """File → Import models: add the models of an exported .zip to this catalog, after a preview."""
        parent = self._catalog_parent()
        path = filedialog.askopenfilename(parent=parent, title="Import models from a catalog .zip",
                                          filetypes=[("Catalog", "*.zip"), ("All files", "*.*")])
        if not path:
            return
        incoming = cat.read_zip(path)
        new, updated, same = cat.compare(self.models, incoming)
        win = tk.Toplevel(parent)
        win.title("Import models")
        win.configure(bg=C["card"])
        win.transient(parent)
        self._fit_dialog(win, 900, 520)
        body = ttk.Frame(win, style="Card.TFrame", padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"{os.path.basename(path)}:   {len(new)} new   ·   {len(updated)} replaced   ·   "
                             f"{len(same)} unchanged", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(body, text=f"Into “{self.project.name}” ({len(self.models)} models, {self.catalog_dir}).\n"
                             f"New models are added. A model already in the catalog is replaced by the imported "
                             f"one. Models that are not in the .zip stay as they are.\nTo open the .zip as a "
                             f"catalog of its own instead, use File → Open catalog.",
                  style="Muted.TLabel", justify="left").pack(anchor="w", pady=(4, 8))
        frame = ttk.Frame(body, style="Card.TFrame")
        tree = ttk.Treeview(frame, columns=("model", "client", "description", "family", "version", "result"),
                            show="headings", selectmode="none")
        for col, txt, w in (("model", "Model code", 150), ("client", "Client", 60),
                            ("description", "Description", 200), ("family", "Family", 80),
                            ("version", "Version", 110), ("result", "Result", 200)):
            tree.heading(col, text=txt)
            tree.column(col, width=w, anchor="w")
        tree.tag_configure("new", foreground=C["ok_text"])
        tree.tag_configure("update", foreground=C["accent_text"])
        tree.tag_configure("same", foreground=C["muted"])
        rows = [(m, "new", "new model", m.version) for m in new]
        for m in updated:
            old = cat.find(self.models, m.model)
            change = f"v{old.version} → v{m.version}" if old.version != m.version else f"v{m.version}"
            rows.append((m, "update", "replaces the model in the catalog", change))
        rows += [(m, "same", "unchanged (already in the catalog)", m.version) for m in same]
        for m, kind, result, version in rows:
            tree.insert("", "end", values=(m.model, m.client or "—", m.description, m.family, version, result),
                        tags=(kind,))
        sb = ttk.Scrollbar(frame, command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        def do_import():
            try:
                self.models = cat.import_zip(self.catalog_dir, self.models, path)
            except Exception as e:  # noqa: BLE001
                messagebox.showerror(APP_TITLE, f"Import failed, the catalog was not changed: {e}", parent=win)
                return
            self.write_log(f"Catalog imported from {os.path.basename(path)}: {len(new)} new, "
                           f"{len(updated)} replaced", "ok")
            win.destroy()
            self._catalog_changed([m.key for m in new + updated])

        btns = ttk.Frame(body, style="Card.TFrame")
        btns.pack(side="bottom", fill="x", pady=(10, 0))  # stays visible on short screens
        frame.pack(fill="both", expand=True)
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
        n = len(new) + len(updated)
        imp = ttk.Button(btns, text=f"Import {n} models" if n else "Nothing to import", style="Accent.TButton",
                         command=do_import)
        imp.pack(side="right", padx=6)
        if not n:
            imp.state(["disabled"])
        win.bind("<Escape>", lambda e: win.destroy())
        win.grab_set()

    def _project_setup(self, parent):
        """(family, chip, settings, summary) of the open catalog; asks for them first if not set yet."""
        if not self.project.family:
            if not messagebox.askokcancel(APP_TITLE, f"Set the microcontroller and settings of “{self.project.name}"
                                                     f"” first. New models get them.", parent=parent):
                return None
            self.catalog_settings()
            if not self.project.family:
                return None
        pr = self.project
        summary = f"Into “{pr.name}”:   {self._project_summary(pr)}"
        return pr.family, pr.chip, pr.settings, summary

    def catalog_add_firmware(self):
        """Catalog → Add firmware: one or many firmware files become models, with the catalog's settings."""
        parent = self._catalog_parent()
        setup = self._project_setup(parent)
        if not setup:
            return
        fam, chip, settings, summary = setup
        paths = filedialog.askopenfilenames(
            parent=parent, title=f"Add firmware to “{self.project.name}” ({FAMILIES[fam]['name']}"
                                 + (f", {chip}" if chip else "") + ")",
            filetypes=[("Firmware", "*.hex *.ihx *.srec *.mot *.s19 *.s28 *.s37 *.bin"), ("All files", "*.*")])
        if not paths:
            return
        if len(paths) > 1:
            self._bulk_preview(parent, list(paths), fam, chip, settings,
                               summary + "\nFiles are named <client>_<model>_v<version>, e.g. "
                                         "wt_cf36_10001_v1.1.3.hex", self._catalog_changed)
            return
        path = paths[0]
        self._check_image(path, fam, chip)
        parsed = cat.parse_filename(path)
        prefill = ()
        if parsed:
            client, code, ver = parsed
            old = cat.find(self.models, code)
            prefill = (code, client, old.description if old else "", ver)
        form = self._model_form(parent, "Add model", summary + f"\nFile:  {os.path.basename(path)}", *prefill)
        if not form:
            return
        code, client, desc, ver = form
        old = cat.find(self.models, code)
        if old and not messagebox.askyesno(
                APP_TITLE, f"{old.model} is already in the catalog (v{old.version}).\n\nReplace it with this "
                           f"firmware (v{ver})?", parent=parent):
            return
        m = cat.Model(model=code, client=client, description=desc, family=fam, chip=chip, version=ver,
                      settings=settings)
        self.models = cat.add(self.catalog_dir, self.models, m, path)
        self.write_log(f"Catalog: {'updated' if old else 'added'} {code} v{ver} ({os.path.basename(path)})", "ok")
        self._catalog_changed([m.key])

    def _current_setup(self, parent):
        """(family, chip, settings text, summary) from the main window, or None if invalid."""
        fam = self.family
        st = {k: v for k, v in self._current_settings().items() if k in cat.MODEL_SETTINGS[fam]}
        if fam == "fortior":
            opt = self._opt_bytes()
            if opt is None:
                messagebox.showerror(APP_TITLE, "Option bytes must be 8 hex digits.", parent=parent)
                return None
            st["opt"] = opt.hex().upper()
        chip = (self.target_var.get() or "ANY") if fam == "mm32" else ""
        settings = cat.format_settings(st)
        summary = (f"Family:  {FAMILIES[fam]['name']}" + (f"   ·   For chip: {chip}" if chip else "") +
                   f"\nSettings:  {settings}")
        return fam, chip, settings, summary

    def catalog_add_current(self):
        """Catalog → Add current setup: the file, family and settings of the main window as a model."""
        parent = self._catalog_parent()
        if not self.image:
            messagebox.showwarning(APP_TITLE, "First set up the model in the main window: choose the chip family, "
                                              "load its firmware file (File → Open firmware file) and set the "
                                              "programmer settings (and 'For chip' / option bytes). Then add it.",
                                   parent=parent)
            return
        setup = self._current_setup(parent)
        if not setup:
            return
        fam, chip, settings, summary = setup
        summary += f"\nFile:  {os.path.basename(self.image[0])}"
        # Pre-fill from a file named <client>_<model>_v<version>, else from the model on the programmer.
        parsed = cat.parse_filename(self.image[0])
        am = self.active_model if self.active_model and self.active_model.family == fam else None
        if parsed:
            client, code, ver = parsed
            old = cat.find(self.models, code)
            prefill = (code, client, old.description if old else "", ver)
        else:
            prefill = (am.model, am.client, am.description, am.version) if am else ()
        form = self._model_form(parent, "Add model to catalog", summary, *prefill)
        if not form:
            return
        code, client, desc, ver = form
        old = cat.find(self.models, code)
        if old and not messagebox.askyesno(
                APP_TITLE, f"{old.model} is already in the catalog (v{old.version}, {old.family}).\n\n"
                           f"Replace it with this setup (v{ver})?", parent=parent):
            return
        m = cat.Model(model=code, client=client, description=desc, family=fam, chip=chip, version=ver,
                      settings=settings)
        self.models = cat.add(self.catalog_dir, self.models, m, self.image[0])
        self.write_log(f"Catalog: {'updated' if old else 'added'} {code} v{ver} "
                       f"({os.path.basename(self.image[0])})", "ok")
        self._catalog_changed([m.key])

    def _pick_model(self, m, what):
        """The model to act on: m, else the loaded one, else ask to select it in the catalog window."""
        m = m or self.active_model
        if m is None:
            self.catalog_dialog()
            messagebox.showinfo(APP_TITLE, f"Select the model in the list, then press {what}.",
                                parent=self.catalog_win)
        return m

    def _version_form(self, parent, m, path, version):
        """Ask the version of a model's new firmware file. Returns it, or None if cancelled."""
        win = tk.Toplevel(parent)
        win.title(f"Update firmware of {m.model}")
        win.configure(bg=C["card"])
        win.transient(parent)
        win.resizable(False, False)
        body = ttk.Frame(win, style="Card.TFrame", padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"Update firmware of {m.model}", style="CardTitle.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(body, style="Muted.TLabel", justify="left", text=(
            f"{m.description + '   ·   ' if m.description else ''}{FAMILIES[m.family]['name']}"
            f"{'   ·   ' + m.chip if m.chip else ''}\nCode, client, description and settings stay the same.")).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(4, 12))
        for r, (lbl, text) in enumerate((("Current", f"v{m.version}   ·   {os.path.basename(m.file)}"),
                                         ("New file", os.path.basename(path))), start=2):
            ttk.Label(body, text=lbl, style="Card.TLabel").grid(row=r, column=0, sticky="w", padx=(0, 14), pady=2)
            ttk.Label(body, text=text, style="Card.TLabel", font=(MONO, 10)).grid(row=r, column=1, sticky="w")
        ttk.Label(body, text="New version", style="Card.TLabel").grid(row=4, column=0, sticky="w", padx=(0, 14),
                                                                     pady=(10, 0))
        var = tk.StringVar(value=version)
        entry = ttk.Entry(body, textvariable=var, width=20)
        entry.grid(row=4, column=1, sticky="w", pady=(10, 0))
        result = []

        def ok():
            ver = var.get().strip().lstrip("vV")
            if not ver:
                messagebox.showerror(APP_TITLE, "Enter the version of the new firmware.", parent=win)
                return
            if cat.version_key(ver) < cat.version_key(m.version) and not messagebox.askyesno(
                    APP_TITLE, f"v{ver} is older than the current v{m.version}.\n\nUse it anyway?", parent=win):
                return
            result.append(ver)
            win.destroy()

        btns = ttk.Frame(body, style="Card.TFrame")
        btns.grid(row=5, column=0, columnspan=2, sticky="e", pady=(16, 0))
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(btns, text="Update firmware", style="Accent.TButton", command=ok).pack(side="right", padx=6)
        win.bind("<Return>", lambda e: ok())
        win.bind("<Escape>", lambda e: win.destroy())
        entry.focus_set()
        entry.select_range(0, "end")
        win.grab_set()
        self.wait_window(win)
        return result[0] if result else None

    def catalog_update_firmware(self, m=None):
        """Catalog → Update firmware: a new firmware file (and version) for one model."""
        parent = self._catalog_parent()
        m = self._pick_model(m, "Update firmware")
        if m is None:
            return
        path = filedialog.askopenfilename(
            parent=parent, title=f"New firmware for {m.model} (now v{m.version})",
            filetypes=[("Firmware", "*.hex *.ihx *.srec *.mot *.s19 *.s28 *.s37 *.bin"), ("All files", "*.*")])
        if not path:
            return
        self._check_image(path, m.family, m.chip)
        parsed = cat.parse_filename(path)
        if parsed and cat.normalize(parsed[1]) != m.key and not messagebox.askyesno(
                APP_TITLE, f"The file name says model {parsed[1]}, not {m.model}.\n\nUse it for {m.model} anyway?",
                parent=parent):
            return
        version = self._version_form(parent, m, path, parsed[2] if parsed else "")
        if not version:
            return
        was_active = self.active_model is not None and self.active_model.key == m.key
        self.models = cat.update_firmware(self.catalog_dir, self.models, m, path, version)
        self.write_log(f"Catalog: {m.model} firmware v{m.version} → v{version} ({os.path.basename(path)})", "ok")
        self._catalog_changed([m.key])
        if was_active and self.link.is_open and messagebox.askyesno(
                APP_TITLE, f"{m.model} is the model on the programmer.\n\nLoad the new firmware v{version} onto "
                           f"the programmer now?", parent=parent):
            self.select_model(cat.find(self.models, m.model))

    def catalog_edit(self, m=None):
        """Catalog → Edit model: code, client, description, version and settings (the file stays)."""
        parent = self._catalog_parent()
        m = self._pick_model(m, "Edit")
        if m is None:
            return
        summary = (f"Family:  {FAMILIES[m.family]['name']}" + (f"   ·   For chip: {m.chip}" if m.chip else "") +
                   f"\nFile:  {m.file}\nTo change the firmware file, use Update firmware.")
        form = self._model_form(parent, f"Edit {m.model}", summary, m.model, m.client, m.description, m.version,
                                settings=m.settings, family=m.family, ok_text="Save changes")
        if not form:
            return
        was_active = self.active_model is not None and self.active_model.key == m.key
        self.models = cat.edit(self.catalog_dir, self.models, m, *form)
        edited = cat.find(self.models, form[0])
        if was_active:
            self.active_model = edited
        self.write_log(f"Catalog: edited {m.model}" + (f" (now {edited.model})" if edited.key != m.key else ""),
                       "ok")
        if was_active and self.link.is_open:
            self.write_log("Load the model again to put the changes on the programmer.", "dim")
        self._catalog_changed([edited.key])

    def catalog_delete(self, models):
        parent = self._catalog_parent()
        if not models:
            return
        names = ", ".join(m.model for m in models[:12]) + (f" and {len(models) - 12} more" if len(models) > 12 else "")
        what = f"{models[0].model} v{models[0].version}" if len(models) == 1 else f"these {len(models)} models"
        if not messagebox.askyesno(APP_TITLE, f"Delete {what} from the catalog?\n\n{names}\n\nTheir firmware files "
                                              f"are deleted too, unless another model uses them.",
                                   icon="warning", parent=parent):
            return
        self.models = cat.remove_many(self.catalog_dir, self.models, models)
        self.write_log(f"Catalog: deleted {len(models)} model{'s' if len(models) > 1 else ''} ({names})", "ok")
        self._catalog_changed()

    # ---- catalog window
    def catalog_dialog(self):
        """Catalog → Manage catalog: the list of models; select one or many to load, edit, export or delete."""
        if self._catalog_parent() is not self:
            self.catalog_win.deiconify()
            self.catalog_win.lift()
            self.catalog_win.focus_force()
            return
        win = self.catalog_win = tk.Toplevel(self)
        win.configure(bg=C["card"])
        win.transient(self)
        self._fit_dialog(win, 1180, 580)
        body = ttk.Frame(win, style="Card.TFrame", padding=14)
        body.pack(fill="both", expand=True)

        head = ttk.Frame(body, style="Card.TFrame")
        head.pack(fill="x")
        title_lbl = ttk.Label(head, text="", style="CardTitle.TLabel")
        title_lbl.pack(side="left")
        ttk.Button(head, text="Catalog settings…", style="Link.TButton",
                   command=lambda: guarded(self.catalog_settings)()).pack(side="left", padx=(10, 0))
        folder_lbl = ttk.Label(head, text="", style="Muted.TLabel")
        folder_lbl.pack(side="right")
        project_lbl = ttk.Label(body, text="", style="Muted.TLabel")
        project_lbl.pack(anchor="w", pady=(2, 8))

        top = ttk.Frame(body, style="Card.TFrame")
        top.pack(fill="x")
        add_btn = ttk.Button(top, text="＋  Add firmware…", style="Accent.TButton",
                             command=lambda: guarded(self.catalog_add_firmware)())
        add_btn.pack(side="left")
        search_var = tk.StringVar()
        search = ttk.Entry(top, textvariable=search_var, width=30)
        search.pack(side="right")
        ttk.Label(top, text="Search", style="Card.TLabel").pack(side="right", padx=(0, 6))

        cols = (("model", "Model code", 150), ("client", "Client", 60), ("description", "Description", 200),
                ("family", "Family", 80), ("chip", "Chip", 100), ("version", "Version", 70),
                ("settings", "Settings", 190), ("updated", "Updated", 90))
        frame = ttk.Frame(body, style="Card.TFrame")
        tree = ttk.Treeview(frame, columns=[c for c, _, _ in cols], show="headings", selectmode="extended")
        for col, txt, w in cols:
            tree.heading(col, text=txt)
            tree.column(col, width=w, anchor="w")
        tree.tag_configure("active", foreground=C["ok_text"])
        sb = ttk.Scrollbar(frame, command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        empty_lbl = tk.Label(tree, text="", bg=C["field"], fg=C["muted"], font=(FONT, 11), justify="center")

        def selected():
            return [m for m in (cat.find(self.models, k) for k in tree.selection()) if m]

        def refill(select=()):
            keep = set(select) or set(tree.selection())
            tree.delete(*tree.get_children())
            shown = self._search_models(search_var.get())
            active = self.active_model.key if self.active_model else None
            for m in shown:
                tree.insert("", "end", iid=m.key, tags=("active",) if m.key == active else (),
                            values=(m.model, m.client or "—", m.description, m.family, m.chip or "—", m.version,
                                    m.settings, m.updated))
            keep = [k for k in keep if tree.exists(k)]
            if keep:
                tree.selection_set(keep)
                tree.see(keep[0])
            n = len(self.models)
            win.title(f"Firmware catalog  —  {self.project.name}")
            title_lbl.configure(text=self.project.name)
            project_lbl.configure(text=self._project_summary(self.project))
            folder_lbl.configure(text=(f"{len(shown)} of {n} models" if len(shown) != n else f"{n} models") +
                                 f"   ·   {self.catalog_dir}")
            if not n:
                empty_lbl.configure(text="This catalog is empty.\n\nPress  ＋ Add firmware…  to add the firmware "
                                         "files of your product models.\nSelect several files at once to add many "
                                         "models in one go.")
                empty_lbl.place(relx=0.5, rely=0.45, anchor="center")
            elif not shown:
                empty_lbl.configure(text=f"No model matches “{search_var.get().strip()}”.")
                empty_lbl.place(relx=0.5, rely=0.45, anchor="center")
            else:
                empty_lbl.place_forget()
            update_buttons()
        win.refill = refill

        def update_buttons(_e=None):
            n = len(tree.selection())
            sel_lbl.configure(text=f"{n} selected" if n else "Ctrl / Shift + click to select several")
            for btn, ok in ((load_btn, n == 1 and self.link.is_open), (upd_btn, n == 1), (edit_btn, n == 1),
                            (del_btn, n >= 1), (exp_btn, n >= 1)):
                btn.state(["!disabled"] if ok else ["disabled"])

        def one(fn):
            def run():
                sel = selected()
                if len(sel) == 1:
                    fn(sel[0])
            return run

        load_selected = one(self.select_model)
        update_selected = one(self.catalog_update_firmware)
        edit_selected = one(self.catalog_edit)

        def delete_selected():
            self.catalog_delete(selected())

        def export_selected():
            if selected():
                self.catalog_export(selected())

        def select_all(_e=None):
            tree.selection_set(tree.get_children())
            return "break"

        guarded = lambda fn: self._guarded(fn, win)  # noqa: E731

        # Menu bar of the catalog window: the same actions as the main window, plus the selection.
        bar = tk.Menu(win)
        fm = tk.Menu(bar, tearoff=False)
        fm.add_command(label="New catalog…", command=guarded(self.catalog_new))
        fm.add_command(label="Open catalog…", command=guarded(self.catalog_open))
        fm.add_separator()
        fm.add_command(label="Export catalog (.zip)…", command=guarded(self.catalog_export))
        fm.add_command(label="Export selected models (.zip)…", command=guarded(export_selected))
        fm.add_command(label="Import models from a .zip…", command=guarded(self.catalog_import))
        fm.add_separator()
        fm.add_command(label="Catalog settings…", command=guarded(self.catalog_settings))
        fm.add_command(label="Show catalog folder", command=guarded(self.catalog_show_folder))
        fm.add_separator()
        fm.add_command(label="Close", command=win.destroy, accelerator="Esc")
        bar.add_cascade(label="File", menu=fm)
        em = tk.Menu(bar, tearoff=False)
        em.add_command(label="Add firmware…", command=guarded(self.catalog_add_firmware), accelerator="Ctrl+N")
        em.add_command(label="Add current setup of the main window…", command=guarded(self.catalog_add_current))
        em.add_separator()
        em.add_command(label="Update firmware of selected model…", command=guarded(update_selected),
                       accelerator="Ctrl+U")
        em.add_command(label="Edit selected model…", command=guarded(edit_selected), accelerator="F2")
        em.add_command(label="Delete selected models", command=guarded(delete_selected), accelerator="Del")
        em.add_separator()
        em.add_command(label="Select all", command=select_all, accelerator="Ctrl+A")
        em.add_command(label="Find", command=lambda: search.focus_set(), accelerator="Ctrl+F")
        bar.add_cascade(label="Edit", menu=em)

        def menu_state():
            n = len(tree.selection())
            for label, ok in (("Update firmware of selected model…", n == 1), ("Edit selected model…", n == 1),
                              ("Delete selected models", n >= 1)):
                em.entryconfigure(label, state="normal" if ok else "disabled")
            fm.entryconfigure("Export selected models (.zip)…", state="normal" if n else "disabled")
        em.configure(postcommand=menu_state)
        fm.configure(postcommand=menu_state)
        win.configure(menu=bar)

        # Right-click menu on the list.
        ctx = tk.Menu(win, tearoff=False)
        ctx.add_command(label="Load onto programmer", command=guarded(load_selected))
        ctx.add_command(label="Update firmware…", command=guarded(update_selected))
        ctx.add_command(label="Edit…", command=guarded(edit_selected))
        ctx.add_command(label="Export selected…", command=guarded(export_selected))
        ctx.add_separator()
        ctx.add_command(label="Delete", command=guarded(delete_selected))

        def popup(e):
            row = tree.identify_row(e.y)
            if row and row not in tree.selection():
                tree.selection_set(row)
            n = len(tree.selection())
            if not n:
                return
            ctx.entryconfigure(0, state="normal" if n == 1 and self.link.is_open else "disabled")  # Load
            ctx.entryconfigure(1, state="normal" if n == 1 else "disabled")  # Update firmware
            ctx.entryconfigure(2, state="normal" if n == 1 else "disabled")  # Edit
            ctx.entryconfigure(5, label="Delete" if n == 1 else f"Delete {n} models")
            ctx.tk_popup(e.x_root, e.y_root)

        # Buttons pinned to the bottom, so they stay visible on small / scaled screens.
        btns = ttk.Frame(body, style="Card.TFrame")
        btns.pack(side="bottom", fill="x", pady=(10, 0))
        frame.pack(fill="both", expand=True, pady=(10, 0))
        sel_lbl = ttk.Label(btns, text="", style="Muted.TLabel")
        sel_lbl.pack(side="left")
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")
        del_btn = ttk.Button(btns, text="Delete", style="Danger.TButton", command=guarded(delete_selected))
        del_btn.pack(side="right", padx=(6, 12))
        exp_btn = ttk.Button(btns, text="Export…", command=guarded(export_selected))
        exp_btn.pack(side="right", padx=(6, 0))
        edit_btn = ttk.Button(btns, text="Edit…", command=guarded(edit_selected))
        edit_btn.pack(side="right", padx=(6, 0))
        upd_btn = ttk.Button(btns, text="Update firmware…", command=guarded(update_selected))
        upd_btn.pack(side="right", padx=(6, 0))
        load_btn = ttk.Button(btns, text="Load onto programmer", style="Accent.TButton",
                              command=guarded(load_selected))
        load_btn.pack(side="right")

        tree.bind("<<TreeviewSelect>>", update_buttons)
        tree.bind("<Double-1>", lambda e: guarded(load_selected)() if tree.identify_row(e.y) else None)
        tree.bind("<Button-3>", popup)
        tree.bind("<Delete>", lambda e: guarded(delete_selected)())
        tree.bind("<F2>", lambda e: guarded(edit_selected)())
        tree.bind("<Return>", lambda e: guarded(load_selected)())
        tree.bind("<Control-a>", select_all)
        win.bind("<Control-u>", lambda e: guarded(update_selected)())
        win.bind("<Control-n>", lambda e: guarded(self.catalog_add_firmware)())
        search_var.trace_add("write", lambda *a: refill())
        search.bind("<Down>", lambda e: (tree.focus_set(), tree.get_children() and not tree.selection() and
                                         tree.selection_set(tree.get_children()[0])))
        win.bind("<Control-f>", lambda e: (search.focus_set(), search.select_range(0, "end")))
        win.bind("<Escape>", lambda e: win.destroy())
        refill()
        tree.focus_set()

    # ================================================================ chips dialog
    def chips_dialog(self):
        if not self.link.is_open:
            messagebox.showwarning(APP_TITLE, "Connect to the programmer first.")
            return
        win = tk.Toplevel(self)
        win.title("Chip table")
        win.configure(bg=C["card"])
        win.transient(self)
        ttk.Label(win, text="Chips the programmer recognises (by DEV_ID @ 0x40013400)",
                  style="Muted.TLabel").pack(anchor="w", padx=10, pady=(10, 0))
        tree = ttk.Treeview(win, columns=("id", "name", "kb", "page", "kind"), show="headings", height=8)
        for col, txt, w in (("id", "DEV_ID", 110), ("name", "Name", 130), ("kb", "Flash KB", 70),
                            ("page", "Page", 60), ("kind", "Type", 70)):
            tree.heading(col, text=txt)
            tree.column(col, width=w, anchor="center")
        tree.pack(fill="both", expand=True, padx=10, pady=8)

        def fill():
            tree.delete(*tree.get_children())
            for c in self.chips:
                pending = c["id"] == 0
                tree.insert("", "end", values=("not learned yet" if pending else f"0x{c['id']:08X}", c["name"],
                                               c["kb"], c["page"], "built-in" if c["builtin"] else "custom"))

        form = ttk.Frame(win, style="Card.TFrame", padding=10)
        form.pack(fill="x")
        id_var, name_var, kb_var, page_var = tk.StringVar(), tk.StringVar(), tk.StringVar(), tk.StringVar(value="1024")
        for i, (lbl, var, w) in enumerate((("DEV_ID", id_var, 12), ("Name", name_var, 14),
                                          ("Flash KB", kb_var, 6), ("Page", page_var, 6))):
            ttk.Label(form, text=lbl, style="Card.TLabel").grid(row=0, column=i, sticky="w")
            ttk.Entry(form, textvariable=var, width=w).grid(row=1, column=i, padx=(0, 6))

        def use_detected():
            if self.last_detect:
                id_var.set(self.last_detect.get("devid", ""))
            else:
                messagebox.showinfo(APP_TITLE, "Run 'Detect chip' with the new chip connected first.", parent=win)

        def add():
            try:
                dev = int(id_var.get(), 0)
                kb = int(kb_var.get())
                page = int(page_var.get())
                name = name_var.get().strip().replace(" ", "_")
                assert name and dev and kb and page
            except Exception:
                messagebox.showerror(APP_TITLE, "Enter DEV_ID (e.g. 0xCC4350D1), name, flash KB and page size.",
                                     parent=win)
                return

            def work():
                self.chips = parse_chips(self.link.request(f"CHIPADD 0x{dev:08X} {name} {kb} {page}"))
                self.call(fill)
                self.call(self._apply_device_info, self.dev_info, self.chips)
            self.run_bg("Add chip", work)

        def delete():
            sel = tree.selection()
            if not sel:
                return
            dev = tree.item(sel[0])["values"][0]

            def work():
                self.chips = parse_chips(self.link.request(f"CHIPDEL {dev}"))
                self.call(fill)
                self.call(self._apply_device_info, self.dev_info, self.chips)
            self.run_bg("Delete chip", work)

        btns = ttk.Frame(win, style="Card.TFrame", padding=(10, 0, 10, 10))
        btns.pack(fill="x")
        ttk.Button(btns, text="Use detected ID", command=use_detected).pack(side="left")
        ttk.Button(btns, text="Add / update", style="Accent.TButton", command=add).pack(side="left", padx=6)
        ttk.Button(btns, text="Delete selected", command=delete).pack(side="left")
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")
        fill()

    # ================================================================ events
    def _drain(self):
        try:
            while True:
                item = self.ui_q.get_nowait()
                if isinstance(item, str):
                    self._on_device_line(item)
                    continue
                kind, val = item
                if kind == "log":
                    self.write_log(*val)
                elif kind == "error":
                    self.write_log(val, "err")
                    messagebox.showerror(APP_TITLE, val)
                elif kind == "idle":
                    self.busy = False
                elif kind == "upload":
                    self.up_prog["value"] = val
                elif kind == "call":
                    fn, args, kwargs = val
                    fn(*args, **kwargs)
        except queue.Empty:
            pass
        self.after(50, self._drain)

    def _set_device_busy(self, busy):
        if busy != self.device_busy:
            self.device_busy = busy
            self._update_enabled()

    def _on_device_line(self, line):
        if not line.startswith("@EVT"):
            return  # boot noise from the ESP8266 ROM
        parts = line.split(" ", 3)
        ev = parts[1] if len(parts) > 1 else ""
        if ev == "COUNT":  # <pass> <fail> [<slot> <slot pass> <slot fail>] (slots: firmware 3.x)
            counts = parse_count(line)
            if counts:
                if counts[2] is not None and self.slots_supported and counts[2] != self.slot_head.get("sel", 0):
                    self._refresh_soon()  # selection changed elsewhere
                self._set_counts(*counts)
        elif ev == "SLOTS":  # <selected> <used> <name>: library or selection changed (here, web UI or button)
            f = line.split(" ", 4)
            try:
                sel, used = int(f[2]), int(f[3])
            except (IndexError, ValueError):
                sel = used = None
            if sel is not None:
                name = f[4].strip() if len(f) > 4 else ""
                # Take the selected name at once: a RESULT that follows must be logged with this firmware.
                self.dev_info["slot"] = str(sel)
                self.dev_info["img"] = "1" if sel else "0"
                self.dev_info["name"] = name or "-"
                self.slot_head["sel"], self.slot_head["used"] = sel, used
            self._refresh_soon()
        elif ev == "STATE":
            st = parts[2]
            if st == "idle":
                self._set_device_busy(False)
                return
            self._set_device_busy(True)
            if st == "connect":
                self.prog["value"] = 0
            text = "Verifying (CRC)" if st == "verify" and self.family == "fortior" else self.STATE_TEXT.get(st, st)
            self._set_banner(text + "…", "", "busy")
        elif ev == "PROGRESS":
            self.prog["value"] = int(parts[3])
            self.result_lbl.configure(text=f"{parts[2].capitalize()}  {parts[3]}%")
        elif ev == "CHIP":
            self.write_log(f"Target: {parts[2]} ({parts[3]})")
        elif ev == "TARGET":
            if parts[2] == "present":
                self.write_log("Board detected (auto mode)", "dim")
                settle = (self._saved_settings or {}).get("settle", "500")
                self._set_banner("Board detected", f"Flashing starts in {settle} ms…", "busy")
            else:
                self.write_log("Board removed — waiting for the next one", "dim")
                self._set_banner("Waiting for board", "Place the next board on the fixture.", "idle")
        elif ev == "RESULT":
            self._on_result(line)
        elif ev == "MODE":  # switched with SW2 on the programmer
            mode = parts[2]
            self.write_log("Programmer switched to " + ("auto-detect" if mode == "auto" else "button press")
                           + " (SW2)", "dim")
            if self._saved_settings is not None:
                self._saved_settings["mode"] = mode
            self.mode_var.set(mode)
            self._update_settings_state()
        elif ev == "FAMILY":
            self.write_log(f"Chip family is now {FAMILIES.get(parts[2], {}).get('name', parts[2])}", "dim")
            if self.link.is_open:
                self.refresh_device()
        elif ev == "BOOT":
            self.write_log("Programmer restarted", "dim")
            if self.link.is_open:
                self.refresh_device()
        elif ev == "LINKLOST":
            self.link.close()
            self._set_connected(False)
            self.write_log("Serial link lost — USB cable unplugged?", "err")
        else:
            self.write_log(line, "dim")

    def _on_result(self, line):
        parts = line.split(" ")
        # Log the firmware the programmer actually flashed: the selected slot, which may have been chosen on
        # the programmer's web page. Its name tells the catalog model (Model.image_name).
        img = self.dev_info.get("name", "")
        img = "" if img == "-" else img
        am = next((m for m in self.models if img and m.family == self.family and m.image_name() == img), None)
        model = [am.model, am.version] if am else ["", ""]
        if parts[2] == "PASS":
            ms, chip, devid = parts[3], parts[4], parts[5]
            self.prog["value"] = 100
            msg = f"{chip} programmed and verified in {int(ms) / 1000:.2f} s"
            self._set_banner("✓  PASS", msg, "ok")
            self.write_log(f"PASS  {msg}", "ok")
            self._csv(["PASS", self.family, chip, devid, ms, "", img] + model)
        else:
            counted = parts[3] == "1"
            reason = " ".join(parts[4:])
            self._set_banner("✕  FAIL", reason + ("" if counted else "   (not counted)"), "err")
            self.write_log(f"FAIL  {reason}" + ("" if counted else "  (not counted)"), "err")
            self._csv(["FAIL" if counted else "NO-TARGET", self.family, "", "", "", reason, img] + model)
            m = re.search(r"Unknown chip ID (0x[0-9A-Fa-f]{8})", reason)
            if m:
                self.after(100, self._ask_identify, m.group(1))
        self.bell()

    def _ask_identify(self, devid):
        """An unknown DEV_ID was read: let the user say which chip it is, then teach the programmer."""
        try:
            dev = int(devid, 16)
        except ValueError:
            return
        if not dev or getattr(self, "_identify_open", False):
            return
        pending = [c for c in self.chips if c["id"] == 0]
        win = tk.Toplevel(self)
        win.title("Unknown chip")
        win.configure(bg=C["card"])
        win.transient(self)
        win.resizable(False, False)
        self._identify_open = True

        def close():
            self._identify_open = False
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", close)

        body = ttk.Frame(win, style="Card.TFrame", padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="New chip found", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Label(body, text=f"The connected chip reports DEV_ID 0x{dev:08X}, which the programmer does not "
                             f"know yet.\nWhich chip is on this board? The programmer will remember it.",
                  style="Card.TLabel", justify="left").pack(anchor="w", pady=(4, 12))
        choice = tk.StringVar()
        target = self.dev_info.get("target", "")
        for c in pending:
            ttk.Radiobutton(body, text=f"{c['name']}   ({c['kb']} KB flash)", value=c["name"], variable=choice,
                            style="Card.TRadiobutton").pack(anchor="w", pady=2)
        ttk.Radiobutton(body, text="Another chip (enter the details in the chip table)", value="__other__",
                        variable=choice, style="Card.TRadiobutton").pack(anchor="w", pady=2)
        choice.set(target if any(c["name"] == target for c in pending) else
                   (pending[0]["name"] if pending else "__other__"))

        def ok():
            name = choice.get()
            close()
            if name == "__other__":
                self.last_detect = {"devid": f"0x{dev:08X}"}
                self.chips_dialog()
                return
            chip = next(c for c in pending if c["name"] == name)

            def work():
                self.chips = parse_chips(self.link.request(
                    f"CHIPADD 0x{dev:08X} {chip['name']} {chip['kb']} {chip['page']}"))
                self.ui_q.put(("log", (f"{chip['name']} learned (DEV_ID 0x{dev:08X}). It is recognised from now "
                                       f"on — press FLASH again.", "ok")))
                self.call(self._apply_device_info, self.dev_info, self.chips)
                self.call(self._set_banner, "Chip learned", f"{chip['name']} = DEV_ID 0x{dev:08X}. "
                                                            f"Press FLASH to program it.", "ok")
            self.run_bg("Learn chip", work)

        btns = ttk.Frame(body, style="Card.TFrame")
        btns.pack(fill="x", pady=(14, 0))
        ttk.Button(btns, text="Cancel", command=close).pack(side="right")
        ttk.Button(btns, text="Remember this chip", style="Accent.TButton", command=ok).pack(side="right", padx=6)
        win.grab_set()

    def _csv(self, row):
        header = ["timestamp", "result", "family", "chip", "chip_id", "ms", "message", "image", "model", "version"]
        try:
            if os.path.exists(LOG_CSV):
                with open(LOG_CSV, "r", newline="") as f:
                    old = next(csv.reader(f), [])
                if old != header:  # log from an older UI: keep it under another name
                    os.replace(LOG_CSV, LOG_CSV.replace(".csv", f"_until_{dt.date.today():%Y%m%d}.csv"))
            new = not os.path.exists(LOG_CSV)
            with open(LOG_CSV, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(header)
                w.writerow([dt.datetime.now().isoformat(timespec="seconds")] + row)
        except OSError as e:
            self.write_log(f"Cannot write {LOG_CSV}: {e}", "err")

    def _on_close(self):
        self.link.close()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
