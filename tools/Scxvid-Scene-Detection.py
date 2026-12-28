#!/usr/bin/env python3
"""Scxvid scene detection, the package's default scene detector.

This is the SVT-AV1 scene detection of vs-muxtools (generate_keyframes and
generate_svt_av1_keyframes in vsmuxtools/utils/source.py):
    https://github.com/Jaded-Encoding-Thaumaturgy/vs-muxtools
The scene selection below is ported from there and stays under its license:
    This Source Code Form is subject to the terms of the Mozilla Public
    License, v. 2.0. If a copy of the MPL was not distributed with this
    file, You can obtain one at https://mozilla.org/MPL/2.0/.

Scxvid (Xvid's scene change detection) finds the cuts on a 640x360 copy of the
video. Those are then thinned out for SVT-AV1, which is most efficient with long
scenes of (n * 32) + 1 frames: scenes are 129 to 321 frames long, only the last
one can be shorter.

Takes the same arguments and writes the same scenes JSON as
Progressive-Scene-Detection.py, which settings.txt can switch back to with
Progressive-Scene-Detection=True.

Changed from vs-muxtools: the luma differences for the "no cut found" fallback
are collected during the one pass over the video instead of decoding those parts
a second time. The values are the same.
"""

# --- VapourSynth R79 plugin-path bootstrap (see Progressive-Scene-Detection.py) ---
# Must run before vapoursynth creates a core.
import os

_PLUGIN_ENV_VAR = "VAPOURSYNTH_EXTRA_PLUGIN_PATH"


def _ensure_vs_plugin_path():
    root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    found = os.path.join(root_dir, "VapourSynth", "vs-plugins")
    if not os.path.isdir(found):
        return
    existing = [p for p in os.environ.get(_PLUGIN_ENV_VAR, "").split(os.pathsep) if p]
    if not any(os.path.normcase(p) == os.path.normcase(found) for p in existing):
        os.environ[_PLUGIN_ENV_VAR] = os.pathsep.join(existing + [found])


_ensure_vs_plugin_path()
# --- end bootstrap ---

import argparse
import json
import shutil
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

try:
    from vs_quiet import silence_plugin_noise
    silence_plugin_noise()
except Exception:
    pass

import vapoursynth as vs
from vapoursynth import core

import scene_memory
import source_filter

# Scene lengths in frames, the vs-muxtools defaults.
MIN_SCENE_LENGTH = 129
MIN_STILL_SCENE_LENGTH = 193
MAX_SCENE_LENGTH = 321


