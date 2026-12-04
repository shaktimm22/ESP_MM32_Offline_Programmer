"""Flash a Keil build through the Offline Programmer: Keil's Flash > Download (F8) runs this tool.

uVision: Options for Target > Utilities > Use External Tool for Flash Programming
    Command:    <this folder>\\keil_flash.bat
    Arguments:  --port COM5 "#H"          ("#H" is the project's HEX file: tick Output > Create HEX File)
                --host 192.168.4.1 "#H"   (over the programmer's Wi-Fi instead of the USB-serial adapter)
    Run Independent: off, so uVision waits and shows this output in the Build Output window.

The image is stored in the programmer's slot of the same name (else the first free slot), selected, and flashed
onto the board on the fixture. When that slot already holds the same image, nothing is uploaded.
Exit code: 0 = PASS (or stored, with --upload-only), 1 = FAIL on the target, 2 = not flashed (file, link, usage).
See README.md, "Flash from Keil".
"""

import argparse
import os
import queue
import re
import sys
import time
import urllib.parse
import urllib.request
import uuid
import zlib

import serial.tools.list_ports

from flasher_core import (CHUNK, DEFAULT_BAUD, FAMILIES, FLASH_BASE, OPT_DEFAULT, LinkError, SerialLink, append_log,
                          describe_ra_layout, device_name, is_bluetooth_port, load_image, parse_chips, parse_kv,
                          parse_list)

EXIT_PASS, EXIT_FAIL, EXIT_ERROR = 0, 1, 2
STAGE_TEXT = {"connect": "Connecting to the target", "erase": "Erasing", "program": "Programming",
              "verify": "Verifying", "protect": "Read-protecting"}


def say(msg=""):
    print(msg, flush=True)  # uVision reads a pipe: flush so each line shows as it happens


# --------------------------------------------------------------------------- transports

class PortInUse(LinkError):
    pass


class SerialProgrammer:
    """The programmer on a COM port (USB-serial adapter on J1 / H1), with the same link as the desktop UI."""

    def __init__(self, port, baud):
        self.where = port
        self.events = queue.Queue()
        self.link = SerialLink(self.events.put)
        try:
            self.link.open(port, baud)
        except serial.SerialException as e:
            if "PermissionError" in str(e) or "Access is denied" in str(e):
                raise PortInUse(f"{port} is in use by another program. Disconnect the Offline Programmer UI (or "
                                f"close the serial monitor), or flash over Wi-Fi with --host 192.168.4.1.") from None
            raise LinkError(f"cannot open {port}: {e}") from None

    def request(self, cmd, timeout=3.0):
        return self.link.request(cmd, timeout)

    def upload(self, data, crc, fields, name, slot):
        """Store an image (BEGIN / DATA / END); returns the END reply (the INFO string)."""
        self.request(f"BEGIN {'slot=%d ' % slot if slot else ''}{len(data)} 0x{crc:08X} {fields} {name}")
        try:
            for off in range(0, len(data), CHUNK):
                self.request(f"DATA {off} {data[off:off + CHUNK].hex()}")
            return self.request("END", timeout=5)
        except Exception:
            try:
                self.request("ABORT")
            except LinkError:
                pass
            raise

    def wait_idle(self, timeout):
        pass  # the programmer answers serial commands only between flashes; request() waits for that

    def mark(self):
        """Drop the events so far: next_event() returns only later ones."""
        while True:
            try:
                self.events.get_nowait()
            except queue.Empty:
                return

    def next_event(self, timeout):
        try:
            line = self.events.get(timeout=timeout)
        except queue.Empty:
            return None
        if line.startswith("@EVT LINKLOST"):
            raise LinkError("serial link lost - USB-serial adapter unplugged?")
        return line

    def close(self):
        self.link.close()


