"""Generates the pinout diagrams in docs/hardware/img/ (MultiFlasher PCB, drawn from the schematic).

    python tools/hardware_diagrams.py [output folder]

Edit the pin tables below when the board changes, then run it again. Plain SVG, no dependencies.
"""
import os
import sys
from xml.sax.saxutils import escape

OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "hardware", "img")
os.makedirs(OUT, exist_ok=True)

C = {
    "target": "#d9480f",
    "ui": "#1971c2",
    "serial": "#2b8a3e",
    "strap": "#868e96",
    "power": "#c92a2a",
    "ink": "#212529",
    "muted": "#6c757d",
    "line": "#495057",
    "fill": "#f8f9fa",
    "pcb": "#e6f2ea",
}
FONT = "font-family=\"Segoe UI, Helvetica, Arial, sans-serif\""
MONO = "font-family=\"Consolas, Menlo, monospace\""


class Svg:
    def __init__(self, w, h, title):
        self.w, self.h = w, h
        self.parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
            f"<title>{escape(title)}</title>",
            '<defs><marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
            f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{C["line"]}"/></marker></defs>',
            f'<rect width="{w}" height="{h}" fill="#ffffff"/>',
        ]

    def add(self, s):
        self.parts.append(s)

    def text(self, x, y, s, size=13, color=None, anchor="start", weight="normal", mono=False, italic=False):
        fam = MONO if mono else FONT
        st = ' font-style="italic"' if italic else ""
        self.add(f'<text x="{x}" y="{y}" {fam} font-size="{size}" fill="{color or C["ink"]}" '
                 f'text-anchor="{anchor}" font-weight="{weight}"{st}>{escape(s)}</text>')

    def rect(self, x, y, w, h, fill="none", stroke=None, rx=4, sw=1.5, dash=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" '
                 f'stroke="{stroke or C["line"]}" stroke-width="{sw}"{d}/>')

    def line(self, x1, y1, x2, y2, color=None, sw=1.5, arrow=False, dash=None):
        a = ' marker-end="url(#arr)"' if arrow else ""
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color or C["line"]}" '
                 f'stroke-width="{sw}"{a}{d}/>')

    def path(self, d, color=None, sw=1.5, arrow=False, fill="none"):
        a = ' marker-end="url(#arr)"' if arrow else ""
        self.add(f'<path d="{d}" fill="{fill}" stroke="{color or C["line"]}" stroke-width="{sw}"{a}/>')

    def circle(self, x, y, r, fill, stroke=None):
        self.add(f'<circle cx="{x}" cy="{y}" r="{r}" fill="{fill}" stroke="{stroke or C["line"]}" stroke-width="1.2"/>')

    def save(self, name):
        self.parts.append("</svg>")
        with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
            f.write("\n".join(self.parts) + "\n")


def legend(s, x, y, items):
    for i, (key, label) in enumerate(items):
        xx = x + i * 150
        s.rect(xx, y - 10, 12, 12, fill=C[key], stroke=C[key], rx=2)
        s.text(xx + 18, y, label, size=12, color=C["muted"])