def is_bt2020(file):
    """True when the source has BT.2020 colour primaries (ffprobe, then MediaInfo)."""
    ffprobe = TOOLS_DIR / "av1an" / "ffprobe.exe"
    mediainfo = TOOLS_DIR / "MediaInfo_CLI" / "MediaInfo.exe"
    commands = (
        (str(ffprobe) if ffprobe.exists() else shutil.which("ffprobe"),
         ["-v", "quiet", "-select_streams", "v:0", "-show_entries", "stream=color_primaries",
          "-of", "default=noprint_wrappers=1:nokey=1"]),
        (str(mediainfo) if mediainfo.exists() else shutil.which("mediainfo"),
         ["--Output=Video;%colour_primaries%\\n"]),
    )
    for exe, arguments in commands:
        if exe is None:
            continue
        try:
            result = subprocess.run([exe, *arguments, str(file)], capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", timeout=120)
        except (OSError, subprocess.SubprocessError):
            continue
        lines = result.stdout.strip().splitlines()
        if result.returncode == 0 and lines:
            return "bt2020" in lines[0].lower().replace(".", "")
    return False


def open_source(file, temp_dir):
    """Open the source with the same filter Progressive-Scene-Detection.py picks.

    BestSource for BT.2020 (ffms2 can truncate those), VC-1, or when
    tools\\source-filter-override.txt asks for it, otherwise ffms2. The frame
    count has to match the .vpy av1an encodes from.
    """
    bestsource = is_bt2020(file) or source_filter.effective_override(file) == source_filter.BESTSOURCE
    if bestsource and not hasattr(core, "bs"):
        print("Warning: BestSource is not installed, using ffms2 for scene detection.", flush=True)
        bestsource = False
    print(f"Scene detection source filter: {'BestSource' if bestsource else 'ffms2'}", flush=True)
    if bestsource:
        return core.bs.VideoSource(file)
    index = temp_dir / "source.ffindex"
    index.unlink(missing_ok=True)
    return core.ffms2.Source(file, cachefile=index)


def analyse(clip):
    """One pass over the video: (Scxvid scene cuts, luma difference per frame)."""
    total = clip.num_frames
    clip = clip.std.PlaneStats(clip[0] + clip, plane=0, prop="Luma")
    clip = clip.resize.Bilinear(640, 360, format=vs.YUV420P8)
    clip = clip.scxvid.Scxvid()

    cuts = []
    diffs = np.empty((total,), dtype=np.float64)
    samples = deque([(time.monotonic(), 0)])
    for n, frame in enumerate(clip.frames(close=True)):
        if frame.props["_SceneChangePrev"] == 1:
            cuts.append(n)
        diffs[n] = frame.props["LumaDiff"]

        now = time.monotonic()
        if now - samples[-1][0] >= 0.2 or n + 1 == total:
            samples.append((now, n + 1))
            while len(samples) > 2 and now - samples[0][0] > 10:
                samples.popleft()
            fps = (n + 1 - samples[0][1]) / max(now - samples[0][0], 1e-6)
            # dispatch.py's progress bar parses this line.
            print(f"\r\033[KFrame {n} / {(n + 1) / total * 100:5.1f}% / "
                  f"Scxvid based scene detection / {fps:.2f} fps", end="", flush=True)
    print(flush=True)
    return cuts, diffs


def quiet_stretch_cut(diffs, current):
    """A cut for a stretch where Scxvid found none within MAX_SCENE_LENGTH.

    Prefers a frame with a spike in luma difference that also gives an efficient
    scene length; without one the scene simply gets the maximum length.
    """
    first = current + MIN_STILL_SCENE_LENGTH
    window = diffs[first:current + MAX_SCENE_LENGTH + 1]
    windows = sliding_window_view(window, 25)
    median = np.median(windows, axis=1).reshape((-1, 1))
    mad = np.median(np.abs(windows - median), axis=1).reshape((-1, 1))
    threshold = (median + 3.0 * mad).reshape((-1,))
    threshold = np.concatenate((np.full((12,), threshold[0]), threshold,
                                np.full((12,), threshold[-1])))
    motion_frames = np.argwhere(window > threshold).reshape((-1,)) + first
    for structure in (32, 16, 8):
        for frame in motion_frames[::-1]:
            if (frame - current) % structure == 1:
                return int(frame)
    return current + MAX_SCENE_LENGTH


def select_scenes(cuts, diffs):
    """Thin out the Scxvid cuts for SVT-AV1. Returns every scene's first frame."""
    frames = [*cuts, len(diffs)]
    starts = [0]
    current = 0
    head = 0
    while head < len(frames):
        length = frames[head] - current
        if length < MIN_SCENE_LENGTH:
            head += 1
        elif length <= MAX_SCENE_LENGTH:
            available = [f for f in frames[head:] if f - current <= MAX_SCENE_LENGTH]
            selected = len(available) - 1
            for structure in (32, 16, 8, 4, 2):
                fitting = [i for i, f in enumerate(available) if (f - current) % structure == 1]
                if fitting:
                    selected = fitting[-1]
                    break
            current = available[selected]
            starts.append(current)
            head += selected + 1
        else:
            current = quiet_stretch_cut(diffs, current)
            starts.append(current)
    # The end of the video is a candidate above but not the start of a scene.
    if starts[-1] == len(diffs):
        starts.pop()
    return starts


def main():
    parser = argparse.ArgumentParser(prog="Scxvid Scene Detection")
    parser.add_argument("-i", "--input", type=Path, required=True, help="Source video file")
    parser.add_argument("-o", "--output-scenes", type=Path, required=True,
                        help="Output scenes file for encoding")
    parser.add_argument("--temp", type=Path,
                        help="Temporary folder (default: the output scenes file with its "
                             "extension replaced by .scene-detection.tmp)")
    args = parser.parse_args()

    source = args.input.expanduser().resolve()
    output = args.output_scenes.expanduser().resolve()
    temp_dir = (args.temp or output.with_suffix(".scene-detection.tmp")).expanduser().resolve()
    temp_dir.mkdir(parents=True, exist_ok=True)

    if not hasattr(core, "scxvid"):
        raise SystemExit("ERROR: the Scxvid VapourSynth plugin (scxvid.dll) is missing from "
                         "VapourSynth\\Lib\\site-packages\\vapoursynth\\plugins. Restore it, or set "
                         "Progressive-Scene-Detection=True at the bottom of settings.txt.")
    core.max_cache_size = scene_memory.cache_mb(core.max_cache_size)

    clip = open_source(source, temp_dir)
    cuts, diffs = analyse(clip)
    starts = select_scenes(cuts, diffs)

    total = clip.num_frames
    scenes = [{"start_frame": start, "end_frame": end, "zone_overrides": None}
              for start, end in zip(starts, starts[1:] + [total])]
    partial = output.with_name(output.name + ".partial")
    with partial.open("w", encoding="utf-8") as handle:
        json.dump({"frames": total, "scenes": scenes, "split_scenes": scenes}, handle)
    os.replace(partial, output)

    print(f"Scxvid scene detection finished: {len(scenes)} scenes, {total} frames", flush=True)


if __name__ == "__main__":
    main()
