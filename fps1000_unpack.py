#!/usr/bin/env python3
"""Unpack FPS1000 raw frames into 16-bit raw for viewing.

This converts common packed raw formats:
- raw10 (4 pixels in 5 bytes)
- raw12 (2 pixels in 3 bytes)
- raw16 (2 bytes per pixel, little-endian)

It outputs little-endian 16-bit raw that can be opened in RawTherapee/ImageJ
as a headerless raw with known width/height and a Bayer pattern.
"""

from __future__ import annotations

import argparse
import sys
from array import array
from pathlib import Path


JPEG_SOI = b"\xff\xd8"
JPEG_EOI = b"\xff\xd9"


def _unpack_raw10(data: bytes, pixel_count: int) -> array:
    out = array("H")
    out.extend([0] * pixel_count)
    out_i = 0
    for i in range(0, len(data), 5):
        if out_i + 4 > pixel_count:
            break
        b0 = data[i + 0]
        b1 = data[i + 1]
        b2 = data[i + 2]
        b3 = data[i + 3]
        b4 = data[i + 4]
        out[out_i + 0] = b0 | ((b4 & 0x03) << 8)
        out[out_i + 1] = b1 | ((b4 & 0x0C) << 6)
        out[out_i + 2] = b2 | ((b4 & 0x30) << 4)
        out[out_i + 3] = b3 | ((b4 & 0xC0) << 2)
        out_i += 4
    return out


def _unpack_raw12(data: bytes, pixel_count: int) -> array:
    out = array("H")
    out.extend([0] * pixel_count)
    out_i = 0
    for i in range(0, len(data), 3):
        if out_i + 2 > pixel_count:
            break
        b0 = data[i + 0]
        b1 = data[i + 1]
        b2 = data[i + 2]
        out[out_i + 0] = b0 | ((b1 & 0x0F) << 8)
        out[out_i + 1] = (b1 >> 4) | (b2 << 4)
        out_i += 2
    return out


def _unpack_raw16(data: bytes, pixel_count: int) -> array:
    byte_count = pixel_count * 2
    buf = data[:byte_count]
    out = array("H")
    out.frombytes(buf)
    if len(out) > pixel_count:
        del out[pixel_count:]
    return out


def _unpack_with_stride(data: bytes, width: int, height: int, mode: str, stride_bytes: int) -> array:
    pixel_count = width * height
    if mode == "raw10":
        packed_row = (width * 10) // 8
    elif mode == "raw12":
        packed_row = (width * 12) // 8
    elif mode == "raw16":
        packed_row = width * 2
    else:
        raise ValueError(f"Unknown mode: {mode}")

    if stride_bytes <= 0:
        stride_bytes = packed_row

    out = array("H")
    out.extend([0] * pixel_count)
    out_i = 0

    for row in range(height):
        row_start = row * stride_bytes
        row_end = row_start + packed_row
        if row_end > len(data):
            break
        row_data = data[row_start:row_end]
        if mode == "raw10":
            row_pixels = _unpack_raw10(row_data, width)
        elif mode == "raw12":
            row_pixels = _unpack_raw12(row_data, width)
        else:
            row_pixels = _unpack_raw16(row_data, width)
        out[out_i : out_i + width] = row_pixels[:width]
        out_i += width

    return out


def _expected_bytes(pixel_count: int, mode: str) -> int:
    if mode == "raw10":
        return (pixel_count * 10) // 8
    if mode == "raw12":
        return (pixel_count * 12) // 8
    if mode == "raw16":
        return pixel_count * 2
    raise ValueError(f"Unknown mode: {mode}")


def _find_jpeg_blocks(frame: bytes) -> list[tuple[int, int]]:
    blocks: list[tuple[int, int]] = []
    pos = 0
    while True:
        start = frame.find(JPEG_SOI, pos)
        if start == -1:
            break
        end = frame.find(JPEG_EOI, start + 2)
        if end == -1:
            break
        end += 2
        blocks.append((start, end))
        pos = end
    return blocks


def _carve_jpeg(frame: bytes) -> bytes:
    blocks = _find_jpeg_blocks(frame)
    if not blocks:
        return frame
    blocks = sorted(blocks)
    parts = []
    cursor = 0
    for start, end in blocks:
        if start > cursor:
            parts.append(frame[cursor:start])
        cursor = max(cursor, end)
    if cursor < len(frame):
        parts.append(frame[cursor:])
    return b"".join(parts)


def _write_output(out_path: Path, pixels: array) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(pixels.tobytes())


def _process_mode(raw: bytes, pixel_count: int, mode: str, out_path: Path) -> None:
    if mode == "raw10":
        pixels = _unpack_raw10(raw, pixel_count)
    elif mode == "raw12":
        pixels = _unpack_raw12(raw, pixel_count)
    else:
        pixels = _unpack_raw16(raw, pixel_count)
    _write_output(out_path, pixels)