# ----------------------------------------------------------------- ESP-12 pinout
def esp12():
    s = Svg(980, 520, "MultiFlasher: ESP-12 (U5) pin assignment")
    s.text(490, 30, "ESP-12 module (U5): pin assignment", size=18, anchor="middle", weight="bold")
    s.text(490, 50, "Top view, antenna up. Net names as in the schematic; firmware names from src/pins.h",
           size=12, anchor="middle", color=C["muted"])
    bx, by, bw, bh = 390, 70, 200, 370
    s.rect(bx, by, bw, bh, fill=C["fill"], rx=6, sw=2)
    s.rect(bx + 10, by + 10, bw - 20, 48, fill="#ffffff", dash="4 3", sw=1)
    s.text(bx + bw / 2, by + 39, "antenna (2.4 GHz)", size=12, anchor="middle", color=C["muted"])
    s.text(bx + bw / 2, by + 90, "U5  ESP-12", size=14, anchor="middle", weight="bold")

    left = [  # pin, name, kind, label, sub
        (1, "RST", "strap", "RST", "10k pull-up R1 · H1 pin 3"),
        (2, "ADC", "strap", "not used", "R2 10k to +3V3"),
        (3, "EN", "strap", "EN", "10k pull-up R3"),
        (4, "GPIO16", "strap", "not connected", ""),
        (5, "GPIO14", "ui", "LED", "→ R4 100R → WS2812B chain (PIN_NEOPIXEL)"),
        (6, "GPIO12", "ui", "SW1 / KEY1", "start flashing · R7 10k pull-up (PIN_BUTTON)"),
        (7, "GPIO13", "ui", "SW2 / KEY2", "button ↔ auto mode · R10 pull-up (PIN_BUTTON2)"),
        (8, "VCC", "power", "+3V3", "C2 1µF, C3 0.1µF, C4 0.01µF"),
    ]
    right = [
        (16, "TXD0", "serial", "TX", "→ J1 pin 4 · H1 pin 7"),
        (15, "RXD0", "serial", "RX", "→ J1 pin 5 · H1 pin 2"),
        (14, "GPIO5", "target", "CLK", "SWCLK / FICEK → J2-3, H2-3 (PIN_SWCLK)"),
        (13, "GPIO4", "target", "DATA", "SWDIO / FICED → J2-4, H2-4 (PIN_SWDIO)"),
        (12, "GPIO0", "serial", "IO0", "boot strap, R5 10k pull-up · J1-3, H1-4"),
        (11, "GPIO2", "target", "NRST", "Renesas RES → H2-5 · R6 10k pull-up (PIN_NRST)"),
        (10, "GPIO15", "strap", "boot strap", "R8 10k pull-down"),
        (9, "GND", "power", "GND", ""),
    ]
    y0, dy = by + 120, 30
    for i, (pin, name, kind, label, sub) in enumerate(left):
        y = y0 + i * dy
        s.line(bx - 30, y, bx, y, color=C[kind], sw=3)
        s.text(bx - 26, y - 5, str(pin), size=10, color=C["muted"])
        s.text(bx + 8, y + 4, name, size=12, mono=True)
        s.text(bx - 40, y + 1, label, size=13, anchor="end", weight="bold", color=C[kind])
        if sub:
            s.text(bx - 40, y + 14, sub, size=10.5, anchor="end", color=C["muted"])
    for i, (pin, name, kind, label, sub) in enumerate(right):
        y = y0 + i * dy
        s.line(bx + bw, y, bx + bw + 30, y, color=C[kind], sw=3)
        s.text(bx + bw + 26, y - 5, str(pin), size=10, color=C["muted"], anchor="end")
        s.text(bx + bw - 8, y + 4, name, size=12, mono=True, anchor="end")
        s.text(bx + bw + 40, y + 1, label, size=13, weight="bold", color=C[kind])
        if sub:
            s.text(bx + bw + 40, y + 14, sub, size=10.5, color=C["muted"])
    # bottom flash pins
    names = ["CS0", "MISO", "GPIO9", "GPIO10", "MOSI", "SCLK"]
    for i, n in enumerate(names):
        x = bx + 25 + i * 30
        s.line(x, by + bh, x, by + bh + 18, color=C["strap"], sw=3)
        s.text(x, by + bh + 32, str(17 + i), size=10, anchor="middle", color=C["muted"])
    s.text(bx + bw / 2, by + bh - 12, "pins 17–22: internal flash, do not use", size=10.5, anchor="middle",
           color=C["muted"])
    legend(s, 120, 505, [("target", "target header"), ("ui", "LEDs / buttons"), ("serial", "serial / boot"),
                         ("strap", "strap / unused"), ("power", "power")])
    s.save("esp12-pinout.svg")


# ----------------------------------------------------------------- header helper
def header(s, x, y, pins, title, sub, pitch=34, label_side="right"):
    """Vertical 1xN header. pins = [(num, net, kind, note)]. Pin 1 square pad."""
    n = len(pins)
    s.rect(x, y, 40, n * pitch + 10, fill="#2b2b2b", stroke="#2b2b2b", rx=3)
    s.text(x + 20, y - 26, title, size=14, anchor="middle", weight="bold")
    s.text(x + 20, y - 10, sub, size=10.5, anchor="middle", color=C["muted"])
    for i, (num, net, kind, note) in enumerate(pins):
        cy = y + 5 + pitch / 2 + i * pitch
        if num == 1:
            s.rect(x + 9, cy - 11, 22, 22, fill="#d4a017", stroke="#8a6d0b", rx=1, sw=1)
        else:
            s.circle(x + 20, cy, 11, "#d4a017", "#8a6d0b")
        s.circle(x + 20, cy, 4.5, "#2b2b2b", "#2b2b2b")
        if label_side == "right":
            s.text(x + 50, cy - 4, f"{num}", size=10, color=C["muted"])
            s.text(x + 66, cy + 1, net, size=13, weight="bold", color=C[kind], mono=True)
            if note:
                s.text(x + 66, cy + 15, note, size=10.5, color=C["muted"])
        else:
            s.text(x - 10, cy - 4, f"{num}", size=10, color=C["muted"], anchor="end")
            s.text(x - 26, cy + 1, net, size=13, weight="bold", color=C[kind], mono=True, anchor="end")
            if note:
                s.text(x - 26, cy + 15, note, size=10.5, color=C["muted"], anchor="end")
    return y + n * pitch + 10


