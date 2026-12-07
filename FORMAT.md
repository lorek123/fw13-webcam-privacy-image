# Privacy image: format and protocol

Applies to the Framework Laptop Webcam Module (2nd Gen), Realtek RTS5879, firmware 1.11. Found by reverse-engineering
the camera firmware and confirmed by tests on a real module. Addresses are flash offsets unless noted.

## Where it lives

| Flash | "User" address | Content |
|---|---|---|
| 0x00000-0x71fff | - | boot code (0x0-0x1fff) and two firmware banks (firmware updates cover 0x2000-0x71fff) |
| 0x72000-0x72fff | 0x0000 | unused (erased) |
| 0x73000-0x73fff | 0x1000 | **settings record: serial number, calibration. Never write.** |
| 0x74000-0x7efff | 0x2000-0xcfff | **privacy image block** (0xac64 bytes used, rest 0xFF): what these tools handle |

The firmware loads the block when a stream starts with the privacy switch on. The hardware JPEG decoder decodes it
into the frame buffer, and the camera sends that frame in every format and resolution, scaled by the normal output
pipeline.

## Block layout (0xb000-byte region file)

| Offset | Size | Field |
|---|---|---|
| 0x00 | 4 | magic `81 58 81 58` (0x58815881) |
| 0x04 | 4 | block size 0xac64 |
| 0x08 | 4 | magic `55 aa 55 aa` |
| 0x0c | 1 | mode: 1 = JPEG (0 = 2-bit tiled bitmap: see below) |
| 0x0d | 2+2 | width, height (LE16); factory 1920x1080 |
| 0x11 | 4 | unused here (0) |
| 0x15 | 3 | fill colour Y, U, V (factory `a0 80 80`) |
| 0x18 | 8 | other settings, kept as is |
| 0x20 | 64 | luma quantisation table (zigzag order) |
| 0x60 | 64 | chroma quantisation table (unused: the image is greyscale) |
| 0xa0 | 4+4 | stream1 length 0x6c70, stream2 length 0x3f4c |
| 0xa8 | 0x6c70 | stream1: `FF D8`, entropy-coded scan, `FF D9`, `00 00 00` |
| 0x6d18 | 0x3f4c | stream2: copied to a separate hardware buffer; kept unchanged |
| 0xac64 | - | `FF` up to 0xb000 |

stream1 has a fixed length because stream2 is found right after it. A shorter scan is padded with `FF` fill bytes
before `FF D9`, which JPEG allows. Fill runs of up to 193 bytes have been tested.

## What the hardware decoder accepts

The decoder supplies its own JPEG headers, so the scan must be encoded with exactly these parameters:

- baseline, 8-bit, **one component** (greyscale), sampling 1x1;
- quantisation table = the table in the block header (0x20);
- the standard ITU-T T.81 Annex K luminance DC/AC Huffman tables;
- no restart markers or other markers inside the entropy data.

**Size.** stream1 holds about 27 KB of scan data. A flat 1920x1080 image already needs about 24 KB of that, because
every one of the 32400 8x8 blocks costs a few bits. Only about 3.4 KB is left for detail, which is why full-frame
images become a mosaic.

**Smaller images (`--native`).** The header width/height can be smaller than the frame:

- The image is placed at the **top-left** corner, at native size (not scaled, not centred).
- Everything outside it is painted with the header fill colour (Y from 0x15; keep U/V at 0x80 for grey).
- **The width must stay 1920.** Rows are written with a fixed 1920-pixel stride, so a narrower image comes out
  sheared. The height can be any multiple of 8 up to 1080.

So a region that stops just below the artwork costs far fewer blocks. The space saved goes into a sharp image.

**Coarser quantisation (`--quant-scale`).** The decoder uses whatever luma table the header holds. Scaling it by 2 or
3 makes the scan much smaller. The cost is faint ringing around sharp edges.

**Mode 0 does not work.** The firmware has a second format: a 2-bit-per-pixel bitmap with a 4-colour palette, stored
as up to 255 tiles. A test region in this format cleared the frame buffer to zero (a uniform green frame), but the
palette and tiles never appeared. The writer refuses mode 0.

## Extension-unit protocol

Realtek vendor extension unit `{1229a78c-47b4-4094-b0ce-db07386fb938}`, unit 4, accessed with `UVCIOC_CTRL_QUERY`:

- selector 0x0a: command (SET_CUR, 8 bytes `[group, opcode, addr0, addr1, len0, len1, addr2, addr3]`) and status
  (GET_CUR, byte 0);
- selector 0x0b: data in 8-byte chunks (GET_CUR to read, SET_CUR to write); the address advances automatically.

Commands used:

| Command | Meaning |
|---|---|
| `ff 00 00 00 00 00 00 00` | reset the command state |
| `02 d5 <flash addr> <len>` | read flash (read-only) |
| `02 a0 <user addr> <len>` | write to the user area (flash = 0x72000 + user address). Status 2 = ready for data. The firmware erases a 4 KB page when a write starts at its boundary, then programs the data and re-protects the flash. |

A write must stay within one 4 KB page. The writer sends one page at a time: the command, then 512 data chunks, then
a status check, then a read-back compared byte for byte. It only allows pages 0x2000-0xc000, and only bytes from the
region file.

**Apps opening the camera mid-write.** An app that starts a stream during a write loads a half-written block and
keeps showing it (often a green band) until it restarts the stream.
