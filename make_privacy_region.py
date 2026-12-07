#!/usr/bin/env python3
"""Convert an image into a privacy-image region file for the Framework Laptop Webcam Module (2nd Gen).

The region file (0xb000 bytes = flash 0x74000..0x7efff) is what webcam_privacy_region.py writes. Format (FORMAT.md):
header 0xa8 bytes (magics, size 0xac64, mode 1 = JPEG, 1920x1080, quant tables @0x20/@0x60, stream lengths @0xa0),
stream1 @0xa8 = FF D8 + headerless baseline greyscale scan + FF D9 + 00 00 00, exactly 0x6c70 bytes (stream2 sits at
0xa8 + 0x6c70, so the length cannot change; a shorter scan is padded with 0xFF fill bytes before FF D9, which JPEG
allows), stream2 and the tail kept from the template. The camera's hardware decoder supplies the JPEG headers
itself: quant table from the region header, standard Annex K Huffman tables, one component, no restart markers.
So the scan must be encoded with exactly those parameters.

Checks (all must pass, otherwise nothing is written):
  template  - your camera's factory region (from `webcam_privacy_region.py backup`), recognised by sha256
  encoding  - baseline SOF0, 8-bit, 1920x1080, one component, quant table == header table, standard DC/AC Huffman
              tables only, no DRI, SOS Ns=1 Td=Ta=0 Ss=0 Se=63 Ah=Al=0, entropy data has no markers (FF always
              followed by 00) and ends with FF D9
  size      - FF D8 + scan + FF D9 + 00 00 00 fits stream1 (0x6c70 bytes)
  layout    - every byte outside the stream1 data identical to the template, except (--native) the image height
              and fill colour and (--quant-scale) the luma quant table; EOI at the original position
  writer    - the writer's own format check accepts the region
  decode    - a JPEG rebuilt from the region alone decodes pixel-identical to the encoder output (Pillow), and
              ffmpeg decodes it without errors to (nearly) the same pixels

Usage: make_privacy_region.py INPUT_IMAGE OUT_REGION.bin --template BACKUP.bin [--native [--art-scale S]
                              [--quant-scale Q]] [--fit contain|cover|stretch] [--background 0-255] [--flatten T]
                              [--auto-fit] [--preview OUT.png]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import pathlib
import struct
import subprocess
import sys
from collections.abc import Callable
from functools import partial
from typing import NamedTuple, TypedDict

from PIL import Image, ImageChops, ImageFilter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))     # also works with python3 -I
import webcam_privacy_region as writer

KNOWN_TEMPLATES = {
    "52f27b11": "factory image, firmware 1.11",
}
REGION_LEN, W, H = 0xb000, 1920, 1080
S1_OFF, S1_LEN = 0xa8, 0x6c70
TAIL = b"\xff\xd9\x00\x00\x00"          # end of stream1 in the original: EOI + 3 zero bytes
MAX_TESTED_FILL = 191                    # largest 0xFF fill run confirmed working on the device

ZIGZAG = [0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7, 14,
          21, 28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31, 39, 46, 53,
          60, 61, 54, 47, 55, 62, 63]
# ITU-T T.81 Annex K.3 luminance tables
STD_DC = (bytes([0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0]), bytes(range(12)))
STD_AC = (bytes([0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7d]), bytes.fromhex(
    "01020300041105122131410613516107227114328191a1082342b1c11552d1f02433627282090a161718191a25262728292a3435363738"
    "393a434445464748494a535455565758595a636465666768696a737475767778797a838485868788898a92939495969798999aa2a3a4a5"
    "a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9fa"))


class Reject(Exception):
    pass


class Info(TypedDict):
    template: str
    scan_bytes: int
    fill: int
    ffmpeg_diff: int
    notes: list[str]


class Converted(NamedTuple):
    region: bytes
    image: Image.Image      # what the camera shows (preview_frame in native mode, else the decoded image)
    info: Info


def need(cond: object, msg: str) -> None:
    if not cond:
        raise Reject(msg)


# ---------- template ----------

def load_template(path: str) -> tuple[bytes, str]:
    t = pathlib.Path(path).read_bytes()
    tag = hashlib.sha256(t).hexdigest()[:8]
    need(tag in KNOWN_TEMPLATES, f"template {path} (sha256 {tag}...) is not a known factory region. Use the backup "
                                 "made before your first write; if it is a factory image this tool does not know yet, "
                                 "please report its sha256")
    need(len(t) == REGION_LEN, "template length")
    need(struct.unpack_from("<II", t, 0xa0) == (S1_LEN, 0x3f4c), "template stream lengths")
    return t, KNOWN_TEMPLATES[tag]


def header_qtable(t: bytes) -> bytes:
    """Luma quant table from the region header, in zigzag order (as stored in a DQT segment)."""
    return bytes(t[0x20:0x60])


# ---------- image preparation ----------

def prepare(src: str, fit: str, background: int) -> tuple[Image.Image, list[str]]:
    im: Image.Image = Image.open(src)
    im.load()
    orig_size = im.size
    notes: list[str] = []
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        bg = Image.new("RGBA", im.size, (background, background, background, 255))
        im = Image.alpha_composite(bg, im.convert("RGBA"))
        notes.append("transparency flattened onto the background")
    if im.mode not in ("L", "1"):
        r, g, b = im.convert("RGB").split()
        if ImageChops.difference(r, g).getbbox() or ImageChops.difference(r, b).getbbox():
            notes.append("colour removed: the camera shows the image in greyscale")
    im = im.convert("L")
    if im.size != (W, H):
        if fit == "stretch":
            im = im.resize((W, H), Image.Resampling.LANCZOS)
        elif fit == "cover":
            s = max(W / im.width, H / im.height)
            r = im.resize((max(W, round(im.width * s)), max(H, round(im.height * s))), Image.Resampling.LANCZOS)
            x, y = (r.width - W) // 2, (r.height - H) // 2
            im = r.crop((x, y, x + W, y + H))
        else:
            s = min(W / im.width, H / im.height)
            r = im.resize((max(1, round(im.width * s)), max(1, round(im.height * s))), Image.Resampling.LANCZOS)
            canvas = Image.new("L", (W, H), background)
            canvas.paste(r, ((W - r.width) // 2, (H - r.height) // 2))
            im = canvas
        notes.append(f"resized from {orig_size[0]}x{orig_size[1]} ({fit})")
    return im, notes


def blockify(im: Image.Image, levels: int | None = None) -> Image.Image:
    small = im.resize((W // 8, H // 8), Image.Resampling.BOX)
    if levels:
        small = small.quantize(levels).convert("L")
    return small.resize((W, H), Image.Resampling.NEAREST)


# ---------- encoding and JPEG checks ----------

def encode(im: Image.Image, qt_zz: bytes) -> bytes:
    natural = [0] * 64
    for i, z in enumerate(ZIGZAG):
        natural[z] = qt_zz[i]
    b = io.BytesIO()
    im.save(b, "JPEG", qtables=[natural], optimize=False, progressive=False, subsampling=0)
    return b.getvalue()


def parse_jpeg(j: bytes) -> tuple[list[tuple[int, bytes]], bytes]:
    """Returns (segments [(marker, payload)], entropy data incl. final FF D9)."""
    need(j[:2] == b"\xff\xd8", "no SOI")
    i = 2
    segs: list[tuple[int, bytes]] = []
    while True:
        need(i + 4 <= len(j) and j[i] == 0xff, f"bad marker at {i}")
        m = j[i + 1]
        ln = struct.unpack_from(">H", j, i + 2)[0]
        segs.append((m, j[i + 4:i + 2 + ln]))
        i += 2 + ln
        if m == 0xda:
            return segs, j[i:]


def check_jpeg(j: bytes, qt_zz: bytes, w: int = W, h: int = H) -> bytes:
    segs, data = parse_jpeg(j)
    markers = [m for m, _ in segs]
    allowed = {0xe0, 0xdb, 0xc0, 0xc4, 0xda}          # APP0 (JFIF) is dropped with the other headers
    need(set(markers) <= allowed, "unexpected segments: " + ", ".join(f"FF{m:02X}" for m in set(markers) - allowed))
    need(markers.count(0xc0) == 1 and markers.count(0xda) == 1, "need exactly one SOF0 (baseline) and one SOS")
    dqt = b"".join(p for m, p in segs if m == 0xdb)
    need(dqt == b"\x00" + qt_zz, "quant table differs from the region header's table (or extra tables)")
    sof = next(p for m, p in segs if m == 0xc0)
    need(struct.unpack(">BHHB", sof[:6]) == (8, h, w, 1), f"SOF must be 8-bit, {w}x{h}, one component")
    need(sof[7] == 0x11 and sof[8] == 0, "component must use sampling 1x1 and quant table 0")
    dht = b"".join(p for m, p in segs if m == 0xc4)
    need(dht == b"\x00" + STD_DC[0] + STD_DC[1] + b"\x10" + STD_AC[0] + STD_AC[1],
         "Huffman tables must be exactly the standard luminance DC/AC tables")
    sos = next(p for m, p in segs if m == 0xda)
    need(sos == bytes([1, sof[6], 0x00, 0, 63, 0]), "SOS must be one component, tables 0/0, Ss=0 Se=63 Ah=Al=0")
    need(data.endswith(b"\xff\xd9"), "scan does not end with EOI")
    body = data[:-2]
    k = body.find(b"\xff")
    while k != -1:
        need(k + 1 < len(body) and body[k + 1] == 0, f"marker inside entropy data at {k} (restart/other marker)")
        k = body.find(b"\xff", k + 2)
    return data


# ---------- region ----------

def build_region(t: bytes, data: bytes, header: bytes | None = None) -> tuple[bytes, int]:
    """data = entropy-coded scan incl. final FF D9; header = patched header (native mode) or None (template's)."""
    body = data[:-2]
    used = 2 + len(body) + len(TAIL)
    need(used <= S1_LEN, f"image too complex: scan needs {used} bytes, stream1 holds {S1_LEN} "
                         f"({used - S1_LEN} too many). Even a flat image needs ~24300 bytes (32400 blocks x ~6 bits "
                         f"of fixed DC+EOB codes), so only ~3.4 KB is left for detail: use large flat areas, few edges "
                         f"(text up to ~70 px, one line), or --auto-fit (8x8 mosaic look)")
    fill = S1_LEN - used
    s1 = b"\xff\xd8" + body + b"\xff" * fill + TAIL
    r = (header or t[:S1_OFF]) + s1 + t[S1_OFF + S1_LEN:]
    return r, fill


HEADER_PATCHABLE = {0x0d, 0x0e, 0x0f, 0x10, 0x15}    # W, H (LE16) and fill Y; nothing else may change
LUMA_QT = set(range(0x20, 0x60))                     # only with --quant-scale


def check_layout(r: bytes, t: bytes, allow_qt: bool = False) -> None:
    need(len(r) == REGION_LEN, "region length")
    changed = {i for i in range(S1_OFF) if r[i] != t[i]}
    allowed = HEADER_PATCHABLE | (LUMA_QT if allow_qt else set())
    need(changed <= allowed, "header changed outside W/H/fill Y" + ("/luma QT" if allow_qt else "") + ": "
         + ", ".join(hex(i) for i in sorted(changed)))
    w, h = struct.unpack_from("<HH", r, 0x0d)
    need(w == W and 8 <= h <= H and h % 8 == 0, f"image size {w}x{h}: width must be 1920, height 8-aligned <= 1080")
    need(r[S1_OFF + S1_LEN:] == t[S1_OFF + S1_LEN:], "stream2/tail changed")
    need(r[S1_OFF:S1_OFF + 2] == b"\xff\xd8", "stream1 SOI")
    need(r[S1_OFF + S1_LEN - len(TAIL):S1_OFF + S1_LEN] == TAIL, "stream1 must end with FF D9 00 00 00")


def writer_gate(r: bytes) -> None:
    errs = writer.validate(r)
    need(not errs, "the writer's format check rejects the region: " + "; ".join(errs))


def rebuild_jpeg(r: bytes) -> bytes:
    """Full JPEG from the region alone, with the headers the camera's decoder uses."""
    def seg(m: int, p: bytes) -> bytes:
        return b"\xff" + bytes([m]) + struct.pack(">H", len(p) + 2) + p
    w, h = struct.unpack_from("<HH", r, 0x0d)
    s1 = r[S1_OFF:S1_OFF + S1_LEN]
    end = s1.rfind(b"\xff\xd9")
    return (b"\xff\xd8" + seg(0xdb, b"\x00" + r[0x20:0x60])
            + seg(0xc0, struct.pack(">BHHB", 8, h, w, 1) + b"\x01\x11\x00")
            + seg(0xc4, b"\x00" + STD_DC[0] + STD_DC[1]) + seg(0xc4, b"\x10" + STD_AC[0] + STD_AC[1])
            + seg(0xda, bytes([1, 1, 0, 0, 63, 0])) + s1[2:end + 2])


def check_decode(r: bytes, encoded: bytes) -> tuple[Image.Image, int]:
    rebuilt = rebuild_jpeg(r)
    w, h = struct.unpack_from("<HH", r, 0x0d)
    a = Image.open(io.BytesIO(rebuilt))
    a.load()
    need(a.size == (w, h) and a.mode == "L", f"rebuilt JPEG decodes as {a.size} {a.mode}")
    need(a.tobytes() == Image.open(io.BytesIO(encoded)).tobytes(), "rebuilt JPEG differs from the encoder output")
    ff = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-f", "mjpeg", "-i", "-", "-f", "rawvideo",
                         "-pix_fmt", "gray", "-"], input=rebuilt, capture_output=True, check=False)
    need(ff.returncode == 0 and not ff.stderr.strip(), "ffmpeg: " + ff.stderr.decode(errors="replace").strip()[-300:])
    need(len(ff.stdout) == w * h, f"ffmpeg decoded {len(ff.stdout)} bytes")
    diff = max(abs(x - y) for x, y in zip(ff.stdout[::97], a.tobytes()[::97]))
    need(diff <= 3, f"ffmpeg and Pillow decodes differ by {diff}")
    return a, diff


