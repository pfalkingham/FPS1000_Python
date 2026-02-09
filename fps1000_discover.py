#!/usr/bin/env python3
"""FPS1000 HD discovery / diagnostic tool.

Workflow:
  1. Plug in FPS1000 HD via USB.
  2. Set your in/out points on the camera.
  3. Run this script.
  4. Press PLAY on the camera.
  5. Let it play a known number of frames (e.g. 1, 5, 10).
  6. Press Ctrl+C or wait for idle timeout.
  7. Examine the output: total bytes, bytes per read, and raw_capture.bin.

The script will print per-read stats and save up to --max-mb of raw data
to disk for offline analysis.

Requirements: pip install ftd3xx
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
import time
from pathlib import Path

try:
    import ftd3xx  # type: ignore
except ImportError as exc:
    ftd3xx = None
    _FTD3XX_IMPORT_ERROR = exc


# FPS1000 HD uses FTDI FT601 (SuperSpeed USB 3.0)
EXPECTED_VID = 0x0403
EXPECTED_PID = 0x601F

# Bulk IN pipe (endpoint 0x82)
BULK_IN_PIPE = 0x82

# Read chunk size — large enough for efficiency, small enough to see packet structure
READ_CHUNK_SIZE = 64 * 1024  # 64 KB

# Pipe timeout in ms — short so we can detect idle quickly
READ_TIMEOUT_MS = 500

# Seconds of silence before we consider the stream finished
IDLE_TIMEOUT_S = 3.0


def open_ft601():
    """Open the FT601 device, print info, return handle."""
    if ftd3xx is None:
        print("ERROR: 'ftd3xx' not installed. Install via: pip install ftd3xx", file=sys.stderr)
        print(f"Details: {_FTD3XX_IMPORT_ERROR}", file=sys.stderr)
        raise SystemExit(2)

    count = ftd3xx.createDeviceInfoList()
    if not count:
        print("ERROR: No FTDI D3XX devices found. Is the camera plugged in?", file=sys.stderr)
        raise SystemExit(2)

    print(f"Found {count} D3XX device(s).\n")

    # Print info for all devices so we can confirm which is ours
    for i in range(count):
        try:
            info = ftd3xx.getDeviceInfoDetail(i)
            desc = info.get("Description") or info.get("description") or "?"
            serial = info.get("SerialNumber") or info.get("serialNumber") or "?"
            dtype = info.get("Type") or info.get("type") or "?"
            flags = info.get("Flags") or info.get("flags") or "?"
            print(f"  Device #{i}: desc={desc!r}  serial={serial!r}  type={dtype}  flags={flags}")
        except Exception as e:
            print(f"  Device #{i}: (info error: {e})")
    print()

    def _get_open_by_index_flag() -> int:
        flag = getattr(ftd3xx, "FT_OPEN_BY_INDEX", None)
        if flag is not None:
            return int(flag)
        try:
            from ftd3xx import defines as ftd3xx_defines  # type: ignore

            return int(ftd3xx_defines.FT_OPEN_BY_INDEX)
        except Exception:
            # Per FTDI docs, 1 = open by serial, 2 = open by description, 3 = open by location.
            # FT_OPEN_BY_INDEX is typically 0x00000001, but this fallback keeps us moving.
            return 1

    # Open device 0 (only one expected)
    try:
        open_by_index = _get_open_by_index_flag()
        dev = ftd3xx.create(0, open_by_index)
        if dev is None:
            raise RuntimeError("ftd3xx.create returned None")
    except Exception as exc:
        print(f"ERROR: Could not open device #0: {exc}", file=sys.stderr)
        raise SystemExit(2)

    # Configure pipe timeout
    try:
        dev.setPipeTimeout(BULK_IN_PIPE, READ_TIMEOUT_MS)
    except Exception:
        pass

    # Print chip configuration if available
    try:
        chip_cfg = dev.getChipConfiguration()
        print(f"Chip config: {chip_cfg}")
    except Exception:
        pass

    return dev


def _is_timeout(exc: Exception) -> bool:
    """Check if an ftd3xx exception is a timeout."""
    text = str(exc).upper()
    if "TIMEOUT" in text:
        return True
    status = getattr(exc, "status", None) or getattr(exc, "ftStatus", None)
    if status is not None:
        try:
            import ftd3xx
            ft_status = getattr(getattr(ftd3xx, "defines", None), "FT_STATUS", None)
            if ft_status and hasattr(ft_status, "FT_TIMEOUT"):
                return status == ft_status.FT_TIMEOUT
        except Exception:
            pass
    return False


def _get_last_status(dev) -> int | None:
    if hasattr(dev, "getLastError"):
        try:
            return dev.getLastError()
        except Exception:
            return None
    return getattr(dev, "status", None)


def _is_timeout_status(status: int | None) -> bool:
    if status is None:
        return False
    try:
        import ftd3xx  # type: ignore

        timeout = getattr(ftd3xx, "FT_TIMEOUT", None)
        if timeout is None:
            from ftd3xx import defines as ftd3xx_defines  # type: ignore

            timeout = getattr(ftd3xx_defines, "FT_TIMEOUT", None)
        return status == timeout
    except Exception:
        return False


def _read_pipe_chunk(dev, pipe: int, size: int) -> bytes:
    """Read a chunk of data using the most compatible API available."""
    if hasattr(dev, "readPipeEx"):
        result = dev.readPipeEx(pipe, size, raw=True)
        data = result.get("bytes", b"") if isinstance(result, dict) else b""
        return data
    data = dev.readPipe(pipe, size)
    if isinstance(data, tuple) and len(data) == 2 and isinstance(data[1], (bytes, bytearray)):
        data = data[1]
    return bytes(data) if data else b""


def discover(dev, output_path: Path, max_bytes: int) -> None:
    """Read from the bulk IN pipe and report what we get."""

    print("=" * 60)
    print("WAITING FOR DATA — press PLAY on the camera now.")
    print("Press Ctrl+C to stop early.")
    print("=" * 60)
    print()

    total_bytes = 0
    read_count = 0
    read_sizes: list[int] = []
    idle_start: float | None = None
    start_time: float | None = None
    capture_buf = bytearray()
    capturing = True  # still under max_bytes limit

    try:
        while True:
            try:
                data = _read_pipe_chunk(dev, BULK_IN_PIPE, READ_CHUNK_SIZE)
            except Exception as exc:
                if _is_timeout(exc):
                    if total_bytes == 0:
                        continue
                    now = time.monotonic()
                    if idle_start is None:
                        idle_start = now
                    if (now - idle_start) >= IDLE_TIMEOUT_S:
                        print(f"\n[Idle for {IDLE_TIMEOUT_S:.1f}s — stream finished]")
                        break
                    continue
                print(f"\nERROR: readPipe failed: {exc}", file=sys.stderr)
                break

            # Normalize tuple returns
            if not data:
                status = _get_last_status(dev)
                if _is_timeout_status(status):
                    pass
                if total_bytes == 0:
                    continue
                now = time.monotonic()
                if idle_start is None:
                    idle_start = now
                if (now - idle_start) >= IDLE_TIMEOUT_S:
                    print(f"\n[Idle for {IDLE_TIMEOUT_S:.1f}s — stream finished]")
                    break
                continue

            # Got data — reset idle timer
            idle_start = None
            if start_time is None:
                start_time = time.monotonic()

            chunk_len = len(data)
            read_count += 1
            total_bytes += chunk_len
            read_sizes.append(chunk_len)

            # Print progress every read (first 50), then every 100th
            if read_count <= 50 or read_count % 100 == 0:
                elapsed = time.monotonic() - start_time
                rate_mbps = (total_bytes / (1024 * 1024)) / elapsed if elapsed > 0 else 0
                print(
                    f"  Read #{read_count:>6d}: {chunk_len:>7,d} bytes  |  "
                    f"total: {total_bytes:>12,d} bytes  |  "
                    f"{elapsed:6.2f}s  {rate_mbps:6.1f} MB/s"
                )

            # Save to capture buffer
            if capturing:
                capture_buf.extend(data if isinstance(data, (bytes, bytearray)) else bytes(data))
                if len(capture_buf) >= max_bytes:
                    capturing = False
                    print(f"\n  [Capture buffer full at {max_bytes / (1024*1024):.0f} MB — still reading but not saving]")

    except KeyboardInterrupt:
        print("\n[Interrupted by user]")

    # --- Summary ---
    elapsed = (time.monotonic() - start_time) if start_time else 0
    print()
    print("=" * 60)
    print("CAPTURE SUMMARY")
    print("=" * 60)
    print(f"  Total reads:     {read_count:,d}")
    print(f"  Total bytes:     {total_bytes:,d}  ({total_bytes / (1024*1024):.2f} MB)")
    print(f"  Elapsed:         {elapsed:.2f}s")
    if elapsed > 0:
        print(f"  Throughput:      {total_bytes / (1024*1024) / elapsed:.1f} MB/s")

    if read_sizes:
        unique_sizes = sorted(set(read_sizes))
        print(f"  Unique read sizes: {len(unique_sizes)}")
        if len(unique_sizes) <= 20:
            for sz in unique_sizes:
                count = read_sizes.count(sz)
                print(f"    {sz:>10,d} bytes  x {count}")
        else:
            print(f"    min={min(read_sizes):,d}  max={max(read_sizes):,d}")
            # Show top 5 most common
            from collections import Counter
            for sz, cnt in Counter(read_sizes).most_common(5):
                print(f"    {sz:>10,d} bytes  x {cnt}")

    # Suggest likely frame sizes
    if total_bytes > 0:
        print()
        print("  Possible frame sizes (if you played N frames):")
        for n in [1, 2, 3, 5, 10, 20, 50, 100]:
            if total_bytes >= n:
                per_frame = total_bytes / n
                w_h = ""
                # Check common resolutions
                for w, h in [(1280, 720), (1280, 1024), (640, 480), (1920, 1080)]:
                    for bpp_name, bpp in [("8-bit", 1), ("10-bit", 1.25), ("12-bit", 1.5), ("16-bit", 2)]:
                        raw_size = w * h * bpp
                        if abs(per_frame - raw_size) / raw_size < 0.02:
                            w_h = f"  <-- matches {w}x{h} {bpp_name} Bayer"
                        elif abs(per_frame - raw_size) < 4096:
                            w_h = f"  ~ {w}x{h} {bpp_name} + {int(per_frame - raw_size)} bytes header?"
                print(f"    {n:>3d} frames => {per_frame:>12,.0f} bytes/frame{w_h}")

    # Save captured data
    saved = min(len(capture_buf), max_bytes)
    if saved > 0:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "wb") as f:
            f.write(capture_buf[:saved])
        print(f"\n  Raw capture saved: {output_path} ({saved:,d} bytes)")

        # Print hex dump of first 256 bytes
        print(f"\n  First 256 bytes (hex):")
        data_view = capture_buf[:256]
        for offset in range(0, len(data_view), 16):
            hex_part = " ".join(f"{b:02x}" for b in data_view[offset:offset + 16])
            ascii_part = "".join(
                chr(b) if 32 <= b < 127 else "." for b in data_view[offset:offset + 16]
            )
            print(f"    {offset:04x}: {hex_part:<48s}  {ascii_part}")

        # Look for repeated patterns (potential frame headers)
        print(f"\n  Scanning for repeated byte patterns (potential frame markers)...")
        _scan_for_patterns(capture_buf[:saved])


def _scan_for_patterns(data: bytes) -> None:
    """Look for repeated 4-byte sequences that might be frame headers."""
    if len(data) < 8:
        return

    # Check for common image/container magic bytes
    signatures = {
        b"\x49\x49\x2a\x00": "TIFF (little-endian) / DNG",
        b"\x4d\x4d\x00\x2a": "TIFF (big-endian)",
        b"\x89\x50\x4e\x47": "PNG",
        b"\xff\xd8\xff": "JPEG",
        b"\x42\x4d": "BMP",
    }
    for sig, name in signatures.items():
        positions = []
        start = 0
        while True:
            pos = data.find(sig, start)
            if pos == -1:
                break
            positions.append(pos)
            start = pos + 1
            if len(positions) > 50:
                break
        if positions:
            print(f"    Found {name} signature at offsets: {positions[:10]}")
            if len(positions) >= 2:
                gaps = [positions[i + 1] - positions[i] for i in range(min(len(positions) - 1, 10))]
                print(f"      Gaps between occurrences: {gaps}")

    # Look for any 4-byte sequence that repeats at regular intervals
    if len(data) > 100_000:
        # Sample first 4 bytes and search for repeats
        header = data[:4]
        positions = []
        start = 0
        while True:
            pos = data.find(header, start)
            if pos == -1 or len(positions) > 100:
                break
            positions.append(pos)
            start = pos + 1
        if len(positions) >= 3:
            gaps = [positions[i + 1] - positions[i] for i in range(len(positions) - 1)]
            unique_gaps = set(gaps)
            if len(unique_gaps) <= 3:
                print(f"    First 4 bytes ({header.hex()}) repeat at intervals: {sorted(unique_gaps)}")


def main():
    p = argparse.ArgumentParser(description="FPS1000 HD diagnostic: discover frame format and protocol.")
    p.add_argument(
        "-o", "--output",
        default="raw_capture.bin",
        help="Path to save raw captured data (default: raw_capture.bin)",
    )
    p.add_argument(
        "--max-mb",
        type=float,
        default=5.0,
        help="Max megabytes to save to disk (default: 5). Reads continue regardless.",
    )
    args = p.parse_args()

    dev = open_ft601()
    try:
        discover(dev, Path(args.output), int(args.max_mb * 1024 * 1024))
    finally:
        try:
            dev.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