class HttpProgrammer:
    """The programmer over its Wi-Fi access point, through the web UI's HTTP API (same commands and events)."""

    def __init__(self, host):
        self.base = (host if "://" in host else "http://" + host).rstrip("/")
        self.where = self.base
        self.seq = 0
        self.pending = []
        self.busy = False

    def _http(self, path, body=None, headers=None, timeout=10):
        req = urllib.request.Request(self.base + path, data=body, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("ascii", errors="replace")
        except OSError as e:  # URLError, HTTPError, timeouts
            raise LinkError(f"no answer from {self.base} ({getattr(e, 'reason', e)}). Is this PC connected to the "
                            f"programmer's Wi-Fi (MCU-Flasher-XXXX)?") from None

    @staticmethod
    def _reply(text):
        line = (text.strip().splitlines() or [""])[0]
        parts = line.split(" ", 2)
        if len(parts) < 2 or parts[0] not in ("@OK", "@ERR"):
            raise LinkError(f"unexpected reply from the programmer: {line!r}")
        payload = parts[2] if len(parts) > 2 else ""
        if parts[0] == "@ERR":
            raise LinkError(f"{parts[1]}: {payload}")
        return payload

    def request(self, cmd, timeout=5.0):
        return self._reply(self._http("/api/cmd", urllib.parse.urlencode({"c": cmd}).encode(), timeout=timeout))

    def upload(self, data, crc, fields, name, slot):
        """Store an image (multipart POST, as the web page does); returns the END reply (the INFO string)."""
        q = {"size": len(data), "crc": f"0x{crc:08X}", "fields": fields, "name": name}
        if slot:
            q["slot"] = slot
        boundary = uuid.uuid4().hex
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
        text = self._http("/api/upload?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote), body,
                          {"Content-Type": f"multipart/form-data; boundary={boundary}"}, timeout=60)
        return self._reply(text)

    def _poll(self, since):
        """GET /api/events: (sequence number, busy, event lines after `since`)."""
        lines = self._http(f"/api/events?since={since}", timeout=5).splitlines()
        head = lines[0].split() if lines else []
        if len(head) < 2 or not head[0].isdigit():
            raise LinkError(f"unexpected event reply from the programmer: {lines[:1]}")
        return int(head[0]), head[1] == "1", lines[1:]

    def wait_idle(self, timeout):
        deadline = time.time() + timeout
        told = False
        while True:
            _, self.busy, _ = self._poll(0xFFFFFFFF)
            if not self.busy:
                return
            if time.time() > deadline:
                raise LinkError("the programmer stayed busy flashing")
            if not told:
                say("The programmer is flashing a board - waiting for it to finish")
                told = True
            time.sleep(0.5)

    def mark(self):
        self.seq, self.busy, _ = self._poll(0xFFFFFFFF)  # a `since` past the end: the reply's header is the "now"
        self.pending = []

    def next_event(self, timeout):
        deadline = time.time() + timeout
        while not self.pending:
            self.seq, self.busy, lines = self._poll(self.seq)
            self.pending.extend(lines)
            left = deadline - time.time()
            if self.pending or left <= 0:
                break
            time.sleep(min(0.2, left))
        return self.pending.pop(0) if self.pending else None

    def close(self):
        pass


def serial_ports():
    return [p.device for p in sorted(serial.tools.list_ports.comports(), key=lambda p: p.device)
            if not is_bluetooth_port(p)]


def open_serial(port, baud, tries):
    """(programmer, PING reply), or (None, None) when nothing answers on `port`."""
    prog = SerialProgrammer(port, baud)
    time.sleep(0.3)
    for _ in range(tries):
        try:
            return prog, prog.request("PING", timeout=1.5)
        except LinkError:
            pass
    prog.close()
    return None, None


def connect(args):
    if args.host:
        prog = HttpProgrammer(args.host)
        return prog, prog.request("PING")
    if args.port:
        prog, ver = open_serial(args.port, args.baud, tries=3)
        if not prog:
            raise LinkError(f"the programmer did not answer on {args.port} at {args.baud} baud. Check the port (or "
                            f"leave out --port to search all ports). If it was busy flashing, try again.")
        return prog, ver
    ports = serial_ports()
    if not ports:
        raise LinkError("no serial port found. Connect the USB-serial adapter to J1 / H1, or flash over Wi-Fi "
                        "with --host 192.168.4.1.")
    in_use = []
    for port in ports:
        try:
            prog, ver = open_serial(port, args.baud, tries=1)
        except PortInUse:
            in_use.append(port)
            continue
        except LinkError:
            continue
        if prog:
            return prog, ver
    msg = f"no programmer answered on {', '.join(ports)}."
    if in_use:
        msg += (f" In use by another program: {', '.join(in_use)} (the Offline Programmer UI? Disconnect it there, "
                f"or use --host over Wi-Fi).")
    raise LinkError(msg)


# --------------------------------------------------------------------------- flashing

def select_slot(prog, n, head):
    """Select slot n (unless it already is); returns its INFO."""
    return parse_kv(prog.request("INFO" if head["sel"] == n else f"SELECT {n}"))


def mm32_chip(prog, want, base, data):
    """The programmer's name for chip `want` (case-insensitive); checks that the image fits."""
    if want.upper() == "ANY":
        return "ANY"
    chips = parse_chips(prog.request("CHIPS"))
    chip = next((c for c in chips if c["name"].lower() == want.lower()), None)
    if not chip:
        raise ValueError(f"--chip {want}: the programmer knows " + ", ".join(c["name"] for c in chips) + " (or ANY)")
    if base + len(data) > FLASH_BASE + chip["kb"] * 1024:
        raise ValueError(f"the image ({len(data):,} bytes from 0x{base:08X}) does not fit {chip['name']} "
                         f"({chip['kb']} KB)")
    return chip["name"]


def wait_result(prog, timeout):
    """Show the flash stages; returns the RESULT event's fields (PASS <ms> <chip> <id> | FAIL <counted> <msg>)."""
    deadline = time.time() + timeout
    while True:
        left = deadline - time.time()
        if left <= 0:
            raise LinkError(f"no result from the programmer within {timeout:.0f} s")
        line = prog.next_event(min(left, 1.0))
        if not line or not line.startswith("@EVT "):
            continue  # nothing yet, or ESP8266 boot noise
        parts = line.split(" ")
        ev, arg = parts[1], parts[2:]
        if ev == "STATE" and arg and arg[0] in STAGE_TEXT:
            say(f"  {STAGE_TEXT[arg[0]]}...")
        elif ev == "CHIP" and len(arg) >= 2:
            say(f"  Target: {arg[0]} ({arg[1]})")
        elif ev == "RESULT" and arg:
            return arg
        elif ev == "BOOT":
            raise LinkError("the programmer restarted while flashing")


def log_result(args, row):
    if args.no_log:
        return
    try:
        append_log(row)
    except OSError as e:
        say(f"Warning: cannot write the flash log: {e}")


def run(prog, ver, args):
    if not ver.startswith("FLASHER "):
        raise LinkError(f"the programmer runs old firmware ({ver}). Update it with PlatformIO first.")
    try:
        head, slots = parse_list(prog.request("LIST"))
    except LinkError:
        raise LinkError(f"the programmer firmware ({ver}) has no firmware slots. Update it with PlatformIO "
                        f"first.") from None
    family = head["family"]
    if args.family and args.family != family:
        if head["used"]:
            raise LinkError(f"the programmer is set to {FAMILIES[family]['name']} and holds {head['used']} firmware(s) "
                            f"for it. Change the chip family in the UI or web page (it offers to delete them), or "
                            f"leave out --family.")
        prog.request(f"SET family {args.family}")
        family = args.family
    say(f"Offline Programmer on {prog.where}: {ver}, family {FAMILIES[family]['name']}")

    path = args.image
    if not os.path.isfile(path):
        raise ValueError(f"HEX file not found: {path}. In Keil, tick Options for Target > Output > Create HEX File, "
                         f"and build before downloading.")
    try:
        base, data, layout = load_image(path, family)
    except ValueError as e:
        raise ValueError(f"{os.path.basename(path)}: {e}") from None
    crc = zlib.crc32(data)
    # The same name as an upload from the desktop UI, so both use the same slot.
    name = device_name(args.name or os.path.basename(path)[:40])

    same = next((n for n, s in sorted(slots.items()) if s["name"] == name), 0)
    if args.slot and not 1 <= args.slot <= head["max"]:
        raise ValueError(f"--slot must be 1..{head['max']}")
    # The stored image of this name: its "For chip" / option bytes carry over unless given here.
    prev = select_slot(prog, same, head) if same and args.slot in (None, same) else {}

    if family == "mm32":
        chip = mm32_chip(prog, args.chip or prev.get("target") or "ANY", base, data)
        fields = f"0x{base:08X} {chip}"
        same_fields = prev.get("target") == chip and prev.get("base", "").upper() == f"0X{base:08X}"
        say(f"{name}: {len(data):,} bytes at 0x{base:08X}, for chip {chip}, CRC 0x{crc:08X}")
    elif family == "fortior":
        opt = (args.opt or prev.get("opt") or OPT_DEFAULT).upper()
        fields = opt
        same_fields = True  # option bytes are changed in place (OPT), no upload needed
        say(f"{name}: {len(data):,} bytes, option bytes {opt}, CRC 0x{crc:08X}")
    else:
        fields = f"{layout['cf']} {layout['df']}"
        same_fields = prev.get("cf") == str(layout["cf"]) and prev.get("df") == str(layout["df"])
        say(f"{name}: {describe_ra_layout(layout).replace('   ·   ', ', ')}, CRC 0x{crc:08X}")

    stored = slots.get(same)
    if prev and stored and stored["size"] == len(data) and stored["crc"] == crc and same_fields:
        info = prev
        say(f"Slot {same} already holds this image: selected, nothing to upload")
        if family == "fortior" and prev.get("opt", "").upper() != opt:
            info = parse_kv(prog.request(f"OPT {opt}"))
            say(f"Option bytes changed to {opt}")
    else:
        if args.slot and args.slot in slots and slots[args.slot]["name"] != name:
            say(f"Replacing slot {args.slot} ({slots[args.slot]['name'] or 'unnamed'})")
        elif not args.slot and not same and len(slots) >= head["max"]:
            raise LinkError(f"all {head['max']} firmware slots on the programmer are used. Delete one in the UI or "
                            f"web page, or overwrite one with --slot N.")
        prog.wait_idle(60)
        t0 = time.time()
        info = parse_kv(prog.upload(data, crc, fields, name, args.slot or 0))
        say(f"Uploaded to slot {info.get('slot', '?')} in {time.time() - t0:.1f} s (CRC checked by the programmer)")

    if args.upload_only:
        say(f"Stored and selected (slot {info.get('slot', '?')}). Not flashed (--upload-only).")
        return EXIT_PASS

    prog.wait_idle(60)
    prog.mark()
    prog.request("FLASH")
    res = wait_result(prog, args.timeout)
    if res[0] == "PASS":
        ms, chip, devid = (res[1:4] + ["", "", ""])[:3]
        done = "programmed and verified" if info.get("verify", "1") == "1" else "programmed"
        say(f"PASS: {chip} {done} in {int(ms) / 1000:.2f} s")
        log_result(args, ["PASS", family, chip, devid, ms, "", name, "", ""])
        return EXIT_PASS
    counted = len(res) > 1 and res[1] == "1"
    reason = " ".join(res[2:])
    say(f"*** FAIL: {reason}")
    if not counted:
        say("    No target answered: check the fixture, target power, GND and the chip family.")
    log_result(args, ["FAIL" if counted else "NO-TARGET", family, "", "", "", reason, name, "", ""])
    return EXIT_FAIL


def main(argv=None):
    try:  # uVision's pipe uses the ANSI code page: never fail on a path it cannot show
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(
        description="Store a Keil HEX on the Offline Programmer and flash the board on the fixture "
                    "(uVision external flash tool, see README.md).")
    ap.add_argument("image", help='the HEX (or .bin / .srec) to program; in uVision pass "#H"')
    where = ap.add_mutually_exclusive_group()
    where.add_argument("--port", help="COM port of the programmer (default: search every port)")
    where.add_argument("--host", help="programmer address over its Wi-Fi, e.g. 192.168.4.1")
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD, help=f"serial baud rate (default {DEFAULT_BAUD})")
    ap.add_argument("--family", choices=sorted(FAMILIES),
                    help="expected chip family; switches an empty programmer, refuses one holding other firmware")
    ap.add_argument("--chip", help='MM32: "For chip" name from the chip table, or ANY (default: as stored, else ANY)')
    ap.add_argument("--opt", help=f"Fortior: option bytes, 8 hex digits (default: as stored, else {OPT_DEFAULT})")
    ap.add_argument("--slot", type=int, help="store in this slot (default: the slot with the same name, else the "
                                             "first free one)")
    ap.add_argument("--name", help="name stored on the programmer (default: the file name)")
    ap.add_argument("--upload-only", action="store_true", help="store and select the image, do not flash")
    ap.add_argument("--timeout", type=float, default=60, help="seconds to wait for the flash result (default 60)")
    ap.add_argument("--no-log", action="store_true", help="do not append the result to tools/flash_log.csv")
    args = ap.parse_args(argv)
    if args.opt and not re.fullmatch(r"[0-9A-Fa-f]{8}", args.opt):
        ap.error("--opt must be 8 hex digits, e.g. 00F000FF")

    prog = None
    try:
        prog, ver = connect(args)
        return run(prog, ver, args)
    except (LinkError, ValueError, OSError) as e:
        say(f"*** Error: {e}")
        return EXIT_ERROR
    finally:
        if prog:
            prog.close()


if __name__ == "__main__":
    sys.exit(main())
