"""Tests for make_privacy_region.py and webcam_privacy_region.py (no camera needed).

They use a synthetic template with the factory header layout. Set FW13_FACTORY_REGION to your camera backup to also
run the round trip on the real factory image.
"""
import contextlib
import hashlib
import io
import os
import random
import struct
import tempfile
import unittest

from PIL import Image, ImageDraw, ImageFont

import make_privacy_region as m
import webcam_privacy_region as w

# Header of the factory region (firmware 1.11): magics, size 0xac64, mode 1, 1920x1080, fill a0 80 80, luma and
# chroma quant tables, stream lengths 0x6c70 / 0x3f4c. Format data only, no image content.
HEADER = bytes.fromhex(
    "8158815864ac000055aa55aa018007380400000000a080800001640020200101100a0c0e0c0a100e0c0e1210101218281a1816161830"
    "22241c283a323c3c3832383640485c4e404456443638506c50565e626668663e4c70787064785c6466621012121814182e1a1a2e6242"
    "38426262626262626262626262626262626262626262626262626262626262626262626262626262626262626262626262626262706c"
    "00004c3f0000")
FACTORY = os.environ.get("FW13_FACTORY_REGION")


def synthetic_template():
    qt = HEADER[0x20:0x60]
    data = m.check_jpeg(m.encode(Image.new("L", (1920, 1080), 0xa0), qt), qt)
    r, _ = m.build_region(b"\xff" * m.REGION_LEN, data, HEADER)        # stream1 from a flat grey image
    s2 = b"\xff\xd8" + bytes(0x3f4c - 2)
    r = r[:m.S1_OFF + m.S1_LEN] + s2 + b"\xff" * (m.REGION_LEN - 0xac64)
    assert len(r) == m.REGION_LEN
    return r


TEMPLATE = synthetic_template()
with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as _tf:
    _tf.write(TEMPLATE)
ORIG = _tf.name
m.KNOWN_TEMPLATES[hashlib.sha256(TEMPLATE).hexdigest()[:8]] = "synthetic test template"


def save(im):
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        im.save(f, format="PNG")
    return f.name


def text_image(bg=57, fg=206, text="Camera is off"):
    im = Image.new("L", (1920, 1080), bg)
    ImageDraw.Draw(im).text((560, 500), text, font=ImageFont.load_default(size=120), fill=fg)
    return im


