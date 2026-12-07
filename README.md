# Custom privacy image for the Framework Laptop Webcam Module (2nd Gen)

When the camera privacy switch is on, the 2nd-gen Framework webcam keeps streaming but sends a fixed image stored in
its flash instead of the sensor picture. These tools replace that image with your own, from Linux, without
flashing firmware:

- `webcam_privacy_region.py`: backs up, checks and writes the image region in the camera's flash.
- `make_privacy_region.py`: converts a PNG/JPEG into a region file the camera can show, and checks it strictly.

> **Unofficial and use at your own risk.** This writes to the camera's flash through an undocumented Realtek
> vendor interface. It is not supported by Framework or Realtek. The tools refuse anything they were not tested on,
> verify every page they write, and never touch the flash outside the image region. If something goes wrong,
> writing your backup restores the original image. Still, there is no guarantee.

## Supported hardware

Only the **Framework Laptop Webcam Module (2nd Gen)**: USB `32ac:001c`, Realtek RTS5879, **firmware 1.11**
(`bcdDevice 0111`). Check yours with `lsusb -v -d 32ac:001c | grep bcdDevice` (should show `1.11`). Any other camera or firmware version is refused.

The 1st-gen module (Realtek RTS5853, `0bda:5634`) does not work this way: its privacy switch disconnects the camera from USB, so there is no image to replace.

## Requirements

Linux with the `uvcvideo` driver, Python 3.9+, Pillow 9.1+ and `ffmpeg` (used to double-check the JPEG data).
On Debian/Ubuntu: `sudo apt install python3-pil ffmpeg`. No root needed: the camera device is accessible to the
logged-in user.

## Usage

Close every app that might use the camera (browsers with video calls, camera apps) first. Keep the laptop on AC
power and do not suspend, shut down or unplug the camera during a write: an interrupted write can leave a
half-written image, so the privacy picture may be garbage. The tools only touch the image region, so run `write`
again (or write your backup) to repair it.

1. **Back up the original image** (read-only). Keep this file: it is the template for the converter and your way back.

   ```
   python3 webcam_privacy_region.py backup factory-privacy-region.bin
   ```

2. **Convert your image.** For artwork on a plain background (logo, icon, text), use `--native`:

   ```
   python3 make_privacy_region.py my-image.png my-region.bin --template factory-privacy-region.bin \
       --native --background 57 --flatten 16 --preview preview.png
   ```

   Look at `preview.png`: it is decoded from the region file, so it is what the camera will show at 1920x1080.
   If the artwork is too detailed, the tool says so. Then reduce it with `--art-scale 0.9` (or smaller), or allow
   slightly coarser compression with `--quant-scale 2` (visible only as faint ringing around sharp edges).

3. **Write it.** This takes about 2-3 minutes; every page is read back and compared. Before the first page is
   written, the camera's current image is saved to `privacy-region-before-write-<date>-<time>.bin` in the current
   directory (and nothing is written if that fails), so you can always undo the write.

   ```
   python3 webcam_privacy_region.py write my-region.bin --dry-run   # checks only
   python3 webcam_privacy_region.py write my-region.bin
   ```

4. Turn the privacy switch on and open a camera app.

**Restore the original:** `python3 webcam_privacy_region.py write factory-privacy-region.bin` (or the
`privacy-region-before-write-*.bin` file saved by the last write)

### Converter options

| Option | Effect |
|---|---|
| `--native` | Stores only the top part of the frame, down to the artwork, at full resolution. The camera paints the rest in the background colour. Best for logos and text. The artwork must not touch the frame edges. |
| `--art-scale S` | With `--native`: scales the artwork around the frame centre (for example `0.85` or `1.1`). |
| `--quant-scale Q` | With `--native`: coarser JPEG quantisation (`2` or `3`), so larger artwork fits. |
| `--background G` | Grey level (0-255) for padding, transparency and the area the camera fills. |
| `--flatten T` | Snaps greys within ±T of the two main levels to those levels. Removes background grain, which otherwise costs a lot of space. |
| `--fit contain\|cover\|stretch` | How a non-16:9 image is fitted to 1920x1080 (default `contain`). |
| `--auto-fit` | Without `--native`: for full-frame pictures that are too detailed, reduces them to a mosaic of flat 8x8 blocks until they fit. |
| `--preview OUT.png` | Saves what the camera will show. |

## Limitations

- **Greyscale only.** The stored image has one channel; colour is removed by the converter.
- **About 27 KB of compressed data.** That is enough for a sharp logo and a line of text, but not for a photo.
  A photo only fits as a coarse mosaic (`--auto-fit`).
- **Mirroring.** Camera apps usually mirror their own preview, so text can look reversed to you. What the other
  side of a call sees is not mirrored.
- Apps that open the camera **during** a write keep a half-loaded image (often a green band) until they restart the
  stream. Close them while writing.
- Firmware updates: the update packages examined only cover the code area of the flash (0x2000-0x71fff), so an
  update should keep the custom image. This has not been tried with a real update; keep your backup.

## Tests

```
python3 -m unittest test_privacy_image
FW13_FACTORY_REGION=factory-privacy-region.bin python3 -m unittest test_privacy_image   # adds a test on the real image
```

Type check and lint (optional): `uvx --with pillow mypy` and `uvx ruff check .`.

The tests need no camera; they use a synthetic template with the factory header layout.

## How it works

See [FORMAT.md](FORMAT.md) for the region format, the hardware decoder's rules and the extension-unit protocol. All
of it was found by reverse-engineering the camera firmware and testing on a real module.

## Legal

Released under the [MIT License](LICENSE). This is an independent project, not affiliated with or endorsed by
Framework Computer Inc. or Realtek Semiconductor Corp.; the names are used only to say which hardware it works with.
It contains no vendor firmware or code. The format and protocol were worked out by reverse-engineering the
author's own device for interoperability, and you make your own backup of your own camera's image.