# ----------------------------------------------------------------- target headers
def target_headers():
    s = Svg(980, 430, "MultiFlasher: target headers J2, H2 and VDD jumper J3")
    s.text(490, 30, "Target headers: J2 “prg”, H2 and the VDD jumper J3", size=18, anchor="middle",
           weight="bold")
    s.text(490, 50, "Square pad = pin 1. Same signals on J2 and H2; H2 adds NRST for Renesas.", size=12,
           anchor="middle", color=C["muted"])
    header(s, 60, 110, [
        (1, "VDD", "power", "target supply, via J3 + D1"),
        (2, "GND", "power", "required"),
        (3, "CLK", "target", "GPIO5: SWCLK / FICEK"),
        (4, "DATA", "target", "GPIO4: SWDIO / FICED"),
    ], "J2  prg", "1×4, 2.54 mm: MM32, Fortior")
    header(s, 370, 110, [
        (1, "VDD", "power", "target supply, via J3 + D1"),
        (2, "GND", "power", "required"),
        (3, "CLK", "target", "GPIO5: SWCLK"),
        (4, "DATA", "target", "GPIO4: SWDIO"),
        (5, "NRST", "target", "GPIO2: RES, open drain"),
    ], "H2", "1×5, 2.54 mm: all families")

    # J3 jumper sketch
    x0, y0 = 690, 110
    s.text(x0 + 120, y0 - 26, "J3  target VDD select", size=14, anchor="middle", weight="bold")
    s.text(x0 + 120, y0 - 10, "1×3, 2.54 mm · the middle pin feeds VDD through D1", size=10.5, anchor="middle",
           color=C["muted"])
    s.rect(x0 + 50, y0 + 10, 140, 44, fill="#2b2b2b", stroke="#2b2b2b", rx=3)
    labels = [("1", "V_BAT"), ("2", "→ D1 → VDD"), ("3", "+3V3")]
    for i, (n, net) in enumerate(labels):
        cx = x0 + 75 + i * 45
        if n == "1":
            s.rect(cx - 11, y0 + 21, 22, 22, fill="#d4a017", stroke="#8a6d0b", rx=1, sw=1)
        else:
            s.circle(cx, y0 + 32, 11, "#d4a017", "#8a6d0b")
        s.circle(cx, y0 + 32, 4.5, "#2b2b2b", "#2b2b2b")
        s.text(cx, y0 + 72, n, size=10, anchor="middle", color=C["muted"])
    s.text(x0 + 75, y0 + 90, "V_BAT", size=12, anchor="middle", weight="bold", color=C["power"], mono=True)
    s.text(x0 + 165, y0 + 90, "+3V3", size=12, anchor="middle", weight="bold", color=C["power"], mono=True)
    # diode
    dx = x0 + 120
    s.line(dx, y0 + 98, dx, y0 + 122)
    s.path(f"M{dx - 12},{y0 + 122} L{dx + 12},{y0 + 122} L{dx},{y0 + 142} z", fill=C["line"])
    s.line(dx - 12, y0 + 142, dx + 12, y0 + 142, sw=2)
    s.line(dx, y0 + 142, dx, y0 + 166)
    s.text(dx + 18, y0 + 136, "D1 1N4007W", size=11, color=C["muted"])
    s.text(dx, y0 + 182, "VDD (J2-1, H2-1)", size=12, anchor="middle", weight="bold", color=C["power"], mono=True)
    # jumper positions
    yy = y0 + 215
    s.text(x0, yy, "Jumper 1–2:", size=12, weight="bold")
    s.text(x0 + 86, yy, "VDD ≈ V_BAT − 0.7 V  (≈ 2.3 – 3.5 V)", size=12)
    s.text(x0, yy + 20, "Jumper 2–3:", size=12, weight="bold")
    s.text(x0 + 86, yy + 20, "VDD ≈ 3.3 V − 0.7 V  (≈ 2.6 V)", size=12)
    s.text(x0, yy + 40, "No jumper:", size=12, weight="bold")
    s.text(x0 + 86, yy + 40, "target powers itself (VDD not used)", size=12)
    s.text(x0, yy + 66, "Both positions go through D1, so VDD is below", size=11, color=C["power"])
    s.text(x0, yy + 82, "the 3.3 V logic level; see the notes in README.", size=11, color=C["power"])
    legend(s, 60, 410, [("target", "programming signal"), ("power", "power / ground")])
    s.save("target-headers.svg")


