"""Sizes the x264 scene detection pass to the machine it runs on.

x264 on its defaults uses 1.5x the logical processors as threads and keeps 120
lookahead frames, so at 3840x2160 one worker can take over 12 GB on a 32-thread
CPU. plan() keeps the defaults (2 workers, x264's own thread count) whenever
they fit in the free memory, and otherwise gives up threads, then the second
worker, then lookahead.

Measured at 3840x2160 10-bit; everything scales with the frame size:
    x264          ~580 MB + 46 MB per lookahead frame + 135 MB per thread
    av1an         ~3200 MB per worker (decoder and frame cache)
    this script   ~3500 MB (its own concurrent decode of the source)
"""

import ctypes
import os

UHD_PIXELS = 3840 * 2160
USABLE_SHARE = 0.8  # leave the rest for Windows and other programs
DEFAULT_LOOKAHEAD = 120


def available_mb():
    """Free physical memory in MB (limited by the free commit), or None."""
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (name, ctypes.c_ulonglong) for name in (
                "total_phys", "avail_phys", "total_page", "avail_page",
                "total_virtual", "avail_virtual", "avail_extended")]
    try:
        status = Status()
        status.length = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        return min(status.avail_phys, status.avail_page) >> 20
    except (AttributeError, OSError):
        return None


def estimate_mb(pixels, workers, threads, lookahead):
    x264 = 580 + 46 * lookahead + 135 * threads
    return (workers * (x264 + 3200) + 3500) * pixels / UHD_PIXELS


def plan(width, height, free_mb=None, cpus=None):
    """(workers, threads, lookahead); threads is None for x264's default."""
    free_mb = free_mb or available_mb() or 8192
    cpus = cpus or os.cpu_count() or 8
    pixels = width * height
    budget = free_mb * USABLE_SHARE
    default_threads = max(1, cpus * 3 // 2)

    for workers, lookahead, floor in ((2, 120, 8), (1, 120, 8), (1, 60, 4), (1, 40, 2)):
        floor = min(floor, default_threads)
        spare = budget - estimate_mb(pixels, workers, 0, lookahead)
        threads = int(spare / (workers * 135 * pixels / UHD_PIXELS))
        if threads >= default_threads:
            return workers, None, lookahead
        if threads >= floor:
            return workers, threads, lookahead
    return smallest()


def smallest():
    """The least memory this pass can run in; also used for the retry."""
    return 1, 2, 40


def apply(video_params, threads, lookahead):
    """Set --threads and --rc-lookahead in an x264 parameter list, in place."""
    for flag, value in (("--threads", threads), ("--rc-lookahead", lookahead)):
        if flag in video_params:
            at = video_params.index(flag)
            del video_params[at:at + 2]
        if value is not None:
            video_params += [flag, str(value)]


def cache_mb(current, free_mb=None):
    """VapourSynth frame cache limit: never raised, lowered on small machines."""
    free_mb = free_mb or available_mb() or 8192
    return min(current, max(512, free_mb // 16))
