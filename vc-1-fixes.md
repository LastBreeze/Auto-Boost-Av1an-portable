# VC-1 fixes: how to re-add them to another version of this package

These are the instructions for porting the VC-1 fix (made 2026-12-26 on v4) to another
copy of Auto-Boost-Av1an-portable. All paths are relative to the package root.

## The problem

- **BestSource reports the wrong frame rate for many VC-1 files.** VC-1 packets often have
  no presentation timestamp, which throws off its calculation. A 23.976 fps clip opened as
  22.66 fps, and the output was 22.66 fps and 31.4 s long instead of 29.7 s.
- **ffms2 gets the rate right but pads the end.** It returned 2156 frames where only 2154
  decode; the last two were duplicates.

## What the fix does

1. **Automatic BestSource.** With no `tools\source-filter-override.txt`, a VC-1 source uses
   BestSource for both scene detection and the encode. An explicit override still wins.
   Scene detection and the encode must always use the same filter, or their frame counts
   disagree and the last chunk fails with `Trim: last frame beyond clip end`.
2. **Correct frame rate, VC-1 only.** The real rate is measured from the source's packet
   decode times, snapped to a standard rate, and passed to mkvmerge as `--default-duration`
   in the final mux. MediaInfo's "variable" verdict is ignored when a rate was measured.

For any other codec `vc1_frame_rate()` returns `None`, so no rate is set and the normal
variable frame rate handling is unchanged. If a VC-1 source has no single standard rate
(really variable), it also returns `None`.

## Before you start

- Back up the `tools` folder.
- The package needs `tools\av1an\ffprobe.exe` and the BestSource plugin (`core.bs`).
- `source_filter.py` must exist and have `read_override()` and `resolve()`. Versions from
  before the bat-builder source filter option do not have it; there, the filter choice has
  to be added to the scripts first.
- `av1an-mux.py`, `mux.py` and `Progressive-Scene-Detection.py` use CRLF line endings. Keep them.
- In the diffs, `-` lines are removed and `+` lines are added. Line numbers will differ in
  other versions, so find the place by the surrounding code.

## Step 1: tools/source_filter.py

Adds the imports and the helpers everything else calls: `is_vc1()`, `vc1_frame_rate()`,
`effective_override(source)` and `resolve_for(source)`.

