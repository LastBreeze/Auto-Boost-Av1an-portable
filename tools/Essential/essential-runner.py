"""Runs Auto-Boost-Essential.py unchanged, and shows the fast pass size.

Usage: essential-runner.py <fast pass .ivf> <Auto-Boost-Essential.py> [arguments...]

The script runs in this process, as if started directly, with print() hooked:
right after it prints "Stage 1 complete!" the size of the fast pass file is
printed below it. Its output still goes straight to the terminal, so the
progress bars work as usual.
"""
import builtins
import os
import runpy
import struct
import sys


def format_size(size):
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size} B" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} GB"


def ivf_bitrate(path):
    """Video bitrate of an .ivf file in kb/s, or None if it cannot be read.

    Counts only the frame data, not the IVF headers, over the duration given
    by the frame count and the frame rate in the file header.
    """
    try:
        with open(path, "rb") as file:
            header = file.read(32)
            if len(header) < 32 or header[:4] != b"DKIF":
                return None
            rate, scale = struct.unpack_from("<II", header, 16)
            header_size = struct.unpack_from("<H", header, 6)[0]
            file.seek(header_size)
            frames = payload = 0
            while True:
                frame_header = file.read(12)
                if len(frame_header) < 12:
                    break
                size = struct.unpack_from("<I", frame_header)[0]
                file.seek(size, os.SEEK_CUR)
                frames += 1
                payload += size
    except OSError:
        return None
    if not frames or not rate or not scale:
        return None
    return payload * 8 / (frames * scale / rate) / 1000


def main():
    fast_pass_path, script = sys.argv[1], os.path.abspath(sys.argv[2])
    original_print = builtins.print

    def hooked_print(*args, **kwargs):
        original_print(*args, **kwargs)
        if args == ("Stage 1 complete!",) and os.path.exists(fast_pass_path):
            bitrate = ivf_bitrate(fast_pass_path)
            bitrate = f" ({bitrate:,.0f} kb/s)" if bitrate is not None else ""
            original_print(f"[Dispatch] Fast pass size: {format_size(os.path.getsize(fast_pass_path))}{bitrate}")
            original_print("[Dispatch] Note: this is the fast pass only. The final output could be smaller.",
                           flush=True)

    builtins.print = hooked_print
    sys.argv = [script, *sys.argv[3:]]
    sys.path.insert(0, os.path.dirname(script))
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
