"""One-time tonemap benchmark: vszip.Tonemap (CPU) vs vs-placebo's Tonemap (GPU).

Run by a bat-builder .bat that has tonemap=True, after its worker count is
known. Both tonemappers are fed through a real SVT-AV1 encode of a short cut of
your own HDR video, built the way the encode will be built:

  * the VapourSynth script comes from av1an-dispatch.py's own builder, with
    your settings.txt filters (denoise from the .bat, downscale, deband,
    dehalo, crop) and the source filter you picked;
  * the svt-av1 fork and CPU build (fork=, ARCH=) are installed the same way
    the dispatchers install them;
  * the encoder gets the .bat's CRF, FINAL_SPEED and final params, plus the
    BT.709 colour flags a tonemapped encode gets;
  * av1an runs with the .bat's worker count (WORKER_COUNT). When that is
    "auto", av1an benchmarks the count on the first run and the second run
    reuses the same number, so both tonemappers get the same workers.

Only av1an's encode phase is timed. Whichever tonemapper encodes more frames
per second is written to tools\\workercount-ssimu2.txt as

    tonemap-backend=vszip        (or placebo)
    tonemap-fps-vszip=...
    tonemap-fps-placebo=...

and tools/tonemap_backend.py uses it for every .bat with tonemap enabled.
Delete those lines (or the whole file) to benchmark again, or pass --force.

ssimu2-workercount.py writes the rest of that file. When the file does not
exist yet it is run first, so the file is never left holding only the tonemap
lines, which would make the .bat files skip the SSIMU2 benchmark.
"""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TOOLS_DIR.parent
sys.path.insert(0, str(TOOLS_DIR))

import tonemap_backend  # noqa: E402
from svt_fork_setup import setup_svt_av1_fork  # noqa: E402

BLUE = "\033[94m"
RED = "\033[91m"
RESET = "\033[0m"

CONFIG_FILE = Path(tonemap_backend.BENCHMARK_CONFIG)
SSIMU2_SCRIPT = TOOLS_DIR / "ssimu2-workercount.py"
AV1AN_LEGACY = TOOLS_DIR / "av1an_legacy.py"
MKVMERGE_EXE = TOOLS_DIR / "MKVToolNix" / "mkvmerge.exe"
MEDIAINFO_EXE = TOOLS_DIR / "MediaInfo_CLI" / "MediaInfo.exe"
FALLBACK_SAMPLE = TOOLS_DIR / "sample.mkv"
VIDEO_INPUT_DIR = ROOT_DIR / "video-input"
BENCH_DIR = TOOLS_DIR / "tonemap_bench_temp"
VIDEO_PATTERNS = ("*.mkv", "*.mp4", "*.m2ts")

# Sample cut from the source: prefer 3:00-4:00 (past any intro), else the
# first minute for short sources.
SAMPLE_RANGES = ("00:03:00-00:04:00", "00:00:00-00:01:00")

# Each worker gets two scenes so the encode reaches steady state, scenes are
# about two seconds long (each starts its own VapourSynth instance, as real
# scenes do, so the tonemapper's start-up cost is counted), and the whole run is
# capped so a slow preset on a big source does not take all evening.
SCENES_PER_WORKER = 2
SCENE_SECONDS = 2.0
MIN_SCENE_FRAMES = 12
MAX_BENCH_FRAMES = 1440

TC_BT709 = " --color-primaries 1 --transfer-characteristics 1 --matrix-coefficients 1"

# av1an_legacy.py with its Job.run wrapped so the `encode` step alone is timed:
# worker benchmarking (-w auto), job set-up and concatenation are left out.
TIMED_AV1AN = r"""
import os, sys, time
sys.path.insert(0, os.environ["TONEMAP_BENCH_TOOLS"])
import av1an_legacy as legacy

_run = legacy.Job.run

def _timed_run(self, *cmd, **kwargs):
    if len(cmd) >= 2 and cmd[0] == "encode" and cmd[1] == "--temp":
        started = time.perf_counter()
        code = _run(self, *cmd, **kwargs)
        with open(os.environ["TONEMAP_BENCH_TIMING"], "w", encoding="utf-8") as f:
            f.write(f"{code} {time.perf_counter() - started}")
        return code
    return _run(self, *cmd, **kwargs)

legacy.Job.run = _timed_run
sys.exit(legacy.main(sys.argv[1:]))
"""