```diff
--- a/tools/source_filter.py
+++ b/tools/source_filter.py
@@ -11,7 +11,8 @@
 source filter to put in the .vpy scripts it generates. When that file is
 absent - which is the case for every existing install - read_override() returns
 None and every caller keeps its built-in default, so nothing changes until the
-user opts in.
+user opts in. The one exception is VC-1, which gets BestSource by itself (see
+effective_override).
 
 Consumers:
   * Auto-Boost-Av1an.py           (Auto-Boost two pass, via dispatch.py)
@@ -20,10 +21,12 @@
   * vspreview-dispatch.py         (the comparison preview)
 """
 
+import functools
 import json
 import os
 import re
 import shutil
+import subprocess
 
 FFMS2 = "ffms2"
 BESTSOURCE = "bestsource"
@@ -105,6 +108,130 @@
 def resolve(base_dir=None, default=DEFAULT_FILTER):
     """The source filter to actually use: the override if set, else the default."""
     return read_override(base_dir) or default
+
+
+# --------------------------------------------------------------------- VC-1
+# VC-1 needs both filters' weak spots worked around:
+#   * ffms2 counts packets, not frames, and pads the end with duplicate frames;
+#     BestSource returns exactly what decodes, so VC-1 uses it automatically.
+#   * many VC-1 packets carry no presentation timestamp, which throws off the
+#     frame rate BestSource works out (22.66 fps for a 23.976 fps Blu-ray remux).
+#     The mux scripts therefore stamp the rate vc1_frame_rate() measures.
+
+VC1_CODECS = ("vc1", "wmv3")
+
+# Rates a measured value may be snapped to, as (numerator, denominator).
+STANDARD_FRAME_RATES = ((24000, 1001), (24, 1), (25, 1), (30000, 1001), (30, 1),
+                        (48000, 1001), (48, 1), (50, 1), (60000, 1001), (60, 1))
+# 23.976 and 24 are 0.1% apart, so this has to stay well under half of that.
+_RATE_TOLERANCE = 0.0004
+_RATE_WINDOW_SECONDS = 60
+
+
+def _ffprobe(source_path, *arguments):
+    """stdout of the package's ffprobe for the first video track, "" on failure."""
+    bundled = os.path.join(tools_dir(), "av1an", "ffprobe.exe")
+    exe = bundled if os.path.isfile(bundled) else shutil.which("ffprobe")
+    if exe is None:
+        return ""
+    path = str(source_path)
+    if path.startswith("\\\\?\\") and not path.startswith("\\\\?\\UNC"):
+        path = path[4:]
+    try:
+        result = subprocess.run(
+            [exe, "-v", "quiet", "-select_streams", "v:0", *arguments,
+             "-of", "default=noprint_wrappers=1", path],
+            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
+    except (OSError, subprocess.SubprocessError):
+        return ""
+    return result.stdout if result.returncode == 0 else ""
+
+
+def _to_float(value):
+    try:
+        return float(value)
+    except (TypeError, ValueError):
+        return None
+
+
+@functools.lru_cache(maxsize=None)
+def is_vc1(source_path):
+    """True when the first video track of this file is VC-1."""
+    match = re.search(r"^codec_name=(\S+)", _ffprobe(source_path, "-show_entries", "stream=codec_name"),
+                      re.MULTILINE)
+    return bool(match) and match.group(1).lower() in VC1_CODECS
+
+
+def snap_frame_rate(value):
+    """The standard rate this value is, as (numerator, denominator), or None."""
+    for num, den in STANDARD_FRAME_RATES:
+        if value and abs(value * den / num - 1) <= _RATE_TOLERANCE:
+            return num, den
+    return None
+
+
+def _measured_rate(source_path, start):
+    """Coded frames per second over one window, from the packet decode times.
+
+    Every VC-1 packet has a decode time and is one frame, so this holds where
+    the container's own frame rate, or the presentation times, do not. None when
+    the window has too few packets to tell 23.976 from 24.
+    """
+    text = _ffprobe(source_path, "-read_intervals", f"{start:.3f}%+{_RATE_WINDOW_SECONDS}",
+                    "-show_entries", "packet=dts_time")
+    times = [_to_float(v) for v in re.findall(r"^dts_time=(\S+)", text, re.MULTILINE)]
+    if len(times) < 2 or None in times:
+        return None
+    span = times[-1] - times[0]
+    # Container times are rounded to 1 ms, so a short span is too imprecise.
+    return (len(times) - 1) / span if span >= 5 else None
+
+
+@functools.lru_cache(maxsize=None)
+def vc1_frame_rate(source_path):
+    """The true constant frame rate of a VC-1 file as (num, den).
+
+    Measured near the start, middle and end. None when the file is not VC-1,
+    when the windows disagree or match no standard rate (a really variable
+    source), and the caller then handles the file like any other.
+    """
+    if not is_vc1(source_path):
+        return None
+    text = _ffprobe(source_path, "-show_entries", "format=duration:stream=avg_frame_rate")
+    match = re.search(r"^duration=(\S+)", text, re.MULTILINE)
+    duration = (_to_float(match.group(1)) if match else None) or 0.0
+
+    starts = [0.0]
+    if duration > 4 * _RATE_WINDOW_SECONDS:
+        starts += [duration / 2, duration - 2 * _RATE_WINDOW_SECONDS]
+    measured = [_measured_rate(source_path, start) for start in starts]
+    if any(rate is not None for rate in measured):
+        rates = {snap_frame_rate(rate) for rate in measured if rate is not None}
+        return rates.pop() if len(rates) == 1 else None
+
+    # Only a few seconds long: what the container declares is all there is.
+    match = re.search(r"^avg_frame_rate=(\d+)/(\d+)", text, re.MULTILINE)
+    if match and int(match.group(2)):
+        return snap_frame_rate(int(match.group(1)) / int(match.group(2)))
+    return None
+
+
+def effective_override(source_path, base_dir=None):
+    """The filter this one source must use, or None for the built-in default.
+
+    The marker file wins, so an explicit ffms2 choice is respected; without one,
+    VC-1 gets BestSource. Scene detection and the encode both ask here, because
+    their frame counts have to agree.
+    """
+    override = read_override(base_dir)
+    if override is None and is_vc1(source_path):
+        return BESTSOURCE
+    return override
+
+
+def resolve_for(source_path, base_dir=None, default=DEFAULT_FILTER):
+    """resolve(), with the automatic BestSource choice for a VC-1 source."""
+    return effective_override(source_path, base_dir) or default
 
 
 def write_override(value, base_dir=None):
```

## Step 2: the mux scripts (the frame rate fix)

`av1an-mux.py` is used by Av1an single pass, Quality Target and AfterZone. `mux.py` is used
by Auto-Boost. `--default-duration` must come directly before the AV1 file it applies to.

