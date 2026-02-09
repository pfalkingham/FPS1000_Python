#!/usr/bin/env python3
"""Probe FPS1000 frames for TIFF/DNG headers and optionally wrap raw into DNG.

Usage examples:
  python fps1000_dng_probe.py frame_000001.raw --write-dng
  python fps1000_dng_probe.py raw_capture.bin --frame-size 1441792 --max-frames 2 --write-dng

If a TIFF header is found, the script will parse IFD tags and try to extract
strip data. If no TIFF header is found, it can build a minimal DNG using the
raw payload from the frame (optionally with --skip).
"""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path
from typing import Iterable


TIFF_LITTLE = b"II*\x00"
TIFF_BIG = b"MM\x00*"
JPEG_SOI = b"\xff\xd8"
JPEG_EOI = b"\xff\xd9"


def _iter_frames(data: bytes, frame_size: int) -> Iterable[bytes]:
    if frame_size <= 0:
        yield data
        return
    for i in range(0, len(data), frame_size):
        chunk = data[i : i + frame_size]
        if len(chunk) < frame_size:
            break
        yield chunk


def _find_tiff_headers(frame: bytes) -> list[int]:
    offsets: list[int] = []
    start = 0
    while True:
        pos = frame.find(TIFF_LITTLE, start)
        if pos == -1:
            break
        offsets.append(pos)
        start = pos + 1
    return offsets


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


def _carve_payload(frame: bytes, blocks: list[tuple[int, int]]) -> bytes:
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


def _find_stride_candidates(payload_size: int, width: int, height: int) -> list[str]:
    candidates = []
    packed_row_raw10 = (width * 10) // 8
    packed_row_raw12 = (width * 12) // 8
    packed_row_raw16 = width * 2

    for mode, row_bytes in [("raw10", packed_row_raw10), ("raw12", packed_row_raw12), ("raw16", packed_row_raw16)]:
        for stride in range(row_bytes, row_bytes + 257, 1):
            total_rows = stride * height
            if total_rows > payload_size + 512:
                break
            for header in range(0, 513, 1):
                remaining = payload_size - header
                if remaining < 0:
                    break
                trailer = remaining - total_rows
                if 0 <= trailer <= 512:
                    if stride % 16 == 0:
                        candidates.append(
                            f"{mode}: stride={stride} header={header} trailer={trailer}"
                        )
        
    return candidates


def _read_struct(fmt: str, data: bytes, offset: int) -> tuple:
    size = struct.calcsize(fmt)
    return struct.unpack(fmt, data[offset : offset + size])


def _parse_ifd(data: bytes, base: int, endian: str, offset: int) -> list[dict]:
    entries: list[dict] = []
    fmt_short = endian + "H"
    fmt_long = endian + "I"
    (count,) = _read_struct(fmt_short, data, offset)
    pos = offset + 2
    for _ in range(count):
        tag, typ, count_val, value_or_offset = _read_struct(endian + "HHII", data, pos)
        pos += 12
        entries.append(
            {
                "tag": tag,
                "type": typ,
                "count": count_val,
                "value_or_offset": value_or_offset,
            }
        )
    return entries


def _type_size(typ: int) -> int:
    sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1}
    return sizes.get(typ, 1)


def _read_value(data: bytes, base: int, endian: str, entry: dict):
    typ = entry["type"]
    count = entry["count"]
    value_or_offset = entry["value_or_offset"]
    size = _type_size(typ) * count

    if size <= 4:
        raw = struct.pack(endian + "I", value_or_offset)[:size]
        return _decode_value(raw, typ, count, endian)

    offset = base + value_or_offset
    raw = data[offset : offset + size]
    return _decode_value(raw, typ, count, endian)


def _decode_value(raw: bytes, typ: int, count: int, endian: str):
    if typ == 2:
        return raw.rstrip(b"\x00").decode(errors="ignore")
    if typ == 3:
        fmt = endian + "H" * count
        return list(struct.unpack(fmt, raw))
    if typ == 4:
        fmt = endian + "I" * count
        return list(struct.unpack(fmt, raw))
    if typ == 5:
        out = []
        for i in range(0, len(raw), 8):
            num, den = struct.unpack(endian + "II", raw[i : i + 8])
            out.append((num, den))
        return out
    return list(raw)


def _summarize_tags(data: bytes, base: int, endian: str, entries: list[dict]) -> dict:
    tags = {}
    for e in entries:
        tags[e["tag"]] = _read_value(data, base, endian, e)
    return tags


def _extract_strips(data: bytes, base: int, tags: dict) -> bytes | None:
    strip_offsets = tags.get(273)
    strip_counts = tags.get(279)
    if not strip_offsets or not strip_counts:
        return None
    if isinstance(strip_offsets, int):
        strip_offsets = [strip_offsets]
    if isinstance(strip_counts, int):
        strip_counts = [strip_counts]
    if len(strip_offsets) != len(strip_counts):
        return None
    parts = []
    for off, count in zip(strip_offsets, strip_counts):
        start = base + int(off)
        end = start + int(count)
        parts.append(data[start:end])
    return b"".join(parts)