# ----------------------------------------------------------------- target wiring sketches
def wiring():
    s = Svg(980, 560, "MultiFlasher: wiring the target per chip family")
    s.text(490, 30, "Wiring a target board, per chip family", size=18, anchor="middle", weight="bold")
    s.text(490, 50, "Keep the wires under 15 cm and run GND next to CLK / DATA", size=12, anchor="middle",
           color=C["muted"])

    def panel(y, title, prog, tgt, note, shifter=False):
        s.text(30, y, title, size=15, weight="bold")
        s.rect(30, y + 12, 170, 30 * len(prog) + 16, fill=C["pcb"], stroke="#2b8a3e")
        s.text(115, y + 30 * len(prog) + 46, "MultiFlasher H2 / J2", size=11, anchor="middle", color=C["muted"])
        tx = 780
        s.rect(tx, y + 12, 170, 30 * len(prog) + 16, fill=C["fill"])
        s.text(tx + 85, y + 30 * len(prog) + 46, tgt, size=11, anchor="middle", color=C["muted"])
        if shifter:
            s.rect(400, y + 30, 180, 30 * (len(prog) - 2) + 4, fill="#fff4e6", stroke=C["target"], dash="5 3")
            s.text(490, y + 24, "level shifter (TXS0102)", size=11, anchor="middle", color=C["target"])
        for i, (a, b, kind, opt) in enumerate(prog):
            yy = y + 36 + i * 30
            s.text(45, yy + 4, a, size=12.5, weight="bold", mono=True, color=C[kind])
            s.text(tx + 155, yy + 4, b, size=12.5, weight="bold", mono=True, color=C[kind], anchor="end")
            dash = "6 4" if opt else None
            if shifter and kind == "target":
                s.line(200, yy, 400, yy, color=C[kind], sw=2.2, dash=dash)
                s.line(580, yy, 780, yy, color=C[kind], sw=2.2, dash=dash, arrow=False)
                s.text(410, yy + 4, "A", size=10, color=C["muted"])
                s.text(570, yy + 4, "B", size=10, color=C["muted"], anchor="end")
            else:
                s.line(200, yy, 780, yy, color=C[kind], sw=2.2, dash=dash)
        s.text(30, y + 30 * len(prog) + 66, note, size=11.5, color=C["muted"])
        return y + 30 * len(prog) + 100

    y = 90
    y = panel(y, "MM32 (SWD)", [
        ("VDD", "VDD", "power", True),
        ("GND", "GND", "power", False),
        ("CLK", "SWCLK  PA15", "target", False),
        ("DATA", "SWDIO  PA14", "target", False),
    ], "MM32F0010 / F0020 board",
        "No NRST. VDD (dashed) only if the programmer powers the board. A 5 V board needs a level shifter.")
    y = panel(y, "Renesas RA2E1 (SWD)", [
        ("VDD", "VCC", "power", True),
        ("GND", "VSS", "power", False),
        ("CLK", "SWCLK  P300", "target", False),
        ("DATA", "SWDIO  P108", "target", False),
        ("NRST", "RES", "target", True),
    ], "RA2E1 board (MD / P201 must stay high)",
        "Use H2 for NRST (recommended: connect under reset). Without it, untick “Use RES pin”.")
    s.save("target-wiring.svg")
    return


