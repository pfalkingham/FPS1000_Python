#!/usr/bin/env python3
"""FPS1000 HD frame dump tool (FTDI FT601 / D3XX).

Workflow:
  1. Plug in FPS1000 HD via USB 3.0.
  2. Set in/out points on the camera hardware.
  3. Run this script:  python ft600_dump_frames.py ./output
  4. Press PLAY on the camera.
  5. Frames are saved as frame_000001.raw, frame_000002.raw, etc.
  6. Stream stops automatically when the camera finishes playback.

The frame size is currently a best guess. Run fps1000_discover.py first
to determine the actual frame size, then update FRAME_SIZE below.

Requirements: pip install ftd3xx
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Iterable, Optional


# --- FPS1000 HD configuration ---

# FPS1000 HD uses FTDI FT601 (USB 3.0 SuperSpeed)
EXPECTED_VID = 0x0403
EXPECTED_PID = 0x601F  # FT601

# Frame size in bytes.
# Frame size from 1-frame discovery run (Feb 9, 2026).
# If you re-run discovery and get a different result, update this value.
FRAME_SIZE = 1_441_792

# Bulk IN pipe (endpoint 0x82).
BULK_IN_PIPE = 0x82

# Read chunk size per USB read. 64 KB is a good balance for USB 3.0.
READ_CHUNK_SIZE = 64 * 1024

# Pipe timeout (ms). Short enough to detect end-of-stream quickly.
READ_TIMEOUT_MS = 500

# Seconds of silence before we consider the camera done playing.
IDLE_GRACE_SECONDS = 3.0


def open_device():
    """Open the FPS1000 HD's FT601 device via D3XX.

    Returns an ftd3xx device handle.
    Exits with a clear message if no device can be opened.
    """

    try:
        import ftd3xx  # type: ignore
    except ImportError as exc:
        print(
            "ERROR: 'ftd3xx' not installed. Install via: pip install ftd3xx\n"
            f"Details: {exc}",
            file=sys.stderr,
        )
        raise SystemExit(2)

    try:
        count = ftd3xx.createDeviceInfoList()
    except Exception as exc:
        print(f"ERROR: Unable to enumerate D3XX devices: {exc}", file=sys.stderr)
        raise SystemExit(2)

    if not count:
        print("ERROR: No FTDI D3XX devices found. Is the FPS1000 HD plugged in via USB 3.0?", file=sys.stderr)
        raise SystemExit(2)

    # Print info for all devices and find the FPS1000
    target_index = None
    for i in range(count):
        try:
            info = ftd3xx.getDeviceInfoDetail(i)
            desc = info.get("Description") or info.get("description") or "?"
            serial = info.get("SerialNumber") or info.get("serialNumber") or "?"
            dev_type = info.get("Type") or info.get("type") or "?"
            print(f"  D3XX device #{i}: desc={desc!r}  serial={serial!r}  type={dev_type}")
            if target_index is None:
                target_index = i  # Use first device (typically only one)
        except Exception:
            pass

    if target_index is None:
        target_index = 0

    def _get_open_by_index_flag() -> int:
        flag = getattr(ftd3xx, "FT_OPEN_BY_INDEX", None)
        if flag is not None:
            return int(flag)
        try:
            from ftd3xx import defines as ftd3xx_defines  # type: ignore

            return int(ftd3xx_defines.FT_OPEN_BY_INDEX)
        except Exception:
            return 1

    try:
        open_by_index = _get_open_by_index_flag()
        dev = ftd3xx.create(target_index, open_by_index)
        if dev is None:
            raise RuntimeError("ftd3xx.create returned None")
    except Exception as exc:
        print(f"ERROR: Could not open D3XX device #{target_index}: {exc}", file=sys.stderr)
        raise SystemExit(2)

    print(f"Opened D3XX device #{target_index}")

    # Configure pipe timeout
    try:
        dev.setPipeTimeout(BULK_IN_PIPE, READ_TIMEOUT_MS)
    except Exception:
        pass

    return dev


def wait_for_play(dev) -> None:
    """No command needed — the user presses PLAY on the camera hardware.

    The FPS1000 HD starts streaming frames over the FT601 bulk IN endpoint
    when the user presses play. We just need to be ready to read.
    """
    print()
    print("Ready. Press PLAY on the FPS1000 HD to start streaming frames.")
    print("The script will capture frames until playback ends.")
    print()


def _is_timeout_exception(exc: Exception) -> bool:
    """Best-effort detection of an FTDI timeout exception across wrapper variants."""

    text = str(exc).upper()
    if "TIMEOUT" in text:
        return True

    # Some wrappers expose `status` or `ftStatus` on the exception.
    status = getattr(exc, "status", None) or getattr(exc, "ftStatus", None)
    if status is None:
        return False

    # If ftd3xx.defines is available, compare against known constants.
    try:
        import ftd3xx  # type: ignore

        ft_status = getattr(getattr(ftd3xx, "defines", None), "FT_STATUS", None)
        if ft_status is not None and hasattr(ft_status, "FT_TIMEOUT"):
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
    """Read a chunk using the most compatible API available."""
    if hasattr(dev, "readPipeEx"):
        result = dev.readPipeEx(pipe, size, raw=True)
        data = result.get("bytes", b"") if isinstance(result, dict) else b""
        return data
    data = dev.readPipe(pipe, size)
    if isinstance(data, tuple) and len(data) == 2 and isinstance(data[1], (bytes, bytearray)):
        data = data[1]
    return bytes(data) if data else b""


def read_stream(dev, chunk_size: int = READ_CHUNK_SIZE) -> Iterable[bytes]:
    """Continuously read from the bulk IN pipe until the stream goes idle.

    Yields raw byte chunks.

    Stop condition:
    - repeated timeouts/empty reads exceeding IDLE_GRACE_SECONDS
    """

    idle_start: Optional[float] = None

    while True:
        try:
            data = _read_pipe_chunk(dev, BULK_IN_PIPE, chunk_size)
        except Exception as exc:
            # Treat timeouts as "no more data right now" and stop after a grace period.
            if _is_timeout_exception(exc):
                now = time.monotonic()
                if idle_start is None:
                    idle_start = now
                if (now - idle_start) >= IDLE_GRACE_SECONDS:
                    break
                continue

            # Unknown error: report and stop.
            print(f"ERROR: readPipe failed: {exc}", file=sys.stderr)
            break

        if not data:
            status = _get_last_status(dev)
            if _is_timeout_status(status):
                pass
            now = time.monotonic()
            if idle_start is None:
                idle_start = now
            if (now - idle_start) >= IDLE_GRACE_SECONDS:
                break
            continue

        idle_start = None
        yield bytes(data)


def save_frames(
    data_iter: Iterable[bytes],
    output_dir: Path,
    frame_size: int,
    start_index: int = 0,
    end_index: Optional[int] = None,
) -> int:
    """Buffer incoming data into fixed-size frames and write selected frames.

    Frame indexing:
    - Internal `frame_index` is 0-based.
    - Filenames are 1-based to match the `frame_000001.raw` style.

    Returns the total number of complete frames observed in the stream.
    """

    buf = bytearray()
    frame_index = 0

    for chunk in data_iter:
        buf.extend(chunk)

        while len(buf) >= frame_size:
            frame = bytes(buf[:frame_size])
            del buf[:frame_size]

            should_write = frame_index >= start_index and (end_index is None or frame_index <= end_index)

            if should_write:
                filename = f"frame_{frame_index + 1:06d}.raw"
                path = output_dir / filename
                with open(path, "wb") as f:
                    f.write(frame)

            frame_index += 1

    if buf:
        print(
            f"Note: {len(buf)} trailing bytes discarded (not a full frame of {frame_size} bytes).",
            file=sys.stderr,
        )

    return frame_index


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Dump raw frames from the FPS1000 HD camera.",
        epilog="Run fps1000_discover.py first to determine FRAME_SIZE if you haven't already.",
    )
    p.add_argument("output_dir", help="Directory to write frame_XXXXXX.raw files")
    p.add_argument("--start", type=int, default=0, help="First 0-based frame index to write (default: 0)")
    p.add_argument(
        "--end",
        type=int,
        default=None,
        help="Last 0-based frame index to write (default: unlimited)",
    )
    p.add_argument(
        "--frame-size",
        type=int,
        default=None,
        help=f"Override frame size in bytes (default: {FRAME_SIZE})",
    )
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)

    if args.start < 0:
        print("ERROR: --start must be >= 0", file=sys.stderr)
        return 2
    if args.end is not None and args.end < args.start:
        print("ERROR: --end must be >= --start", file=sys.stderr)
        return 2

    frame_size = args.frame_size if args.frame_size else FRAME_SIZE

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Frame size: {frame_size:,d} bytes")
    print(f"Output dir: {out_dir}")
    if args.end is not None:
        print(f"Saving frames {args.start}..{args.end}")
    else:
        print(f"Saving all frames from index {args.start}")

    dev = open_device()

    try:
        wait_for_play(dev)
        total_frames = save_frames(
            data_iter=read_stream(dev),
            output_dir=out_dir,
            frame_size=frame_size,
            start_index=args.start,
            end_index=args.end,
        )
        print(f"\nDone. Observed {total_frames} complete frames in stream.")
        written = total_frames
        if args.end is not None:
            written = min(args.end, total_frames - 1) - args.start + 1
            written = max(0, written)
        elif args.start > 0:
            written = max(0, total_frames - args.start)
        print(f"Wrote {written} frame(s) to {out_dir}")
        return 0
    except KeyboardInterrupt:
        print("\n[Interrupted — partial capture saved]")
        return 1
    finally:
        try:
            dev.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