def _score_pixels(pixels: array, width: int, height: int) -> float:
    """Compute a rough smoothness score; lower is more natural."""
    if width * height == 0:
        return float("inf")
    step = max(1, width // 64)
    total = 0
    count = 0
    for y in range(0, height - 1, step):
        row = y * width
        next_row = (y + 1) * width
        for x in range(0, width - 1, step):
            i = row + x
            total += abs(pixels[i] - pixels[i + 1])
            total += abs(pixels[i] - pixels[next_row + x])
            count += 2
    return total / count if count else float("inf")


def _scan_offsets(data: bytes, width: int, height: int, modes: list[str], max_offset: int, step: int) -> list[tuple[float, int, str]]:
    pixel_count = width * height
    results: list[tuple[float, int, str]] = []
    for offset in range(0, max_offset + 1, step):
        if offset >= len(data):
            break
        view = data[offset:]
        for mode in modes:
            expected = _expected_bytes(pixel_count, mode)
            if len(view) < expected:
                continue
            raw = view[:expected]
            if mode == "raw10":
                pixels = _unpack_raw10(raw, pixel_count)
            elif mode == "raw12":
                pixels = _unpack_raw12(raw, pixel_count)
            else:
                pixels = _unpack_raw16(raw, pixel_count)
            score = _score_pixels(pixels, width, height)
            results.append((score, offset, mode))
    results.sort(key=lambda x: x[0])
    return results


def main() -> int:
    p = argparse.ArgumentParser(description="Unpack FPS1000 raw frames to 16-bit raw.")
    p.add_argument("input", help="Input raw frame file")
    p.add_argument("--width", type=int, default=1280, help="Frame width (default: 1280)")
    p.add_argument("--height", type=int, default=720, help="Frame height (default: 720)")
    p.add_argument("--skip", type=int, default=0, help="Bytes to skip at start (default: 0)")
    p.add_argument(
        "--mode",
        choices=["raw10", "raw12", "raw16", "both"],
        default="both",
        help="Packing mode to try (default: both)",
    )
    p.add_argument("--out-prefix", default="unpacked", help="Output filename prefix (default: unpacked)")
    p.add_argument("--stride-bytes", type=int, default=0, help="Row stride in bytes (default: packed row size)")
    p.add_argument("--frame-size", type=int, default=0, help="Frame size for slicing (default: 0 = whole file)")
    p.add_argument("--frame-index", type=int, default=0, help="Which frame to use when slicing (default: 0)")
    p.add_argument("--carve-jpeg", action="store_true", help="Remove embedded JPEG blocks before unpacking")
    p.add_argument("--truncate", action="store_true", help="Truncate payload to expected size for mode")
    p.add_argument("--scan", action="store_true", help="Scan for best offset/mode by smoothness score")
    p.add_argument("--scan-max", type=int, default=65536, help="Max offset to scan (default: 65536)")
    p.add_argument("--scan-step", type=int, default=256, help="Offset step size for scan (default: 256)")
    args = p.parse_args()

    in_path = Path(args.input)
    data = in_path.read_bytes()

    if args.frame_size > 0:
        start = args.frame_index * args.frame_size
        end = start + args.frame_size
        if start < 0 or end > len(data):
            print("ERROR: --frame-size/index out of range", file=sys.stderr)
            return 2
        data = data[start:end]

    if args.carve_jpeg:
        data = _carve_jpeg(data)

    if args.skip < 0 or args.skip >= len(data):
        print("ERROR: --skip is out of range", file=sys.stderr)
        return 2

    data = data[args.skip :]
    pixel_count = args.width * args.height

    modes = [args.mode] if args.mode != "both" else ["raw10", "raw12", "raw16"]

    print(f"Input bytes: {len(data):,d}")
    print(f"Pixels:      {pixel_count:,d} ({args.width}x{args.height})")

    if args.scan:
        results = _scan_offsets(data, args.width, args.height, modes, args.scan_max, args.scan_step)
        print("\nTop scan results (lower score is better):")
        for score, offset, mode in results[:10]:
            print(f"  score={score:10.2f}  offset={offset:6d}  mode={mode}")
        print("\nRe-run with --skip and --mode using the best-looking combination above.")
        return 0

    for mode in modes:
        expected = _expected_bytes(pixel_count, mode)
        if args.stride_bytes > 0:
            raw = data
            out_path = in_path.with_name(f"{args.out_prefix}_{mode}_{args.width}x{args.height}_stride{args.stride_bytes}.raw")
            pixels = _unpack_with_stride(raw, args.width, args.height, mode, args.stride_bytes)
            _write_output(out_path, pixels)
            print(f"Wrote {mode} output with stride: {out_path}")
            continue
        if len(data) < expected:
            print(f"ERROR: Not enough data for {mode} (need {expected:,d} bytes).", file=sys.stderr)
            continue
        if len(data) > expected:
            extra = len(data) - expected
            print(f"Note: {extra:,d} extra bytes beyond {mode} payload.")
            if args.truncate:
                data = data[:expected]
                print("Truncating to expected payload size.")
        raw = data[:expected]
        out_path = in_path.with_name(f"{args.out_prefix}_{mode}_{args.width}x{args.height}.raw")
        _process_mode(raw, pixel_count, mode, out_path)
        print(f"Wrote {mode} output: {out_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
