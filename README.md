# FPS1000 HD USB Frame Dump - Summary

## Goal
Extract recorded frames from an FPS1000 HD camera over USB without the vendor software by reading the FT601 bulk stream and turning it into usable images (ideally DNG).

## What We Learned
- The camera enumerates as FTDI FT601 (VID 0x0403, PID 0x601F).
- The FTDI D3XX driver version affects behavior:
  - Driver v1.4: the Python wrapper could not enumerate any devices.
  - Driver v1.3.0.2: device enumeration worked and streaming worked.
- The installed Python package ftd3xx is a ctypes wrapper that uses create() and readPipeEx(), not open().
- Streaming from endpoint 0x82 works reliably with 64 KB reads.
- A single frame captured from the stream is 1,441,792 bytes.
- Frames appear to contain an embedded JPEG block (~19,218 bytes) at different offsets per frame.
- After carving the JPEG out, the remaining payload is 1,422,574 bytes, which does not exactly match raw10/raw12/raw16 sizes.
- DNGs created by the vendor software are 1,855,488 bytes, which aligns with 1280x720 16-bit raw (1,843,200) plus ~12,288 bytes of TIFF/DNG header.

## Files and Purpose
- [ft600_dump_frames.py](ft600_dump_frames.py)
  - Main capture script. Reads from FT601 bulk IN and saves frames to disk.
- [fps1000_discover.py](fps1000_discover.py)
  - Diagnostic tool. Confirms streaming, measures frame size, and captures a small raw sample.
- [fps1000_unpack.py](fps1000_unpack.py)
  - Unpacker for raw10/raw12/raw16 into 16-bit raw output. Includes frame slicing, JPEG carving, and truncation options.
- [fps1000_dng_probe.py](fps1000_dng_probe.py)
  - Searches frames for TIFF/DNG headers and embedded JPEGs; can carve payload and optionally wrap raw into a minimal DNG.

## Commands We Tried
### Discovery (frame size)
- python fps1000_discover.py
  - Found stable reads at 65,536 bytes per transfer.
  - Single-frame capture size: 1,441,792 bytes.

### Capture
- python ft600_dump_frames.py ./output
  - Saved frames as frame_000001.raw, frame_000002.raw, etc.

### DNG probe and JPEG carving
- python fps1000_dng_probe.py ./raw_capture.bin --frame-size 1441792 --max-frames 2 --extract-jpeg
  - Found one JPEG block per frame (~19,218 bytes).
  - No TIFF/DNG header found in-frame.
  - Payload after JPEG carve: 1,422,574 bytes.

### Unpacking attempts
- python fps1000_unpack.py ./raw_capture.bin --frame-size 1441792 --frame-index 0 --width 1280 --height 720 --mode raw10
- python fps1000_unpack.py ./raw_capture.bin --frame-size 1441792 --frame-index 0 --width 1280 --height 720 --mode raw12
- python fps1000_unpack.py ./raw_capture.bin --frame-size 1441792 --frame-index 0 --width 1280 --height 720 --mode raw16
- python fps1000_unpack.py ./raw_capture.bin --frame-size 1441792 --frame-index 0 --width 1280 --height 720 --mode raw12 --carve-jpeg --truncate

Result: outputs look like static in ImageJ, likely due to missing CFA interpretation, incorrect packing, or row padding/stride not yet modeled correctly.

## Status
We can read the stream and capture frame-sized chunks, but the raw payload format is still unknown. There is likely extra structure (embedded JPEG plus padding/stride or other metadata) that needs more reverse engineering to reconstruct a valid 1280x720 16-bit Bayer frame and wrap it into a DNG.

## Known Obstacles
- The payload after JPEG carving does not match raw10/raw12/raw16 byte counts exactly.
- ImageJ does not provide built-in Bayer debayering for headerless raw.
- No TIFF/DNG headers have been found inside frames, so the stream likely contains proprietary packed raw with metadata.

## Next Steps (Not Done)
- Determine row stride and padding by analyzing per-row structure.
- Identify whether the payload is packed 10-bit or 12-bit and confirm byte ordering.
- Extract CFA pattern (RGGB/BGGR/GRBG/GBRG) from vendor DNG or firmware.
- Once raw layout is known, add a proper DNG wrapper that matches vendor files.