def fortior():
    s = Svg(980, 270, "MultiFlasher: wiring a Fortior FU68xx target")
    s.text(30, 30, "Fortior FU68xx (FICE)", size=15, weight="bold")
    s.rect(30, 50, 170, 136, fill=C["pcb"], stroke="#2b8a3e")
    s.text(115, 204, "MultiFlasher J2", size=11, anchor="middle", color=C["muted"])
    s.rect(780, 50, 170, 136, fill=C["fill"])
    s.text(865, 204, "FU68xx board (VDD5 = 5 V)", size=11, anchor="middle", color=C["muted"])
    s.rect(390, 122, 200, 58, fill="#fff4e6", stroke=C["target"], dash="5 3")
    s.text(490, 196, "TXS0102 level shifter", size=11.5, anchor="middle", color=C["target"], weight="bold")
    s.text(400, 212, "VCCA = 3.3 V", size=10.5, color=C["muted"])
    s.text(580, 212, "VCCB = target VDD5", size=10.5, color=C["muted"], anchor="end")
    rows = [("VDD", "not used", "power", None), ("GND", "GND", "power", None),
            ("CLK", "FICEK (RSTN)", "target", "s"), ("DATA", "FICED (P1.2)", "target", "s")]
    for i, (a, b, kind, sh) in enumerate(rows):
        yy = 80 + i * 28
        s.text(45, yy + 4, a, size=12.5, weight="bold", mono=True, color=C[kind])
        s.text(935, yy + 4, b, size=12.5, weight="bold", mono=True, color=C[kind if a != "VDD" else "strap"],
               anchor="end")
        if a == "VDD":
            continue
        if sh:
            s.line(200, yy, 390, yy, color=C[kind], sw=2.2)
            s.line(590, yy, 780, yy, color=C[kind], sw=2.2)
            s.text(400, yy + 4, "A" + str(i - 1), size=10, color=C["muted"])
            s.text(580, yy + 4, "B" + str(i - 1), size=10, color=C["muted"], anchor="end")
        else:
            s.line(200, yy, 780, yy, color=C[kind], sw=2.2)
    s.text(30, 254, "The FU68xx I/O runs at VDD5 (5–5.5 V while programming). The board cannot supply 5 V: power the "
           "target from the fixture and always use the level shifter.", size=11.5, color=C["muted"])
    s.save("target-wiring-fortior.svg")


# ----------------------------------------------------------------- serial headers
def serial():
    s = Svg(980, 500, "MultiFlasher: serial / ESP8266 programming headers J1 and H1")
    s.text(490, 30, "Serial and ESP8266 programming: J1 and H1", size=18, anchor="middle", weight="bold")
    s.text(490, 50, "The USB-C socket only charges the battery: the PC link needs a 3.3 V USB-serial adapter",
           size=12, anchor="middle", color=C["muted"])
    header(s, 60, 110, [
        (1, "+3V3", "power", "only to power the board from the adapter"),
        (2, "GND", "power", ""),
        (3, "IO0", "serial", "GPIO0: hold low at reset = load firmware"),
        (4, "TX", "serial", "ESP8266 TXD0 → adapter RX"),
        (5, "RX", "serial", "ESP8266 RXD0 ← adapter TX"),
    ], "J1", "1×5, 2.54 mm")

    # H1 2x4 top view as drawn in the schematic
    x0, y0 = 560, 110
    s.text(x0 + 110, y0 - 26, "H1", size=14, anchor="middle", weight="bold")
    s.text(x0 + 110, y0 - 10, "2×4 female, 2.54 mm · ESP-01 adapter layout", size=10.5, anchor="middle",
           color=C["muted"])
    s.rect(x0 + 40, y0 + 30, 140, 80, fill="#2b2b2b", stroke="#2b2b2b", rx=3)
    top = [(8, "GND", "power"), (6, "n.c.", "strap"), (4, "IO0", "serial"), (2, "RX", "serial")]
    bot = [(7, "TX", "serial"), (5, "n.c.", "strap"), (3, "RST", "serial"), (1, "3.3V", "power")]
    for row, items in ((0, top), (1, bot)):
        cy = y0 + 52 + row * 36
        for i, (n, net, kind) in enumerate(items):
            cx = x0 + 62 + i * 32
            if n == 1:
                s.rect(cx - 10, cy - 10, 20, 20, fill="#d4a017", stroke="#8a6d0b", rx=1, sw=1)
            else:
                s.circle(cx, cy, 10, "#d4a017", "#8a6d0b")
            s.circle(cx, cy, 4, "#2b2b2b", "#2b2b2b")
            ty = y0 + 20 if row == 0 else y0 + 132
            s.text(cx, ty - (0 if row == 0 else 0), str(n), size=10, anchor="middle", color=C["muted"])
            s.text(cx, ty - 14 if row == 0 else ty + 16, net, size=11.5, anchor="middle", weight="bold",
                   color=C[kind], mono=True)
    s.text(x0 + 110, y0 + 186, "Pins as drawn in the schematic (pin 1 bottom right).", size=10.5,
           anchor="middle", color=C["muted"])
    s.text(x0 + 110, y0 + 202, "Check the silkscreen for the orientation on the PCB.", size=10.5,
           anchor="middle", color=C["muted"])

    # adapter wiring sketch
    y = 340
    s.text(30, y, "USB-serial adapter → J1 (3.3 V logic!)", size=14, weight="bold")
    s.rect(30, y + 14, 150, 104, fill=C["fill"])
    s.text(105, y + 134, "USB-serial adapter", size=11, anchor="middle", color=C["muted"])
    s.rect(560, y + 14, 150, 104, fill=C["pcb"], stroke="#2b8a3e")
    s.text(635, y + 134, "MultiFlasher J1", size=11, anchor="middle", color=C["muted"])
    rows = [("GND", "GND", "power", None), ("TXD", "RX  (5)", "serial", None), ("RXD", "TX  (4)", "serial", None),
            ("DTR / button", "IO0 (3)", "serial", "6 4")]
    for i, (a, b, kind, dash) in enumerate(rows):
        yy = y + 34 + i * 24
        s.text(42, yy + 4, a, size=12, weight="bold", mono=True, color=C[kind])
        s.text(698, yy + 4, b, size=12, weight="bold", mono=True, color=C[kind], anchor="end")
        s.line(180, yy, 560, yy, color=C[kind], sw=2, dash=dash)
    s.text(730, y + 40, "TX and RX cross over.", size=11.5, color=C["muted"])
    s.text(730, y + 58, "To load ESP8266 firmware: hold IO0", size=11.5, color=C["muted"])
    s.text(730, y + 74, "at GND while powering up or resetting", size=11.5, color=C["muted"])
    s.text(730, y + 90, "(RST = H1 pin 3), then upload.", size=11.5, color=C["muted"])
    s.text(730, y + 108, "For the PC app, leave IO0 open.", size=11.5, color=C["muted"])
    s.save("serial-headers.svg")