def _make_dng(
    payload: bytes,
    width: int,
    height: int,
    bits: int,
    cfa: str,
    out_path: Path,
) -> None:
    endian = "<"
    cfa_map = {
        "rggb": [0, 1, 1, 2],
        "bggr": [2, 1, 1, 0],
        "grbg": [1, 0, 2, 1],
        "gbrg": [1, 2, 0, 1],
    }
    cfa_bytes = bytes(cfa_map.get(cfa, cfa_map["rggb"]))

    entries = []

    def add(tag, typ, count, value):
        entries.append((tag, typ, count, value))

    add(256, 4, 1, width)  # ImageWidth
    add(257, 4, 1, height)  # ImageLength
    add(258, 3, 1, bits)  # BitsPerSample
    add(259, 3, 1, 1)  # Compression = none
    add(262, 3, 1, 32803)  # Photometric = CFA
    add(277, 3, 1, 1)  # SamplesPerPixel
    add(278, 4, 1, height)  # RowsPerStrip
    add(279, 4, 1, len(payload))  # StripByteCounts
    add(33421, 3, 2, [2, 2])  # CFARepeatPatternDim
    add(33422, 1, 4, list(cfa_bytes))  # CFAPattern
    add(50706, 1, 4, [1, 4, 0, 0])  # DNGVersion 1.4.0.0
    add(50707, 1, 4, [1, 1, 0, 0])  # DNGBackwardVersion 1.1.0.0
    add(50708, 2, len("FPS1000HD") + 1, "FPS1000HD")  # UniqueCameraModel

    # Build IFD
    ifd_count = len(entries)
    ifd_header = struct.pack(endian + "H", ifd_count)

    extra = bytearray()
    ifd_entries = bytearray()

    # IFD starts at offset 8
    ifd_start = 8
    entry_start = ifd_start + 2
    entry_bytes = 12 * ifd_count
    next_ifd_offset = 0
    data_offset = entry_start + entry_bytes + 4

    def pack_value(typ, count, value):
        if typ == 3:
            raw = struct.pack(endian + "H" * count, *value) if isinstance(value, list) else struct.pack(endian + "H", value)
        elif typ == 4:
            raw = struct.pack(endian + "I" * count, *value) if isinstance(value, list) else struct.pack(endian + "I", value)
        elif typ == 1:
            raw = bytes(value) if isinstance(value, list) else bytes([value])
        elif typ == 2:
            raw = (value + "\x00").encode()
        else:
            raw = bytes(value)
        return raw

    # Placeholder for strip offsets, we will set it after IFD sizes
    strip_offset_index = None

    for idx, (tag, typ, count, value) in enumerate(entries):
        if tag == 273:
            strip_offset_index = idx
        raw = pack_value(typ, count, value)
        if len(raw) <= 4:
            value_bytes = raw.ljust(4, b"\x00")
            ifd_entries += struct.pack(endian + "HHI", tag, typ, count) + value_bytes
        else:
            ifd_entries += struct.pack(endian + "HHI", tag, typ, count)
            ifd_entries += struct.pack(endian + "I", data_offset + len(extra))
            extra += raw

    ifd_block = ifd_header + ifd_entries + struct.pack(endian + "I", next_ifd_offset) + extra

    # Compute payload offset and patch StripOffsets
    payload_offset = ifd_start + len(ifd_block)

    # Patch the strip offset entry in-place
    if strip_offset_index is not None:
        entry_pos = 2 + strip_offset_index * 12
        tag, typ, count, _ = struct.unpack(endian + "HHI", ifd_block[entry_pos : entry_pos + 8])
        if typ == 4 and count == 1:
            ifd_block = (
                ifd_block[: entry_pos + 8]
                + struct.pack(endian + "I", payload_offset)
                + ifd_block[entry_pos + 12 :]
            )

    # TIFF header
    header = b"II" + struct.pack(endian + "H", 42) + struct.pack(endian + "I", ifd_start)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(header)
        f.write(ifd_block)
        f.write(payload)