# Loads a .vpy in a child process and reports what it outputs; the tonemapper's
# GPU context goes away with the child instead of staying open in this process
# while av1an encodes.
CLIP_INFO = r"""
import sys
import vapoursynth as vs
path = sys.argv[1]
ns = {"__name__": "__vpy__", "__file__": path}
with open(path, "r", encoding="utf-8") as f:
    exec(compile(f.read(), path, "exec"), ns, ns)
out = vs.get_outputs().get(0)
clip = getattr(out, "clip", out)
clip.get_frame(0)
print(f"CLIPINFO {clip.num_frames} {clip.fps.numerator} {clip.fps.denominator}")
"""


def log(msg=""):
    print(f"[Tonemap Bench] {msg}" if msg else "", flush=True)


def warn(msg):
    print(f"{RED}[Tonemap Bench] {msg}{RESET}", flush=True)


# --- arguments ---------------------------------------------------------------

def parse_args(argv):
    opts = {"mode": "av1an", "fork": "essential", "arch": "x86-64-v3", "denoise": None,
            "crf": "30", "final_speed": "4", "final_params": "", "workers": "",
            "autocrop": False, "verbose": False, "force": False}
    valued = {"--mode": "mode", "--fork": "fork", "--arch": "arch", "--denoise": "denoise",
              "--crf": "crf", "--final-speed": "final_speed", "--final-params": "final_params",
              "--workers": "workers"}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in valued:
            # --final-params may legitimately be empty or start with "--".
            if i + 1 < len(argv) and (arg == "--final-params" or not argv[i + 1].startswith("--")):
                opts[valued[arg]] = argv[i + 1]
                i += 2
            else:
                i += 1
            continue
        if arg == "--autocrop":
            opts["autocrop"] = True
        elif arg == "--verbose":
            opts["verbose"] = True
        elif arg == "--no-verbose":
            opts["verbose"] = False
        elif arg == "--force":
            opts["force"] = True
        i += 1
    opts["mode"] = (opts["mode"] or "av1an").strip().lower()
    return opts