# ----------------------------------------------------------------- LED chain
def leds():
    s = Svg(980, 330, "MultiFlasher: WS2812B status LED chain and slot numbers")
    s.text(490, 30, "Status LEDs: WS2812B chain (U1 … U8) and firmware slot numbers", size=18, anchor="middle",
           weight="bold")
    s.text(490, 50, "Arranged as in the schematic. LED n is also firmware slot n (white marker when ready).",
           size=12, anchor="middle", color=C["muted"])
    top = [("U1", 1), ("U2", 2), ("U3", 3), ("U4", 4)]
    bot = [("U6", 7), ("U7", 6), ("U8", 5)]
    xs_top = [260, 420, 580, 740]
    xs_bot = [340, 500, 660]
    yt, yb = 120, 230
    # input
    s.text(40, yt - 4, "GPIO14", size=13, weight="bold", color=C["ui"], mono=True)
    s.text(40, yt + 12, "(LED net)", size=10.5, color=C["muted"])
    s.line(110, yt, 150, yt, color=C["ui"], sw=2)
    s.rect(150, yt - 8, 40, 16, fill="#ffffff", stroke=C["ui"], rx=2)
    s.text(170, yt + 26, "R4 100R", size=10.5, anchor="middle", color=C["muted"])
    s.line(190, yt, 228, yt, color=C["ui"], sw=2, arrow=True)

    def led(x, y, u, n):
        s.rect(x - 32, y - 26, 64, 52, fill="#fffbe6", stroke="#b08900", rx=6)
        s.circle(x, y - 2, 13, "#ffffff", "#b08900")
        s.text(x, y + 3, str(n), size=13, anchor="middle", weight="bold")
        s.text(x, y + 42, f"{u} · LED {n} · slot {n}", size=11, anchor="middle", color=C["muted"])
        s.text(x - 28, y - 14, "DIN", size=8.5, color=C["muted"])
        s.text(x + 28, y - 14, "DOUT", size=8.5, color=C["muted"], anchor="end")

    for (u, n), x in zip(top, xs_top):
        led(x, yt, u, n)
    for i in range(3):
        s.line(xs_top[i] + 32, yt, xs_top[i + 1] - 34, yt, color=C["ui"], sw=2, arrow=True)
    for (u, n), x in zip(bot, xs_bot):
        led(x, yb, u, n)
    # U4 -> U8 (right side, down and back)
    s.path(f"M{xs_top[3] + 32},{yt} L{860},{yt} L{860},{yb} L{xs_bot[2] + 34},{yb}", color=C["ui"], sw=2,
           arrow=True)
    s.line(xs_bot[2] - 32, yb, xs_bot[1] + 34, yb, color=C["ui"], sw=2, arrow=True)
    s.line(xs_bot[1] - 32, yb, xs_bot[0] + 34, yb, color=C["ui"], sw=2, arrow=True)
    s.text(40, 300, "Supply: VDD of every LED = V_BAT through R9 1R (C1 1µF). Firmware: PIN_NEOPIXEL 14, "
           "NEOPIXEL_COUNT 7, brightness 60/255 (battery).", size=11.5, color=C["muted"])
    s.save("led-chain.svg")