```diff
--- a/tools/av1an-mux.py
+++ b/tools/av1an-mux.py
@@ -3,6 +3,9 @@
 import glob
 import sys
 import json
+
+sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
+import source_filter
 
 # Paths to executables
 MKVMERGE = os.path.join("..", "tools", "MKVToolNix", "mkvmerge.exe")
@@ -160,7 +163,16 @@
         timestamp_file = f"{base_name}_timestamps.txt"
 
         try:
-            is_vfr = check_vfr_mediainfo(source_mkv)
+            vc1_rate = source_filter.vc1_frame_rate(os.path.abspath(source_mkv))
+            # MediaInfo calls some constant VC-1 files variable; the measured
+            # rate is the reliable one, so no timecodes are needed then.
+            is_vfr = vc1_rate is None and check_vfr_mediainfo(source_mkv)
+            rate_args = []
+            if vc1_rate:
+                print(f"\033[94mVC-1 source: output frame rate set to {vc1_rate[0]}/{vc1_rate[1]} "
+                      f"({vc1_rate[0] / vc1_rate[1]:.3f} fps)\033[0m")
+                rate_args = ["--default-duration",
+                             f"{get_video_track_id(av1_file) or 0}:{vc1_rate[0]}/{vc1_rate[1]}p"]
             total_steps = 5 if is_vfr else 3
             current_step = 1
 
@@ -182,6 +194,7 @@
                 "--no-chapters", 
                 "--no-attachments",
                 "--no-global-tags",
+                *rate_args,
                 av1_file
             ]
             run_command(cmd_step1, f"[{base_name}] Step {current_step}/{total_steps} (Video Prep)")
```

```diff
--- a/tools/mux.py
+++ b/tools/mux.py
@@ -3,6 +3,9 @@
 import glob
 import sys
 import json
+
+sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
+import source_filter
 
 # Paths to executables
 # Relative paths work because we run this script via Dispatch inside the 'temp' folder,
@@ -177,7 +180,16 @@
         timestamp_file = f"{base_name}_timestamps.txt"
 
         try:
-            is_vfr = check_vfr_mediainfo(source_mkv)
+            vc1_rate = source_filter.vc1_frame_rate(os.path.abspath(source_mkv))
+            # MediaInfo calls some constant VC-1 files variable; the measured
+            # rate is the reliable one, so no timecodes are needed then.
+            is_vfr = vc1_rate is None and check_vfr_mediainfo(source_mkv)
+            rate_args = []
+            if vc1_rate:
+                print(f"\033[94mVC-1 source: output frame rate set to {vc1_rate[0]}/{vc1_rate[1]} "
+                      f"({vc1_rate[0] / vc1_rate[1]:.3f} fps)\033[0m")
+                rate_args = ["--default-duration",
+                             f"{get_video_track_id(av1_file) or 0}:{vc1_rate[0]}/{vc1_rate[1]}p"]
             timestamps_args = []
             total_steps = 4 if is_vfr else 2
             current_step = 1
@@ -200,6 +212,7 @@
             # Step 2: Merge
             cmd_step2 = [MKVMERGE, "-o", final_output]
             cmd_step2.extend(timestamps_args)
+            cmd_step2.extend(rate_args)
             cmd_step2.append(av1_file)
             cmd_step2.append(temp_mkv)
             run_command(cmd_step2, f"[{base_name}] Step {current_step}/{total_steps} (Merge)  ")
```

## Step 3: the dispatchers (automatic BestSource)

The rule: wherever a script picks a filter for one source file, replace `read_override()`
with `effective_override(<source path>)`, and `resolve()` with `resolve_for(<source path>)`.