class Convert(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t, _ = m.load_template(ORIG)

    def test_small_colour_logo_contain(self):
        im = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
        ImageDraw.Draw(im).ellipse((50, 50, 350, 250), fill=(200, 30, 30, 255))
        r, decoded, info = m.convert(save(im), ORIG, background=20)
        self.assertEqual(len(r), 0xb000)
        self.assertEqual(r[:0xa8], self.t[:0xa8])
        self.assertEqual(decoded.size, (1920, 1080))
        self.assertTrue(any("colour removed" in n for n in info["notes"]))
        self.assertTrue(any("transparency" in n for n in info["notes"]))
        self.assertTrue(any("resized from 400x300" in n for n in info["notes"]))

    def test_big_text_needs_auto_fit(self):
        p = save(text_image(30, 230))
        with self.assertRaisesRegex(m.Reject, "too complex"):
            m.convert(p, ORIG)
        _r, _decoded, info = m.convert(p, ORIG, auto_fit=True)
        self.assertIn("auto-fit applied: blockify (flat 8x8 blocks)", info["notes"])
        self.assertLessEqual(info["fill"], m.MAX_TESTED_FILL)

    def test_noise_rejected_even_with_auto_fit(self):
        rnd = random.Random(1)
        im = Image.frombytes("L", (1920, 1080), bytes(rnd.randrange(256) for _ in range(1920 * 1080)))
        with self.assertRaisesRegex(m.Reject, "too complex"):
            m.convert(save(im), ORIG, auto_fit=True)

    def test_cover_and_stretch(self):
        im = Image.new("L", (1000, 1000), 128)
        for fit in ("cover", "stretch"):
            _, decoded, _ = m.convert(save(im), ORIG, fit=fit)
            self.assertEqual(decoded.size, (1920, 1080))

    def test_flatten(self):
        rnd = random.Random(2)
        im = Image.frombytes("L", (64, 64), bytes(50 + rnd.randrange(-5, 6) for _ in range(64 * 64)))
        ImageDraw.Draw(im).rectangle((20, 20, 40, 40), fill=200)
        out, levels = m.flatten(im, 8)
        self.assertEqual(set(out.tobytes()), {levels[0], levels[1]})

    @unittest.skipUnless(FACTORY, "set FW13_FACTORY_REGION to a factory region backup")
    def test_factory_artwork_round_trip(self):
        t, _ = m.load_template(FACTORY)
        art = Image.open(io.BytesIO(m.rebuild_jpeg(t)))
        r, _, info = m.convert(save(art), FACTORY)
        self.assertEqual(r[:0xa8], t[:0xa8])
        self.assertLessEqual(info["fill"], 1000)


class Native(unittest.TestCase):
    def test_native_text(self):
        r, frame, info = m.convert_native(save(text_image()), ORIG, background=57)
        w_, h = struct.unpack_from("<HH", r, 0x0d)
        self.assertEqual(w_, 1920)
        self.assertTrue(h % 8 == 0 and h < 1080)
        self.assertEqual(r[0x15], 57)
        self.assertEqual(frame.size, (1920, 1080))
        self.assertLessEqual(info["fill"], m.MAX_TESTED_FILL)
        self.assertEqual(w.validate(r), [])

    def test_native_quant_scale(self):
        t, _ = m.load_template(ORIG)
        r, _, _ = m.convert_native(save(text_image()), ORIG, background=57, quant_scale=2)
        self.assertEqual(r[0x20:0x60], m.scaled_qtable(t[0x20:0x60], 2))
        self.assertEqual(r[0x60:0xa0], t[0x60:0xa0])           # chroma table untouched
        with self.assertRaisesRegex(m.Reject, "outside"):
            m.check_layout(r, t)                                # QT change needs allow_qt

    def test_artwork_at_edge_rejected(self):
        im = Image.new("L", (1920, 1080), 57)
        ImageDraw.Draw(im).rectangle((0, 400, 300, 600), fill=206)
        with self.assertRaisesRegex(m.Reject, "edge"):
            m.convert_native(save(im), ORIG, background=57)


class JpegChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = HEADER[0x20:0x60]
        cls.im = Image.new("L", (1920, 1080), 60)
        ImageDraw.Draw(cls.im).rectangle((600, 300, 1300, 800), fill=220)

    def enc(self, img=None, **kw):
        nat = [0] * 64
        for i, z in enumerate(m.ZIGZAG):
            nat[z] = self.qt[i]
        b = io.BytesIO()
        (img or self.im).save(b, "JPEG", **({"qtables": [nat]} | kw))
        return b.getvalue()

    def test_good(self):
        m.check_jpeg(m.encode(self.im, self.qt), self.qt)

    def test_rejects(self):
        cases = {
            "optimized Huffman": lambda: self.enc(optimize=True),
            "progressive": lambda: self.enc(progressive=True),
            "colour": lambda: self.enc(self.im.convert("RGB")),
            "wrong size": lambda: self.enc(self.im.resize((1280, 720))),
        }
        for name, make in cases.items():
            with self.subTest(name), self.assertRaises(m.Reject):
                m.check_jpeg(make(), self.qt)
        b = io.BytesIO()
        self.im.save(b, "JPEG", quality=90)
        with self.assertRaisesRegex(m.Reject, "quant table"):
            m.check_jpeg(b.getvalue(), self.qt)

    def test_marker_in_scan_rejected(self):
        j = bytearray(m.encode(self.im, self.qt))
        k = len(j) // 2
        j[k:k + 2] = b"\xff\xd0"             # RST0 inside entropy data
        with self.assertRaisesRegex(m.Reject, "marker inside"):
            m.check_jpeg(bytes(j), self.qt)


class RegionChecks(unittest.TestCase):
    def test_unknown_template(self):
        t = bytearray(TEMPLATE)
        t[0x7000] ^= 1
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(t)
        with self.assertRaisesRegex(m.Reject, "not a known factory region"):
            m.convert(save(Image.new("L", (8, 8))), f.name)

    def test_header_patch_limited(self):
        t, _ = m.load_template(ORIG)
        bad = bytearray(t)
        bad[0x20] ^= 1                              # quant table byte
        with self.assertRaisesRegex(m.Reject, "outside W/H/fill"):
            m.check_layout(bytes(bad), t)
        bad = bytearray(t)
        struct.pack_into("<H", bad, 0x0d, 1456)     # width != 1920 (sheared on the device)
        with self.assertRaisesRegex(m.Reject, "width must be 1920"):
            m.check_layout(bytes(bad), t)

    def test_writer_gate(self):
        bad = bytearray(TEMPLATE)
        bad[0x0c] = 0                               # mode 0: renders nothing on the device
        with self.assertRaisesRegex(m.Reject, "mode 0"):
            m.writer_gate(bytes(bad))
        m.writer_gate(TEMPLATE)


class WriterValidate(unittest.TestCase):
    def test_template_ok(self):
        self.assertEqual(w.validate(TEMPLATE), [])

    def test_rejects(self):
        def patched(off, data):
            r = bytearray(TEMPLATE)
            r[off:off + len(data)] = data
            return bytes(r)
        cases = {
            "length": TEMPLATE[:-1],
            "magic": patched(0, b"\x00"),
            "size": patched(4, struct.pack("<I", 0xac65)),
            "mode": patched(0x0c, b"\x02"),
            "width": patched(0x0d, struct.pack("<H", 1456)),
            "height": patched(0x0f, struct.pack("<H", 1084)),
            "stream1 length": patched(0xa0, struct.pack("<I", 0x6c71)),
            "SOI": patched(0xa8, b"\x00"),
            "tail": patched(0xb000 - 1, b"\x00"),
        }
        for name, r in cases.items():
            with self.subTest(name):
                self.assertTrue(w.validate(r))

    def test_command_allow_list(self):
        self.assertEqual(w.cmd(2, 0xa0, 0x2000, 0x1000), bytes([2, 0xa0, 0, 0x20, 0, 0x10, 0, 0]))
        cam = object.__new__(w.Cam)                  # no device: only the allow-list logic
        cam.region, sent = None, []
        cam._io = lambda *a: sent.append(a)
        cam.set_cmd(w.cmd(2, 0xd5, 0x74000, 0x1000))                         # read: allowed
        for bad in (w.cmd(2, 0xa0, 0x2000, 0x1000),                         # write without a region
                    w.cmd(2, 0xd5, 0x73000, 0x1000),                        # settings page (serial)
                    w.cmd(2, 0xa0, 0x1000, 0x1000)):
            with self.assertRaisesRegex(RuntimeError, "REFUSED"):
                cam.set_cmd(bad)
        cam.region = TEMPLATE
        cam.set_cmd(w.cmd(2, 0xa0, 0xc000, 0x1000))                          # last allowed page
        with self.assertRaisesRegex(RuntimeError, "REFUSED"):
            cam.set_cmd(w.cmd(2, 0xa0, 0xd000, 0x1000))
        self.assertEqual(len(sent), 2)


class FakeCam:
    """In-memory stand-in for w.Cam: a region held as 0x1000-byte pages."""

    def __init__(self, current, region):
        self.region = region
        self.pages = {p: current[p - 0x2000:p - 0x1000] for p in w.PAGES}
        self.written = []

    def read_page(self, page):
        return self.pages[page]

    def write_page(self, page):
        self.written.append(page)
        self.pages[page] = self.region[page - 0x2000:page - 0x1000]

    def set_cmd(self, p):
        pass


class WriteRegion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        new = bytearray(TEMPLATE)
        new[0x5000] ^= 1                            # differs from the camera in exactly one page
        self.new = bytes(new)

    def run_write(self, cam, backup_dir=None):
        with contextlib.redirect_stdout(io.StringIO()):
            return w.write_region(cam, self.new, backup_dir or self.tmp.name)

    def test_saves_current_image_before_writing(self):
        cam = FakeCam(TEMPLATE, self.new)
        self.assertEqual(self.run_write(cam), 0)
        self.assertEqual(cam.written, [0x7000])
        (saved,) = os.listdir(self.tmp.name)
        self.assertTrue(saved.startswith("privacy-region-before-write-"))
        with open(os.path.join(self.tmp.name, saved), "rb") as f:
            self.assertEqual(f.read(), TEMPLATE)    # the camera's previous image, not the new one

    def test_no_write_when_backup_cannot_be_saved(self):
        cam = FakeCam(TEMPLATE, self.new)
        self.assertEqual(self.run_write(cam, os.path.join(self.tmp.name, "missing", "dir")), 1)
        self.assertEqual(cam.written, [])

    def test_nothing_to_write_makes_no_backup(self):
        cam = FakeCam(TEMPLATE, TEMPLATE)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(w.write_region(cam, TEMPLATE, self.tmp.name), 0)
        self.assertEqual((cam.written, os.listdir(self.tmp.name)), ([], []))

    def test_save_new_never_overwrites(self):
        path = os.path.join(self.tmp.name, "x.bin")
        w.save_new(path, b"one")
        with self.assertRaises(SystemExit):
            w.save_new(path, b"two")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"one")


if __name__ == "__main__":
    unittest.main()