def load_av1an_dispatch():
    """tools\\av1an-dispatch.py as a module (the hyphen needs importlib)."""
    module = sys.modules.get("av1an_dispatch")
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location("av1an_dispatch", TOOLS_DIR / "av1an-dispatch.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["av1an_dispatch"] = module
    spec.loader.exec_module(module)
    return module


# --- workercount-ssimu2.txt ---------------------------------------------------

def ensure_ssimu2_config():
    """Run ssimu2-workercount.py when its txt is missing. True when it exists."""
    if CONFIG_FILE.exists():
        return True
    print("\n-------------------------------------------------------------------------------")
    print("First Run Detected: Calculating optimal SSIMU2 settings...")
    print("-------------------------------------------------------------------------------")
    print("The tonemap benchmark keeps its result in tools\\workercount-ssimu2.txt,")
    print("which the SSIMU2 benchmark writes. Running that first...")
    try:
        subprocess.run([sys.executable, str(SSIMU2_SCRIPT)], cwd=str(ROOT_DIR))
    except OSError as e:
        warn(f"Could not run ssimu2-workercount.py: {e}")
    return CONFIG_FILE.exists()


def write_result(winner, fps_by_backend):
    """Put the tonemap-* lines into workercount-ssimu2.txt, keeping everything else."""
    try:
        lines = CONFIG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    kept = [line for line in lines
            if line.strip()
            and not line.split("=", 1)[0].strip().lower().replace("_", "-").startswith("tonemap-")]
    kept.append(f"{tonemap_backend.BENCHMARK_KEY}={winner}")
    for backend in (tonemap_backend.VSZIP, tonemap_backend.PLACEBO):
        fps = fps_by_backend.get(backend)
        kept.append(f"tonemap-fps-{backend}={fps:.2f}" if fps else f"tonemap-fps-{backend}=failed")
    tmp = CONFIG_FILE.with_suffix(".txt.tmp")
    tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
    os.replace(tmp, CONFIG_FILE)


# --- worker count ---------------------------------------------------------------

def resolve_workers(raw):
    """The .bat's WORKER_COUNT: a number, or "auto" (av1an benchmarks it)."""
    value = (raw or "").strip().strip('"').lower()
    if value.isdigit() and int(value) > 0:
        return value
    if value in ("auto", "0"):
        return "auto"
    # WORKER_COUNT was empty: fall back to what the .bats read themselves.
    try:
        for line in (TOOLS_DIR / "workercount-config.txt").read_text(
                encoding="utf-8", errors="replace").splitlines():
            key, _, val = line.partition("=")
            if key.strip().lower() == "workers" and val.strip().isdigit() and int(val) > 0:
                return val.strip()
    except OSError:
        pass
    return "auto"


def worker_guess(workers):
    """A number to size the benchmark by when av1an has not picked one yet."""
    if workers.isdigit():
        return int(workers)
    return max(1, (os.cpu_count() or 4) // 4)


# --- benchmark source -------------------------------------------------------------

def pick_source(dispatch):
    """(path, is_hdr): the first HDR video in video-input, else the first video,
    else the bundled sample."""
    files = dispatch.gather_input_files(str(VIDEO_INPUT_DIR), VIDEO_PATTERNS)
    files = [f for f in files if not Path(f).stem.lower().endswith(("-av1", "-output"))]
    for path in files:
        meta = dispatch.detect_color_metadata(path, str(MEDIAINFO_EXE))
        if meta and meta.get("is_hdr"):
            return Path(path), True
    if files:
        return Path(files[0]), False
    return FALLBACK_SAMPLE, False


def cut_sample(source):
    """A one-minute, audio-free cut of source in BENCH_DIR, or source itself."""
    target = BENCH_DIR / "tonemap-sample.mkv"
    mkvmerge = str(MKVMERGE_EXE) if MKVMERGE_EXE.exists() else "mkvmerge"
    for time_range in SAMPLE_RANGES:
        for stale in BENCH_DIR.glob("tonemap-sample*.mkv"):
            stale.unlink(missing_ok=True)
        cmd = [mkvmerge, "-o", str(target), "--no-audio", "--no-subtitles",
               "--split", f"parts:{time_range}", str(source)]
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600)
        except (OSError, subprocess.TimeoutExpired):
            break
        produced = [p for p in sorted(BENCH_DIR.glob("tonemap-sample*.mkv"))
                    if p.stat().st_size > 1024 * 1024]
        if produced:
            if produced[0] != target:
                produced[0].replace(target)
            return target
    warn(f"Could not cut a sample from {source.name}; benchmarking on the whole file.")
    return source


def clip_info(vpy_path):
    """(num_frames, fps_num, fps_den) of what the .vpy outputs, or None."""
    try:
        res = subprocess.run([sys.executable, "-c", CLIP_INFO, str(vpy_path)],
                             capture_output=True, text=True, errors="replace", timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as e:
        warn(f"Could not load the benchmark script: {e}")
        return None
    for line in (res.stdout or "").splitlines():
        if line.startswith("CLIPINFO "):
            _, frames, num, den = line.split()
            return int(frames), int(num), int(den)
    tail = (res.stderr or "").strip().splitlines()[-5:]
    warn("The benchmark VapourSynth script failed to load:")
    for line in tail:
        print(f"    {line}")
    return None


def plan_scenes(total_frames, fps, workers):
    """Equal scenes covering the first N frames: [(start, end), ...]."""
    scene_len = max(MIN_SCENE_FRAMES, int(round(fps * SCENE_SECONDS)))
    wanted = max(2, workers * SCENES_PER_WORKER)
    if wanted * scene_len > MAX_BENCH_FRAMES:
        scene_len = max(MIN_SCENE_FRAMES, MAX_BENCH_FRAMES // wanted)
    count = max(1, min(wanted, total_frames // scene_len))
    return [(i * scene_len, (i + 1) * scene_len) for i in range(count)]


# --- the encode -------------------------------------------------------------------

def encoder_params(opts, dispatch, workers):
    """What the .bat's dispatcher hands SVT-AV1 for a tonemapped final pass."""
    final_params = dispatch.resolve_fgs_table_path(opts["final_params"] or "", str(ROOT_DIR), str(TOOLS_DIR))
    (final_params,) = dispatch.strip_lp_for_mc_denoise(opts["fork"], final_params)
    if opts["mode"] == "autoboost" and workers.isdigit() and int(workers) in (1, 2):
        # dispatch.py drops --lp 3 at 1-2 workers.
        final_params = final_params.replace("--lp 3", "")
    params = f"--crf {opts['crf']} --preset {opts['final_speed']} {final_params}{TC_BT709}"
    return " ".join(params.split())


def run_encode(backend, vpy_path, scenes_path, params, workers, verbose):
    """Encode with av1an; returns (encode_seconds, workers_used) or (None, workers)."""
    work = BENCH_DIR / f"av1an-{backend}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    timing = work / "encode-time.txt"
    report = work / "workers-report.txt"
    env = os.environ.copy()
    env["TONEMAP_BENCH_TOOLS"] = str(TOOLS_DIR)
    env["TONEMAP_BENCH_TIMING"] = str(timing)
    env["AV1AN_WORKERS_REPORT"] = str(report)
    # Always av1an's compact progress, even with VERBOSE=--verbose: the
    # full-screen TUI clears the console and hides the benchmark's own output.
    env.pop("AUTOBOOST_AV1AN_PROGRESS", None)
    cmd = [sys.executable, "-c", TIMED_AV1AN,
           "-i", str(vpy_path), "-e", "svt-av1", "--no-defaults",
           "--photon-noise", "0", "-w", workers,
           "-s", str(scenes_path), "-o", str(work / "out.mkv"), "-v", params]
    if verbose:
        log(f"av1an: {' '.join(cmd[3:])}")
    try:
        subprocess.run(cmd, cwd=str(work), env=env)
    except OSError as e:
        warn(f"Could not start av1an: {e}")
        return None, workers

    if workers == "auto":
        try:
            picked = report.read_text(encoding="utf-8").strip()
            if picked.isdigit() and int(picked) > 0:
                workers = picked
        except OSError:
            pass
    try:
        code, seconds = timing.read_text(encoding="utf-8").split()
        if int(code) == 0 and float(seconds) > 0:
            return float(seconds), workers
    except (OSError, ValueError):
        pass
    return None, workers


# --- main --------------------------------------------------------------------------

def main(argv):
    opts = parse_args(argv)

    if not ensure_ssimu2_config():
        warn("tools\\workercount-ssimu2.txt was not written, so there is nowhere to keep the")
        warn("tonemap result. Skipping the tonemap benchmark; the encode probes the GPU instead.")
        return 0

    existing = tonemap_backend.read_benchmark_winner()
    if existing and not opts["force"]:
        log(f"Tonemap method already benchmarked for this PC: {existing} "
            f"(tools\\workercount-ssimu2.txt).")
        return 0

    dispatch = load_av1an_dispatch()
    import vpy_template

    if vpy_template.find_template(None):
        log("video-input\\template.vpy is the filter chain, so the tonemap there is your own.")
        log("Nothing to benchmark; skipping.")
        return 0

    print("\n-------------------------------------------------------------------------------")
    print("One-time tonemap benchmark: vszip (CPU) vs vs-placebo (GPU)")
    print("-------------------------------------------------------------------------------")
    print("Both tonemappers are run through a short real encode with this .bat's")
    print("encoder settings, worker count and settings.txt filters. The faster one is")
    print("saved to tools\\workercount-ssimu2.txt and used for every tonemapped encode.")
    print("")

    # Both tonemappers must produce a picture at all before speed matters:
    # vs-placebo hands back black frames on some GPUs (see tonemap_backend.py).
    usable = []
    for backend in (tonemap_backend.VSZIP, tonemap_backend.PLACEBO):
        works, reason = tonemap_backend.probe_tonemap(backend)
        if works:
            usable.append(backend)
        else:
            warn(f"{backend} cannot be used on this PC: {reason}")
    if not usable:
        warn("Neither tonemapper works here; leaving the choice to the encode's own probe.")
        return 0
    if len(usable) == 1:
        log(f"Only {usable[0]} works on this PC, so it is used without an encode test.")
        write_result(usable[0], {})
        return 0

    shutil.rmtree(BENCH_DIR, ignore_errors=True)
    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    try:
        return run_benchmark(opts, dispatch)
    finally:
        shutil.rmtree(BENCH_DIR, ignore_errors=True)


def run_benchmark(opts, dispatch):
    verbose = opts["verbose"]
    workers = resolve_workers(opts["workers"])

    source, is_hdr = pick_source(dispatch)
    if not source.exists():
        warn("No video in video-input and no tools\\sample.mkv; skipping the tonemap benchmark.")
        return 0
    if is_hdr:
        log(f"Source: {source.name} (HDR)")
    else:
        log(f"Source: {source.name} (no HDR video in video-input; the tonemappers still")
        log("do the same work per frame, so the comparison holds)")
    sample = cut_sample(source) if source != FALLBACK_SAMPLE else source

    # settings.txt as the dispatcher will see it: DENOISE from the .bat is what
    # the dispatcher writes into settings.txt right before encoding.
    settings = dict(dispatch.load_script_settings(str(ROOT_DIR / "settings.txt")))
    if opts["denoise"] is not None:
        settings["denoise"] = "True" if dispatch.parse_bool_setting(opts["denoise"]) else "False"
    settings["tonemap_backend"] = tonemap_backend.PLACEBO

    log(f"svt-av1 fork: {opts['fork']} ({opts['arch']})")
    out = io.StringIO()
    with contextlib.redirect_stdout(sys.stdout if verbose else out):
        setup_svt_av1_fork(str(TOOLS_DIR), opts["fork"], arch=opts["arch"], verbose=True)
        try:
            built = dispatch.build_vapoursynth_script(
                str(sample), str(BENCH_DIR), str(TOOLS_DIR), settings,
                autocrop=opts["autocrop"], tonemap=True)
        except SystemExit:
            built = None
        except Exception as e:
            print(f"[Tonemap Bench] Building the VapourSynth script failed: {e}")
            built = None
    if not built or not os.path.exists(built):
        if not verbose:
            print(out.getvalue())
        warn("Could not build the VapourSynth script; skipping the tonemap benchmark.")
        return 0

    placebo_text = Path(built).read_text(encoding="utf-8")
    placebo_block = tonemap_backend.vpy_tonemap_block(tonemap_backend.PLACEBO, True)
    vszip_block = tonemap_backend.vpy_tonemap_block(tonemap_backend.VSZIP, True)
    if placebo_block not in placebo_text or "final.set_output(0)" not in placebo_text:
        warn("The VapourSynth script does not have the expected layout; skipping.")
        return 0

    info = clip_info(built)
    if not info:
        return 0
    total_frames, fps_num, fps_den = info
    scenes = plan_scenes(total_frames, fps_num / max(1, fps_den), worker_guess(workers))
    bench_frames = scenes[-1][1]
    scenes_path = BENCH_DIR / "scenes.json"
    scene_list = [{"start_frame": a, "end_frame": b, "zone_overrides": None} for a, b in scenes]
    scenes_path.write_text(json.dumps({"frames": bench_frames, "scenes": scene_list,
                                       "split_scenes": scene_list}), encoding="utf-8")

    # Same script for both, trimmed to the benchmarked frames; only the tonemap
    # call differs.
    trimmed = placebo_text.replace("final.set_output(0)",
                                   f"final = final[:{bench_frames}]\nfinal.set_output(0)")
    vpys = {tonemap_backend.PLACEBO: BENCH_DIR / "bench-placebo.vpy",
            tonemap_backend.VSZIP: BENCH_DIR / "bench-vszip.vpy"}
    vpys[tonemap_backend.PLACEBO].write_text(trimmed, encoding="utf-8")
    vpys[tonemap_backend.VSZIP].write_text(trimmed.replace(placebo_block, vszip_block), encoding="utf-8")

    params = encoder_params(opts, dispatch, workers)
    log(f"Encoder settings: {params}")
    log(f"Benchmark: {bench_frames} frames in {len(scenes)} scenes, workers: {workers}")

    fps_by_backend = {}
    for backend in (tonemap_backend.PLACEBO, tonemap_backend.VSZIP):
        label = "vs-placebo (GPU)" if backend == tonemap_backend.PLACEBO else "vszip (CPU)"
        log("")
        log(f"Encoding with {label}...")
        seconds, workers = run_encode(backend, vpys[backend], scenes_path, params, workers, verbose)
        if seconds:
            fps_by_backend[backend] = bench_frames / seconds
            log(f"{label}: {fps_by_backend[backend]:.2f} fps ({seconds:.1f}s, {workers} workers)")
        else:
            warn(f"{label}: the encode failed.")

    if not fps_by_backend:
        warn("Both benchmark encodes failed; nothing written. The encode probes the GPU instead.")
        return 0

    winner = max(fps_by_backend, key=fps_by_backend.get)
    write_result(winner, fps_by_backend)
    print("")
    print("-------------------------------------------------------------------------------")
    for backend in (tonemap_backend.VSZIP, tonemap_backend.PLACEBO):
        fps = fps_by_backend.get(backend)
        mark = "  <-- faster, saved" if backend == winner else ""
        print(f"  {backend:8s} {f'{fps:.2f} fps' if fps else 'failed'}{mark}")
    print(f"{BLUE}Tonemap method for this PC: {winner} (tools\\workercount-ssimu2.txt){RESET}")
    print("Delete the tonemap- lines in that file to run this benchmark again.")
    print("-------------------------------------------------------------------------------")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        shutil.rmtree(BENCH_DIR, ignore_errors=True)
        sys.exit(130)
