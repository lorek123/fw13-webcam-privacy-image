#!/usr/bin/env python3
"""Back up and write the privacy image of the Framework Laptop Webcam Module (2nd Gen).

The image is stored in the camera's SPI flash at 0x74000..0x7efff (= "user" pages 0x2000..0xc000, 11 pages of
0x1000 bytes), and is reached through the camera's Realtek UVC extension unit (unit 4, selectors 0x0a/0x0b).
See FORMAT.md for the format and the protocol.

  check  REGION.bin            validate a region file (no camera access)
  backup OUT.bin               read the current region from the camera (read-only)
  write  REGION.bin [--dry-run]  validate, then write page by page with read-back verification

Safety:
- Only the Framework webcam 32ac:001c with firmware 1.11 is accepted (the format and commands were worked out on it).
- Only these 11 pages can be written, only with bytes from the region file; every page is read back and compared.
  The settings page before them (serial number, calibration) is never touched.
- The camera's current region must have the expected header before anything is written.
- The camera must not be in use (an app that opens it during the write keeps a half-loaded image until restarted).

No root needed: the camera device node is usually accessible to the logged-in user.
"""
from __future__ import annotations

import ctypes
import fcntl
import glob
import hashlib
import os
import pathlib
import struct
import sys
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Self  # typing.Self needs Python 3.11

UNIT, SEL_CMD, SEL_DATA = 4, 0x0a, 0x0b
SET_CUR, GET_CUR, GET_LEN = 0x01, 0x81, 0x85
UVCIOC_CTRL_QUERY = 0xc0107521
RESET = bytes([0xff, 0, 0, 0, 0, 0, 0, 0])
REGION_LEN, BLOCK_LEN = 0xb000, 0xac64
PAGES = range(0x2000, 0xd000, 0x1000)          # user addresses; flash = 0x72000 + user
# Only the camera this tool was reverse-engineered on (Framework Laptop Webcam Module 2nd Gen, Realtek RTS5879,
# firmware 1.11). Other cameras or firmware may use different flash layouts or commands.
SUPPORTED = {("32ac", "001c", "0111")}


def log(*a: object) -> None:
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def cmd(group: int, op: int, addr: int, n: int) -> bytes:
    return bytes([group, op, addr & 0xff, addr >> 8 & 0xff, n & 0xff, n >> 8, addr >> 16 & 0xff, addr >> 24 & 0xff])


def validate(r: bytes) -> list[str]:
    """Format rules the firmware relies on (FORMAT.md). Returns a list of problems (empty = ok)."""
    errs: list[str] = []
    if len(r) != REGION_LEN:
        return [f"length {len(r):#x} != {REGION_LEN:#x}"]
    m0, size, m8, mode = struct.unpack_from("<IIIB", r, 0)
    w, h = struct.unpack_from("<HH", r, 0x0d)
    l1, l2 = struct.unpack_from("<II", r, 0xa0)
    if m0 != 0x58815881: errs.append("magic @0")
    if m8 != 0xaa55aa55: errs.append("magic @8")
    if size != BLOCK_LEN: errs.append(f"size {size:#x} != {BLOCK_LEN:#x}")
    if mode != 1: errs.append(f"mode {mode} (only 1 = JPEG works; mode 0 renders nothing)")
    if not (w == 1920 and 8 <= h <= 1080 and h % 8 == 0): errs.append(f"{w}x{h} (width must be 1920, height 8-aligned)")
    if l1 > 0x6c70: errs.append(f"stream1 {l1:#x} > 0x6c70")
    if l2 > 0x3f4c: errs.append(f"stream2 {l2:#x} > 0x3f4c")
    if 0xa8 + l1 + l2 > size: errs.append("streams exceed block")
    if r[0xa8:0xaa] != b"\xff\xd8" or b"\xff\xd9" not in r[0xa8 + l1 - 8:0xa8 + l1]: errs.append("stream1 SOI/EOI")
    if set(r[BLOCK_LEN:]) != {0xff}: errs.append("tail after block not FF")
    return errs