def main() -> int:
    p = argparse.ArgumentParser(description="Probe FPS1000 frames for TIFF/DNG headers and wrap raw into DNG.")
    p.add_argument("input", help="Input file (frame or capture) to probe")
    p.add_argument("--frame-size", type=int, default=1_441_792, help="Frame size for splitting (default: 1,441,792)")
    p.add_argument("--max-frames", type=int, default=3, help="Max frames to probe (default: 3)")
    p.add_argument("--out-dir", default="probe_out", help="Output directory (default: probe_out)")
    p.add_argument("--width", type=int, default=1280, help="Frame width (default: 1280)")
    p.add_argument("--height", type=int, default=720, help="Frame height (default: 720)")
    p.add_argument("--bits", type=int, default=16, help="Bits per sample for DNG wrap (default: 16)")
    p.add_argument("--cfa", default="rggb", help="CFA pattern: rggb, bggr, grbg, gbrg (default: rggb)")
    p.add_argument("--skip", type=int, default=0, help="Skip N bytes before using raw payload (default: 0)")
    p.add_argument("--write-dng", action="store_true", help="Write a minimal DNG from extracted/raw payload")
    p.add_argument("--extract-jpeg", action="store_true", help="Extract embedded JPEGs if found")
    args = p.parse_args()

    in_path = Path(args.input)
    data = in_path.read_bytes()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    for idx, frame in enumerate(_iter_frames(data, args.frame_size)):
        if idx >= args.max_frames:
            break
        print(f"\n=== Frame {idx} ===")
        jpeg_blocks = _find_jpeg_blocks(frame)
        if jpeg_blocks:
            print(f"Found {len(jpeg_blocks)} JPEG block(s):")
            for j, (start, end) in enumerate(jpeg_blocks):
                print(f"  JPEG {j}: offset {start}..{end} ({end - start:,d} bytes)")
                if args.extract_jpeg:
                    out_jpg = out_dir / f"frame_{idx:06d}_jpeg_{j}.jpg"
                    out_jpg.write_bytes(frame[start:end])
        else:
            print("No JPEG blocks found.")

        headers = _find_tiff_headers(frame)
        if not headers:
            print("No TIFF header found in frame.")
            payload = _carve_payload(frame, jpeg_blocks)[args.skip :]
            raw16_size = args.width * args.height * 2
            raw12_size = (args.width * args.height * 12) // 8
            raw10_size = (args.width * args.height * 10) // 8
            print(f"Payload size after JPEG carve/skip: {len(payload):,d} bytes")
            if len(payload) in (raw16_size, raw12_size, raw10_size):
                if len(payload) == raw16_size:
                    print("Payload matches raw16 size.")
                elif len(payload) == raw12_size:
                    print("Payload matches raw12 size.")
                else:
                    print("Payload matches raw10 size.")
            else:
                print("Payload size does not match raw10/raw12/raw16.")
                if len(payload) > raw12_size:
                    delta = len(payload) - raw12_size
                    print(f"If raw12, drop trailing {delta} bytes after carving JPEG.")
                candidates = _find_stride_candidates(len(payload), args.width, args.height)
                if candidates:
                    print("Possible stride/header candidates (aligned to 16-byte stride):")
                    for line in candidates[:10]:
                        print(f"  {line}")

            if args.write_dng:
                payload_size = args.width * args.height * (args.bits // 8)
                if len(payload) != payload_size:
                    print("ERROR: Payload size does not match expected raw16 size for DNG wrap.")
                    continue
                out_path = out_dir / f"frame_{idx:06d}_wrapped.dng"
                _make_dng(payload, args.width, args.height, args.bits, args.cfa.lower(), out_path)
                print(f"Wrote DNG: {out_path}")
            continue

        for h in headers:
            print(f"Found TIFF header at offset {h}")
            endian = "<"
            base = h
            if frame[h : h + 4] == TIFF_BIG:
                print("Big-endian TIFF header found (not supported in this probe).")
                continue
            (ifd_offset,) = _read_struct(endian + "I", frame, h + 4)
            entries = _parse_ifd(frame, base, endian, base + ifd_offset)
            tags = _summarize_tags(frame, base, endian, entries)

            width = tags.get(256)
            height = tags.get(257)
            bps = tags.get(258)
            comp = tags.get(259)
            photo = tags.get(262)

            print(f"ImageWidth: {width}")
            print(f"ImageLength: {height}")
            print(f"BitsPerSample: {bps}")
            print(f"Compression: {comp}")
            print(f"Photometric: {photo}")

            payload = _extract_strips(frame, base, tags)
            if payload is None:
                print("No strip payload found in TIFF tags.")
                continue

            payload_path = out_dir / f"frame_{idx:06d}_payload.bin"
            payload_path.write_bytes(payload)
            print(f"Extracted payload: {payload_path} ({len(payload):,d} bytes)")

            if args.write_dng:
                out_path = out_dir / f"frame_{idx:06d}_extracted.dng"
                w = width[0] if isinstance(width, list) else width
                hgt = height[0] if isinstance(height, list) else height
                bits = bps[0] if isinstance(bps, list) else bps
                if not w or not hgt or not bits:
                    w, hgt, bits = args.width, args.height, args.bits
                _make_dng(payload, int(w), int(hgt), int(bits), args.cfa.lower(), out_path)
                print(f"Wrote DNG: {out_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