```diff
--- a/tools/av1an-dispatch.py
+++ b/tools/av1an-dispatch.py
@@ -817,8 +817,8 @@
 
 def warn_and_pause_if_paths_too_long(input_files, video_output_dir, temp_dir):
     long_paths = []
-    index_suffix = source_filter.index_suffix(source_filter.resolve())
     for input_path in input_files:
+        index_suffix = source_filter.index_suffix(source_filter.resolve_for(input_path))
         filename = os.path.basename(input_path)
         basename = os.path.splitext(filename)[0]
         video_input_dir = os.path.dirname(input_path)
@@ -1542,9 +1542,9 @@
 
     basename = Path(source_path).stem
     vpy_file = os.path.join(temp_dir, f"{basename}.vpy")
-    # ffms2 unless tools\source-filter-override.txt says otherwise. Each filter
+    # ffms2 unless the source is VC-1 or tools\source-filter-override.txt says otherwise. Each filter
     # names its index differently, so the cache path follows the choice.
-    active_source_filter = source_filter.resolve()
+    active_source_filter = source_filter.resolve_for(source_path)
     cache_file = source_filter.cache_path(temp_dir, basename, active_source_filter)
 
     do_downscale = setting_is_true(settings, "downscale", "False")
@@ -2537,7 +2537,9 @@
             json_file = f"{basename}_scenedetect.json"
             json_abspath = os.path.join(temp_dir, json_file)
             
-            scenes_override = source_filter.read_override()
+            scenes_override = source_filter.effective_override(input_abspath_origin)
+            if scenes_override and source_filter.read_override() is None:
+                print(f"{BLUE}[Dispatch] VC-1 source detected; using BestSource automatically.{RESET}")
             scenes_are_current = (os.path.exists(json_abspath)
                                   and source_filter.scenes_marker_matches(json_abspath, scenes_override))
             if scenes_are_current:
@@ -2654,7 +2656,7 @@
                         print(f"[Dispatch] Warning: could not compare with the previous VapourSynth script ({e}).")
             else:
                 av1an_input = input_abspath_origin
-                active_source_filter = source_filter.resolve()
+                active_source_filter = source_filter.resolve_for(input_abspath_origin)
                 crop_mode = resolve_crop_mode(settings, autocrop)
                 crop_values = resolve_crop_values(crop_mode, input_abspath_origin, tools_dir, settings)
                 report_crop_status(crop_mode, *crop_values)
```

```diff
--- a/tools/dispatch.py
+++ b/tools/dispatch.py
@@ -1154,8 +1154,8 @@
 
 def warn_and_pause_if_paths_too_long(input_files, video_output_dir, temp_dir):
     long_paths = []
-    index_suffix = source_filter.index_suffix(source_filter.resolve())
     for input_path in input_files:
+        index_suffix = source_filter.index_suffix(source_filter.resolve_for(input_path))
         filename = os.path.basename(input_path)
         basename = os.path.splitext(filename)[0]
         video_input_dir = os.path.dirname(input_path)
@@ -1713,7 +1713,9 @@
             json_file = f"{basename}_scenedetect.json"
             json_abspath = os.path.join(temp_dir, json_file)
             
-            scenes_override = source_filter.read_override()
+            scenes_override = source_filter.effective_override(input_abspath_origin)
+            if scenes_override and source_filter.read_override() is None:
+                print(f"{BLUE}[Dispatch] VC-1 source detected; using BestSource automatically.{RESET}")
             scenes_are_current = (os.path.exists(json_abspath)
                                   and source_filter.scenes_marker_matches(json_abspath, scenes_override))
             if scenes_are_current:
```

```diff
--- a/tools/condor-dispatch.py
+++ b/tools/condor-dispatch.py
@@ -934,7 +934,9 @@
             json_abspath = os.path.join(temp_dir, json_file)
 
             scene_detection_elapsed = 0.0
-            scenes_override = source_filter.read_override()
+            scenes_override = source_filter.effective_override(input_abspath_origin)
+            if scenes_override and source_filter.read_override() is None:
+                print(f"{BLUE}[Dispatch] VC-1 source detected; using BestSource automatically.{RESET}")
             scenes_are_current = (os.path.exists(json_abspath)
                                   and source_filter.scenes_marker_matches(json_abspath, scenes_override))
             if scenes_are_current:
```

```diff
--- a/tools/Auto-Boost-Av1an.py
+++ b/tools/Auto-Boost-Av1an.py
@@ -528,9 +528,9 @@
 
 # Files
 vpy_file = tmp_dir / f"{src_file.stem}.vpy"
-# ffms2 unless tools\source-filter-override.txt says otherwise. The two filters
+# ffms2 unless the source is VC-1 or tools\source-filter-override.txt says otherwise. The two filters
 # name their index differently, so the cache path follows the choice.
-active_source_filter = source_filter.resolve()
+active_source_filter = source_filter.resolve_for(src_file)
 cache_file = source_filter.cache_path(tmp_dir, src_file.stem, active_source_filter)
 # Fast pass is now MKV
 fast_output_file = tmp_dir / f"{src_file.stem}_fastpass.mkv"
```

## Step 4: scene detection (same rule)