# ----------------------------------------------------------------- power tree
def power():
    s = Svg(980, 360, "MultiFlasher: power tree")
    s.text(490, 30, "Power tree", size=18, anchor="middle", weight="bold")

    def box(x, y, w, h, t1, t2="", t3="", stroke=None, fill=C["fill"]):
        s.rect(x, y, w, h, fill=fill, stroke=stroke or C["line"])
        s.text(x + w / 2, y + 22, t1, size=13, anchor="middle", weight="bold")
        if t2:
            s.text(x + w / 2, y + 40, t2, size=11, anchor="middle", color=C["muted"])
        if t3:
            s.text(x + w / 2, y + 56, t3, size=11, anchor="middle", color=C["muted"])

    box(30, 70, 150, 70, "USB-C (USB1)", "VBUS → V_IN, 5 V", "charge only, no data")
    box(250, 70, 170, 70, "TP4056 (U9)", "charger, R11 3k ≈ 400 mA", "LED1 done · LED2 charging")
    box(500, 70, 150, 70, "Li-ion cell (CN1)", "2-pin XH 2.54", "pin 2 = V_BAT, pin 1 = GND")
    box(500, 200, 150, 70, "LDO (U10)", "V_BAT → +3V3", "LDL1117S50R (see note)", stroke=C["power"])
    box(740, 200, 200, 70, "ESP-12 (U5)", "+3V3 · ~80 mA, peaks 400 mA", "R/C at VCC: C2, C3, C4")
    box(740, 70, 200, 70, "WS2812B × 7", "VDD = V_BAT via R9 1R", "~400 mA at full white")
    box(250, 200, 170, 90, "J3 → D1 → VDD", "jumper 1–2: V_BAT", "jumper 2–3: +3V3", )
    s.text(335, 278, "to J2-1 / H2-1", size=11, anchor="middle", color=C["muted"])
    s.line(180, 105, 248, 105, sw=2, arrow=True, color=C["power"])
    s.text(214, 98, "V_IN", size=11, anchor="middle", color=C["power"], mono=True)
    s.line(420, 105, 498, 105, sw=2, arrow=True, color=C["power"])
    s.text(459, 98, "V_BAT", size=11, anchor="middle", color=C["power"], mono=True)
    s.line(650, 105, 738, 105, sw=2, arrow=True, color=C["power"])
    s.line(575, 140, 575, 198, sw=2, arrow=True, color=C["power"])
    s.line(650, 235, 738, 235, sw=2, arrow=True, color=C["power"])
    s.text(694, 228, "+3V3", size=11, anchor="middle", color=C["power"], mono=True)
    s.path("M540,140 L540,170 L380,170 L380,198", sw=2, arrow=True, color=C["power"])
    s.path("M560,270 L560,300 L440,300 L440,250 L422,250", sw=2, arrow=True, color=C["power"])
    s.text(500, 316, "+3V3", size=11, anchor="middle", color=C["power"], mono=True)
    s.text(30, 345, "Note: U10 is marked LDL1117S50R (5.0 V output). For a 3.3 V rail it should be LDL1117S33R; "
           "check the fitted part before connecting a target.", size=11.5, color=C["power"])
    s.save("power-tree.svg")


esp12()
target_headers()
wiring()
fortior()
serial()
leds()
power()
print("ok")