class Q(ctypes.Structure):
    _fields_ = [("unit", ctypes.c_uint8), ("selector", ctypes.c_uint8), ("query", ctypes.c_uint8),
                ("size", ctypes.c_uint16), ("data", ctypes.c_void_p)]


def usb_identity(node: str) -> tuple[str, ...]:
    d = os.path.realpath(f"/sys/class/video4linux/{os.path.basename(node)}/device/..")
    return tuple(pathlib.Path(d, a).read_text().strip() for a in ("idVendor", "idProduct", "bcdDevice"))


def find_camera() -> str:
    for node in sorted({os.path.realpath(p) for p in glob.glob("/dev/video*")}):
        try:
            index = pathlib.Path(f"/sys/class/video4linux/{os.path.basename(node)}/index")
            if usb_identity(node) in SUPPORTED and index.read_text().strip() == "0":
                return node
        except OSError:
            continue
    raise SystemExit("no supported camera found (Framework webcam 32ac:001c, firmware 1.11); "
                     "is the camera enabled in the BIOS?")


class Cam:
    def __init__(self, region: bytes | None = None) -> None:
        self.region = region
        self.armed: tuple[int, int] | None = None     # (page, next offset) while a write command is accepted
        node = find_camera()
        if [p for p in glob.glob("/proc/[0-9]*/fd/*") if os.path.realpath(p) == node]:
            raise SystemExit("camera in use; close all camera apps first")
        self.fd = os.open(node, os.O_RDWR)
        try:
            if int.from_bytes(self._io(SEL_DATA, GET_LEN, 2), "little") != 8:
                raise SystemExit("unexpected extension unit data length; stopping")
            self.set_cmd(RESET)
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def _io(self, sel: int, query: int, size: int, payload: bytes | None = None) -> bytes:
        buf = (ctypes.c_uint8 * size)(*(payload or b""))
        fcntl.ioctl(self.fd, UVCIOC_CTRL_QUERY, Q(UNIT, sel, query, size, ctypes.addressof(buf)))
        return bytes(buf)

    def set_cmd(self, p: bytes) -> None:
        ok = p == RESET
        for page in PAGES:
            ok |= self.region is not None and p == cmd(2, 0xa0, page, 0x1000)   # write one allowed page
            ok |= p == cmd(2, 0xd5, 0x72000 + page, 0x1000)                     # read it
        if not ok:
            raise RuntimeError(f"REFUSED command {p.hex(' ')}")
        self._io(SEL_CMD, SET_CUR, 8, p)

    def set_data(self, chunk: bytes) -> None:
        if self.armed is None or self.region is None:
            raise RuntimeError("REFUSED data without a write command")
        page, off = self.armed
        if chunk != self.region[page - 0x2000 + off:page - 0x2000 + off + 8]:
            raise RuntimeError("REFUSED data not from region file")
        self._io(SEL_DATA, SET_CUR, 8, chunk)
        self.armed = (page, off + 8)

    def status(self) -> bytes:
        return self._io(SEL_CMD, GET_CUR, 8)

    def read_page(self, page: int) -> bytes:
        self.set_cmd(cmd(2, 0xd5, 0x72000 + page, 0x1000))
        d = b"".join(self._io(SEL_DATA, GET_CUR, 8) for _ in range(0x1000 // 8))
        st = self.status()
        if st[0] != 0:
            raise RuntimeError(f"read status {st.hex(' ')}")
        return d

    def write_page(self, page: int) -> None:
        if self.region is None:
            raise RuntimeError("REFUSED write without a region file")
        self.set_cmd(cmd(2, 0xa0, page, 0x1000))
        st = self.status()
        if st[0] != 2:
            self.set_cmd(RESET)
            raise RuntimeError(f"write command not accepted: {st.hex(' ')}")
        self.armed = (page, 0)
        try:
            for off in range(0, 0x1000, 8):           # the first, page-aligned chunk makes the firmware erase the page
                self.set_data(self.region[page - 0x2000 + off:page - 0x2000 + off + 8])
        finally:
            self.armed = None
        st = self.status()
        if st[0] != 0:
            self.set_cmd(RESET)
            raise RuntimeError(f"status after page {page:#x}: {st.hex(' ')}")

    def read_region(self) -> bytes:
        return b"".join(self.read_page(p) for p in PAGES)


def do_check(path: str) -> int:
    r = pathlib.Path(path).read_bytes()
    log(f"{path} sha256 {hashlib.sha256(r).hexdigest()}")
    errs = validate(r)
    if errs:
        log("REGION REJECTED:", "; ".join(errs))
        return 2
    log("region passes format checks")
    return 0


def save_new(path: str, data: bytes) -> None:
    """Write a new file, never replacing an existing one."""
    try:
        with open(path, "xb") as f:
            f.write(data)
    except FileExistsError:
        raise SystemExit(f"{path} exists; not overwriting") from None


def do_backup(path: str) -> int:
    if os.path.exists(path):
        raise SystemExit(f"{path} exists; not overwriting")     # fail before the slow camera read
    with Cam() as cam:
        r = cam.read_region()
    errs = validate(r)
    save_new(path, r)
    log(f"saved {path} sha256 {hashlib.sha256(r).hexdigest()}")
    if errs:
        log("WARNING: the camera's region does not pass the format checks:", "; ".join(errs))
        return 1
    log("region passes format checks; keep this file to restore the original image")
    return 0


def do_write(path: str, dry: bool) -> int:
    rc = do_check(path)
    if rc or dry:
        return rc
    region = pathlib.Path(path).read_bytes()
    with Cam(region) as cam:
        return write_region(cam, region)


def write_region(cam: Cam, region: bytes, backup_dir: str = ".") -> int:
    before = {p: cam.read_page(p) for p in PAGES}
    if struct.unpack_from("<III", before[0x2000], 0) != (0x58815881, BLOCK_LEN, 0xaa55aa55):
        log("privacy block header on the camera not as expected; not writing")
        return 3
    equal = sum(before[p] == region[p - 0x2000:p - 0x1000] for p in PAGES)
    log("pages already equal to region:", equal, "/", len(PAGES))
    if equal == len(PAGES):
        cam.set_cmd(RESET)
        log("nothing to write: the camera already has this image")
        return 0
    saved = os.path.join(backup_dir, time.strftime("privacy-region-before-write-%Y%m%d-%H%M%S.bin"))
    try:
        save_new(saved, b"".join(before[p] for p in PAGES))
    except OSError as e:
        log(f"cannot save a backup of the camera's current image ({e}); not writing")
        return 1
    log(f"saved the camera's current image to {saved} (write it back to undo)")
    for page in PAGES:
        if before[page] == region[page - 0x2000:page - 0x1000]:
            continue
        cam.write_page(page)
        same = cam.read_page(page) == region[page - 0x2000:page - 0x1000]
        log(f"page {((page - 0x2000) >> 12) + 1:2d} of {len(PAGES)}: written, verify {'OK' if same else 'MISMATCH'}")
        if not same:
            log("STOPPED: read-back differs. Run the write again; if it keeps failing, write your backup.")
            return 1
    cam.set_cmd(RESET)
    log("all pages written and verified. The new image shows the next time an app starts the camera "
        "with the privacy switch on.")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] in ("check", "write") and not os.path.isfile(argv[1]):
        raise SystemExit(f"{argv[1]}: no such file")
    if len(argv) < 2 or argv[0] not in ("check", "backup", "write") or (argv[0] != "write" and len(argv) != 2) \
            or (argv[0] == "write" and argv[2:] not in ([], ["--dry-run"])):
        print("usage:\n" + __doc__.split("\n\n")[2], file=sys.stderr)
        return 64
    if argv[0] == "check":
        return do_check(argv[1])
    if argv[0] == "backup":
        return do_backup(argv[1])
    return do_write(argv[1], "--dry-run" in argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