# ---------- main ----------

def flatten(im: Image.Image, tolerance: int) -> tuple[Image.Image, tuple[int, int]]:
    """Snap greys within +-tolerance of the two dominant levels to those levels (removes grain/noise)."""
    h = im.histogram()
    a = max(range(256), key=lambda v: h[v])
    b = max((v for v in range(256) if abs(v - a) > 4 * tolerance), key=lambda v: h[v], default=a)
    lut = [a if abs(v - a) <= tolerance else b if abs(v - b) <= tolerance else v for v in range(256)]
    return im.point(lut), (a, b)


def refine(base: Image.Image, mosaic: Image.Image, qt: bytes, budget: int) -> tuple[Image.Image, float]:
    """Blend the mosaic back toward the original while it still fits: uses spare bytes for sharpness and keeps
    the 0xFF fill small."""
    lo, best = 0.0, mosaic
    hi = 1.0
    for _ in range(12):
        a = (lo + hi) / 2
        im = Image.blend(mosaic, base, a)
        if 2 + len(check_jpeg(encode(im, qt), qt)) - 2 + len(TAIL) <= budget:
            lo, best = a, im
        else:
            hi = a
    return best, lo


def convert(src: str, template_path: str, fit: str = "contain", background: int = 0, auto_fit: bool = False,
            flatten_tol: int = 0) -> Converted:
    t, tdesc = load_template(template_path)
    qt = header_qtable(t)
    base, notes = prepare(src, fit, background)
    if flatten_tol:
        base, levels = flatten(base, flatten_tol)
        notes.append(f"flattened greys within +-{flatten_tol} of {levels[0]} and {levels[1]}")
    steps: list[tuple[str, Callable[[Image.Image], Image.Image]]] = [("as is", lambda im: im)]
    if auto_fit:
        # Blur/softening does not help (measured): the cost is edges inside 8x8 blocks. Making every block flat
        # leaves only DC differences, which nearly always fits, at the price of an 8-pixel mosaic look.
        steps.append(("blockify (flat 8x8 blocks)", blockify))
        for lv in (4, 2):
            steps.append((f"blockify + {lv} grey levels", partial(blockify, levels=lv)))
    last: Reject | None = None
    for name, fn in steps:
        im = fn(base)
        enc = encode(im, qt)
        data = check_jpeg(enc, qt)
        try:
            r, fill = build_region(t, data)
        except Reject as e:
            last = e
            continue
        if name != "as is":
            notes.append(f"auto-fit applied: {name}")
            refined, alpha = refine(base, im, qt, S1_LEN - MAX_TESTED_FILL // 2)
            if alpha > 0:
                im = refined
                enc = encode(im, qt)
                data = check_jpeg(enc, qt)
                r, fill = build_region(t, data)
                notes.append(f"refined: blended {alpha:.0%} of the original back in to use the spare bytes")
        check_layout(r, t)
        writer_gate(r)
        decoded, diff = check_decode(r, enc)
        return Converted(r, decoded, {"template": tdesc, "scan_bytes": len(data), "fill": fill,
                                      "ffmpeg_diff": diff, "notes": notes})
    raise last or Reject("no encoding step ran")


def preview_frame(decoded: Image.Image, fill_y: int) -> Image.Image:
    """What the camera shows in 1080p: the image at the top-left at native size, the rest in the fill colour."""
    frame = Image.new("L", (W, H), fill_y)
    frame.paste(decoded, (0, 0))
    return frame


def scaled_qtable(qt: bytes, k: float) -> bytes:
    return bytes(max(1, min(255, round(v * k))) for v in qt)


def convert_native(src: str, template_path: str, fit: str = "contain", background: int = 0, flatten_tol: int = 0,
                   art_scale: float = 1.0, quant_scale: float = 1.0) -> Converted:
    """Store only the top-left part of the frame that contains the artwork, at native resolution (no mosaic).
    Measured on the device: the camera places the image at the frame's top-left corner and paints the
    rest with the header fill colour; the width must stay 1920 (rows are written with a fixed 1920-pixel stride:
    a 1456-wide image came out sheared). So the stored image is 1920 wide and ends just below the artwork."""
    t, tdesc = load_template(template_path)
    qt = header_qtable(t)
    base, notes = prepare(src, fit, background)
    if quant_scale != 1.0:
        qt = scaled_qtable(qt, quant_scale)
        notes.append(f"luma quant table scaled {quant_scale}x (coarser = smaller, more ringing)")
    bg = background
    if flatten_tol:
        base, levels = flatten(base, flatten_tol)
        bg = levels[0]
        notes.append(f"flattened greys within +-{flatten_tol} of {levels[0]} and {levels[1]}")
    if art_scale != 1.0:
        big = base.resize((round(W * art_scale), round(H * art_scale)), Image.Resampling.LANCZOS)
        if flatten_tol:
            big, _ = flatten(big, flatten_tol)
        frame = Image.new("L", (W, H), bg)
        frame.paste(big, ((W - big.width) // 2, (H - big.height) // 2))     # keep the artwork centred in 1080p
        base = frame
        notes.append(f"artwork scaled {art_scale}x")
    # Artwork = clearly non-background areas, ignoring lines/specks thinner than 5 px (e.g. the source image's edge
    # seam). Everything more than ~12 px away from it becomes background: below the stored rows the camera paints
    # the fill colour anyway, so stray pixels would only cost bytes.
    art = base.point(lambda v: 255 if abs(v - bg) > 24 else 0)
    art = art.filter(ImageFilter.MinFilter(5)).filter(ImageFilter.MaxFilter(5))
    box = art.getbbox()
    if box is None:
        raise Reject("no artwork found (image is all background)")
    keep = art.filter(ImageFilter.MaxFilter(25))
    base = Image.composite(base, Image.new("L", base.size, bg), keep)
    x1, y1 = box[2], box[3]
    need(box[0] > 8 and box[1] > 8 and x1 < W - 8 and y1 < H - 8, "artwork touches the frame edge after scaling")

    def crop(w: int, h: int) -> Image.Image:
        return base.crop((0, 0, w, h))

    w = W
    h = min(H, (y1 + 16 + 7) // 8 * 8)
    budget = S1_LEN - MAX_TESTED_FILL // 2

    def used(w: int, h: int) -> int:
        return 2 + len(check_jpeg(encode(crop(w, h), qt), qt, w, h)) - 2 + len(TAIL)
    need(used(w, h) <= S1_LEN, f"artwork too detailed even at native size ({used(w, h)} > {S1_LEN} bytes); "
                               "use a smaller --art-scale")
    grown = True                    # widen the flat border to use spare bytes (keeps the 0xFF fill small)
    while grown:
        grown = False
        for dw, dh in ((0, 16), (0, 8)):
            if w + dw <= W and h + dh <= H and used(w + dw, h + dh) <= budget:
                w, h, grown = w + dw, h + dh, True
                break
    im = crop(w, h)
    enc = encode(im, qt)
    data = check_jpeg(enc, qt, w, h)
    header = bytearray(t[:S1_OFF])
    struct.pack_into("<HH", header, 0x0d, w, h)
    header[0x15] = bg
    header[0x20:0x60] = qt
    r, fill = build_region(t, data, bytes(header))
    notes.append(f"native mode: image {w}x{h} at the frame's top-left, rest painted Y={bg} (U/V unchanged)")
    check_layout(r, t, allow_qt=quant_scale != 1.0)
    writer_gate(r)
    decoded, diff = check_decode(r, enc)
    return Converted(r, preview_frame(decoded, bg), {"template": tdesc, "scan_bytes": len(data), "fill": fill,
                                                     "ffmpeg_diff": diff, "notes": notes})


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--template", required=True, help="your factory region backup (webcam_privacy_region.py backup)")
    ap.add_argument("--fit", choices=("contain", "cover", "stretch"), default="contain")
    ap.add_argument("--background", type=int, default=0, help="grey level for padding/transparency (0-255)")
    ap.add_argument("--auto-fit", action="store_true", help="mosaic (flat 8x8 blocks) until the image fits")
    ap.add_argument("--flatten", type=int, default=0, metavar="T",
                    help="snap greys within +-T of the two dominant levels (removes background grain)")
    ap.add_argument("--native", action="store_true",
                    help="store only the frame's top-left part up to the artwork at native size; the camera paints "
                         "the rest with the fill colour (changes header W/H/fill Y)")
    ap.add_argument("--art-scale", type=float, default=1.0, help="with --native: scale the artwork")
    ap.add_argument("--quant-scale", type=float, default=1.0,
                    help="with --native: scale the luma quant table (2 = coarser: smaller scan, some ringing)")
    ap.add_argument("--preview", help="PNG of what the camera will show (decoded from the region)")
    a = ap.parse_args()
    if not 0 <= a.background <= 255:
        ap.error("--background must be 0-255")
    if os.path.exists(a.output):
        ap.error(f"{a.output} exists; not overwriting")
    try:
        if a.native:
            r, decoded, info = convert_native(a.input, a.template, a.fit, a.background, a.flatten, a.art_scale,
                                              a.quant_scale)
        else:
            r, decoded, info = convert(a.input, a.template, a.fit, a.background, a.auto_fit, a.flatten)
    except Reject as e:
        print("REJECTED:", e)
        return 2
    try:
        with open(a.output, "xb") as f:               # exclusive: never replaces an existing file
            f.write(r)
    except FileExistsError:
        ap.error(f"{a.output} exists; not overwriting")
    if a.preview:
        decoded.save(a.preview)
    for n in info["notes"]:
        print("note:", n)
    print(f"template: {info['template']}")
    print(f"scan {info['scan_bytes']} bytes, stream1 fill {info['fill']} bytes of 0xFF")
    if info["fill"] > MAX_TESTED_FILL:
        print(f"WARNING: fill larger than the {MAX_TESTED_FILL} bytes tested on the device. Valid JPEG, but untested: "
              "check the image with the switch on after writing (restore your backup if it fails).")
    print(f"all checks passed (ffmpeg vs Pillow max diff {info['ffmpeg_diff']})")
    print(f"wrote {a.output} sha256 {hashlib.sha256(r).hexdigest()}")
    print("note: camera apps usually mirror their own preview; the stream itself (what others see) is not mirrored")
    return 0


if __name__ == "__main__":
    sys.exit(main())