```diff
--- a/tools/Scxvid-Scene-Detection.py
+++ b/tools/Scxvid-Scene-Detection.py
@@ -104,11 +104,11 @@
 def open_source(file, temp_dir):
     """Open the source with the same filter Progressive-Scene-Detection.py picks.
 
-    BestSource for BT.2020 (ffms2 can truncate those) or when
+    BestSource for BT.2020 (ffms2 can truncate those), VC-1, or when
     tools\\source-filter-override.txt asks for it, otherwise ffms2. The frame
     count has to match the .vpy av1an encodes from.
     """
-    bestsource = is_bt2020(file) or source_filter.read_override() == source_filter.BESTSOURCE
+    bestsource = is_bt2020(file) or source_filter.effective_override(file) == source_filter.BESTSOURCE
     if bestsource and not hasattr(core, "bs"):
         print("Warning: BestSource is not installed, using ffms2 for scene detection.", flush=True)
         bestsource = False
```

```diff
--- a/tools/Progressive-Scene-Detection.py
+++ b/tools/Progressive-Scene-Detection.py
@@ -564,16 +564,16 @@
 # ---------------------------------------------------------------------
 source_filter_override = None
 if not source_is_bt2020:
-    source_filter_override = source_filter.read_override()
+    source_filter_override = source_filter.effective_override(input_file.expanduser().resolve())
     if source_filter_override == source_filter.BESTSOURCE and not hasattr(core, "bs"):
-        print("\r\033[K\033[33mWarning: tools\\source-filter-override.txt selects BestSource but the "
+        print("\r\033[K\033[33mWarning: this source needs BestSource (VC-1 or tools\\source-filter-override.txt) but the "
               "BestSource VapourSynth plugin (`bs`) is not installed. Falling back to ffms2 for scene "
               "detection.\033[0m", flush=True)
         source_filter_override = None
     elif source_filter_override == source_filter.FFMS2 and not hasattr(core, "ffms2"):
         source_filter_override = None
     if source_filter_override is not None:
-        print(f"\r\033[KSource filter override: using {source_filter_override} for scene detection, "
+        print(f"\r\033[KSource filter: using {source_filter_override} for scene detection, "
               f"matching the encode's VapourSynth script", flush=True)
 
 
```

## Step 5 (optional): bat-builder menu text

Only wording, no effect on encodes.

```diff
--- a/tools/bat-builder.py
+++ b/tools/bat-builder.py
@@ -145,7 +145,7 @@
     """What the source filter menu entry shows for the current setting."""
     override = source_filter.read_override()
     if override is None:
-        return f"{source_filter.DEFAULT_FILTER} (default, no override file)"
+        return f"{source_filter.DEFAULT_FILTER} (default, BestSource for VC-1)"
     return f"{override} (set in tools\\{source_filter.OVERRIDE_FILENAME})"
 
 
@@ -173,7 +173,9 @@
         print("  1: ffms2 (default)")
         print("     Fast to index and light on disk. Seek based, so on a few")
         print("     awkward sources - open-GOP HDR/BT.2020 in particular - it can")
-        print("     return the wrong frames or stop short of the real end.\n")
+        print("     return the wrong frames or stop short of the real end.")
+        print("     Picking it here also forces it for VC-1 sources, which otherwise")
+        print("     use BestSource automatically.\n")
         print("  2: BestSource")
         print("     Decodes linearly and is frame exact, so it is the safer pick")
         print("     when ffms2 gives you a frame count mismatch, a truncated")
```

## Places left alone on purpose

- `video-input\template.vpy` is used as written, so it keeps its own source filter. The
  frame rate is still corrected at the mux.
- `settings-preview.py`, `template-preview.py` and `vspreview-dispatch.py` keep their filter;
  they only show previews.

## Check that it works

1. Make sure `tools\source-filter-override.txt` does not exist.
2. Put a short VC-1 clip in `video-input`. A clip cut with mkvmerge is a good test, because
   that is what triggered the wrong rate:
   `mkvmerge -o test.mkv --split parts:00:00:20-00:00:50 movie.mkv`
3. Run a .bat. The console should show:
   - `[Dispatch] VC-1 source detected; using BestSource automatically.`
   - `Scene detection source filter: BestSource`
   - `VC-1 source: output frame rate set to 24000/1001 (23.976 fps)`
4. Check the output in MediaInfo: same frame rate and length as the source.
5. Encode a non-VC-1 file too. None of the VC-1 lines should appear.

## Notes

- `VC1_CODECS` also contains `wmv3` (Windows Media 9), which MediaInfo labels VC-1. That has
  not been tested. Remove it to limit the fix to Blu-ray style VC-1.
- Files already encoded at the wrong rate must be encoded again. Move the old file out of
  `video-output` first, or it is skipped.
