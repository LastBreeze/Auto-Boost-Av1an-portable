"""Legacy av1an command line on top of the Condor-based av1an.exe (1.0+).

av1an 1.0 replaced the one-shot command line (`av1an -i in -o out -s scenes.json
-v "params" --resume ...`) with a job file driven by subcommands (init, scenes,
detect-scenes, encode, concatenate). Every script in this package was written
against the old command line, so instead of teaching each of them Condor, they
run this module with the arguments they always passed:

    python av1an_legacy.py -i in.vpy -o out.mkv -s scenes.json -v "..." --resume

and it performs the same work through av1an.exe, keeping the files the scripts
read from av1an's temp folder in their legacy shape:

  <temp>/done.json     {"frames": N, "done": {"00000": {"frames", "size_bytes"}}}
                       written when the encode ends
  <temp>/chunks.json   one entry per scene: index, start/end frame, encoder,
                       video_params, source_cmd ... AfterZone edits this file and
                       re-runs with --resume; the edits are applied to the job
  <temp>/encode/NNNNN.ivf  the encoded scenes (deleting one re-encodes it)

The Condor job itself lives in <temp>/condor.json and <temp>/condor/.
Options the scripts pass that Condor has no equivalent for are accepted and
ignored (--cache-mode, --keep, --no-defaults, --pix-format, ...).
"""
import argparse
import copy
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(TOOLS_DIR)
AV1AN_EXE = os.path.join(TOOLS_DIR, "av1an", "av1an.exe")
VSSCRIPT_DLL = os.path.join(ROOT_DIR, "VapourSynth", "VSScript.dll")

ENCODERS = {"svt-av1": "svt-av1", "svt_av1": "svt-av1", "svtav1": "svt-av1",
            "aom": "aom", "x264": "x264", "x265": "x265", "rav1e": "rav1e",
            "vpx": "vpx"}
CONDOR_ENCODER_KEYS = {"svt-av1": "SVTAV1", "aom": "AOM", "x264": "X264",
                       "x265": "X265", "rav1e": "RAV1E", "vpx": "VPX"}
LEGACY_ENCODER_NAMES = {"svt-av1": "svt_av1", "aom": "aom", "x264": "x264",
                        "x265": "x265", "rav1e": "rav1e", "vpx": "vpx"}
DECODERS = {"bestsource": "bestsource", "lsmash": "lsmash", "ffms2": "vs-ffms2",
            "dgdecnv": "dgdecnv"}


def log(msg):
    print(f"[av1an] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- arguments

def parse_args(argv):
    p = argparse.ArgumentParser(prog="av1an", add_help=False, allow_abbrev=False)
    p.add_argument("-i", "--input")
    p.add_argument("-o", "--output")
    p.add_argument("--temp")
    p.add_argument("-e", "--encoder", default="svt-av1")
    p.add_argument("-v", "--video-params")
    p.add_argument("-w", "--workers")
    p.add_argument("-s", "--scenes")
    p.add_argument("-r", "--resume", action="store_true")
    p.add_argument("-y", action="store_true", dest="overwrite")
    p.add_argument("--force", action="store_true")
    p.add_argument("-m", "--chunk-method")
    p.add_argument("-c", "--concat", default="mkvmerge")
    p.add_argument("-a", "--audio-params")
    p.add_argument("--photon-noise")
    p.add_argument("--chroma-noise", action="store_true")
    p.add_argument("-x", "--extra-split", type=int)
    p.add_argument("--min-scene-len", type=int)
    p.add_argument("--sc-only", action="store_true")
    p.add_argument("--force-keyframes")
    p.add_argument("--vspipe-args", nargs="+")
    # av1an's own VapourSynth filters for a video input, e.g. "crop:top=140;bottom=140;".
    # Repeat the flag for several; each is handed to `av1an init --filters`.
    p.add_argument("--filters", action="append")
    p.add_argument("--max-tries")
    p.add_argument("--quiet", "-q", action="store_true")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("-l", "--log-file")
    # Accepted for compatibility; Condor has no equivalent.
    for flag in ("--keep", "--no-defaults", "--set-thread-affinity",
                 "--ignore-frame-mismatch"):
        p.add_argument(flag, action="store_true")
    for flag in ("--cache-mode", "--pix-format", "--split-method", "--sc-method",
                 "--sc-pix-format", "--sc-downscale-height", "--photon-noise-width",
                 "--photon-noise-height", "--log-level", "--passes"):
        p.add_argument(flag)
    # Values such as "-an" or "--preset 4 ..." start with a dash, which argparse
    # would read as another option; bind each to its flag as --flag=value.
    takes_value = {opt for a in p._actions if a.nargs is None and a.option_strings
                   and not isinstance(a, (argparse._StoreTrueAction,))
                   for opt in a.option_strings}
    joined, i = [], 0
    while i < len(argv):
        if argv[i] in takes_value and i + 1 < len(argv):
            joined.append(f"{argv[i]}={argv[i + 1]}")
            i += 2
        else:
            joined.append(argv[i])
            i += 1
    args, unknown = p.parse_known_args(joined)
    if unknown:
        log(f"ignoring options with no Condor equivalent: {' '.join(unknown)}")
    if not args.input:
        p.error("-i/--input is required")
    return args


def params_tokens(text):
    if not text:
        return []
    if isinstance(text, list):
        return [str(t) for t in text]
    tokens = shlex.split(text, posix=False)
    # posix=False keeps Windows backslashes but also the quotes around a token
    return [t[1:-1] if len(t) > 1 and t[0] == t[-1] and t[0] in "\"'" else t for t in tokens]


def condor_params(tokens):
    """One --params string for av1an.exe. It splits the string with POSIX shell
    rules, which would eat the backslashes of Windows paths, so every token is
    quoted for that."""
    return " ".join(shlex.quote(t) for t in tokens)


def looks_like_label(tokens):
    """Progressive-Scene-Detection passes a coloured title as --video-params
    together with --force, purely as a TUI caption; it is not encoder input."""
    return bool(tokens) and ("\x1b" in tokens[0] or not tokens[0].startswith("-"))


# ---------------------------------------------------------------- condor calls

class Job:
    def __init__(self, args):
        self.args = args
        self.input = os.path.abspath(args.input)
        if args.temp:
            self.temp = os.path.abspath(args.temp)
        else:
            digest = hashlib.blake2b(self.input.encode("utf-8"), digest_size=4).hexdigest()
            self.temp = os.path.abspath("." + digest[:7])
        self.config = os.path.join(self.temp, "condor.json")
        self.condor_temp = os.path.join(self.temp, "condor")
        self.encode_dir = os.path.join(self.temp, "encode")
        self.state_path = os.path.join(self.temp, "legacy_state.json")
        self.init_path = os.path.join(self.temp, "legacy_init.json")
        self.encoder = ENCODERS.get((args.encoder or "svt-av1").lower(), "svt-av1")
        tokens = params_tokens(args.video_params)
        if args.force and looks_like_label(tokens):
            tokens = []
        self.global_params = tokens
        self.global_iso = args.photon_noise if args.photon_noise not in (None, "", "0") else None
        # -w auto (or 0): av1an benchmarks the worker count itself on the real
        # scenes before encoding, the way Condor does when WORKERS is empty.
        w = str(args.workers or "").strip().lower()
        self.fixed_workers = w if w.isdigit() and int(w) > 0 else None
        self.auto_workers = w in ("auto", "0")

    def run(self, *cmd, check=True, quiet=False, progress=False):
        full = [AV1AN_EXE, *cmd, "--config-file", self.config]
        # AUTOBOOST_AV1AN_PROGRESS=full (set by Auto-Boost-Av1an.py --verbose)
        # gives av1an its full-screen TUI. The screen is cleared first so that
        # when the TUI exits, the earlier log is not left behind under it.
        full_tui = progress and os.environ.get("AUTOBOOST_AV1AN_PROGRESS", "").lower() == "full"
        if progress:
            full += ["--progress", "full" if full_tui else "compact"]
        if full_tui and sys.stdout.isatty():
            os.system("cls" if os.name == "nt" else "clear")
        if self.args.verbose:
            full.append("--verbose")
        if self.args.log_file:
            full += ["--logs", self.args.log_file]
        out = subprocess.DEVNULL if quiet else None
        result = subprocess.run(full, stdout=out, stderr=out if quiet else None)
        if check and result.returncode != 0:
            raise SystemExit(f"[av1an] '{' '.join(cmd[:2])}' failed (exit {result.returncode})")
        return result.returncode

    def load(self):
        for _ in range(20):
            try:
                with open(self.config, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                time.sleep(0.1)
        return None

    def save(self, data):
        tmp = self.config + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self.config)


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- scenes

def load_legacy_scenes(path):
    data = read_json(path)
    if not isinstance(data, dict):
        raise SystemExit(f"[av1an] could not read scenes file {path}")
    scenes = data.get("split_scenes") or data.get("scenes") or []
    return data, [s for s in scenes if s.get("end_frame", 0) > s.get("start_frame", 0)]


def split_at_keyframes(cuts, keyframes):
    out = []
    for start, end in cuts:
        points = sorted(k for k in keyframes if start < k < end)
        for k in points:
            out.append((start, k))
            start = k
        out.append((start, end))
    return out


def detect_scenes(job):
    """Run Condor's scene detector and return [(start, end)]."""
    data = job.load()
    method = data["condor"]["sequence_config"]["scene_detector"]["method"]
    settings = next(iter(method.values()))
    if job.args.min_scene_len:
        settings["minimum_length"] = job.args.min_scene_len
    if job.args.extra_split is not None:
        # legacy -x 0 disables extra splitting
        settings["maximum_length"] = job.args.extra_split or 1_000_000
    job.save(data)
    job.run("detect-scenes", "--temp", job.condor_temp, progress=True)
    data = job.load()
    cuts = [(s["start_frame"], s["end_frame"]) for s in data["condor"]["scenes"]]
    if job.args.force_keyframes:
        keys = [int(k) for k in job.args.force_keyframes.split(",") if k.strip()]
        cuts = split_at_keyframes(cuts, keys)
    return cuts


def desired_from_scenes(job, scenes):
    """Legacy scene list (with zone_overrides) -> chunk descriptions."""
    out = []
    for s in scenes:
        z = s.get("zone_overrides") or {}
        enc = ENCODERS.get(str(z.get("encoder") or job.encoder).lower().replace("_", "-"),
                           job.encoder)
        params = params_tokens(z["video_params"]) if z.get("video_params") else list(job.global_params)
        iso = z.get("photon_noise", job.global_iso)
        out.append({"start": int(s["start_frame"]), "end": int(s["end_frame"]),
                    "encoder": enc, "params": params,
                    "passes": int(z.get("passes") or 1),
                    "iso": None if iso in (None, "", 0, "0") else str(iso)})
    return out


def desired_from_chunks(job, chunks):
    out = []
    for c in sorted(chunks, key=lambda c: int(c.get("index", 0))):
        enc = ENCODERS.get(str(c.get("encoder") or job.encoder).lower().replace("_", "-"),
                           job.encoder)
        iso = c.get("photon_noise", job.global_iso)
        out.append({"start": int(c["start_frame"]), "end": int(c["end_frame"]),
                    "encoder": enc, "params": params_tokens(c.get("video_params") or []),
                    "passes": int(c.get("passes") or 1),
                    "iso": None if iso in (None, "", 0, "0") else str(iso)})
    return out


def same_chunk(a, b):
    return all(a.get(k) == b.get(k) for k in ("start", "end", "encoder", "params", "passes", "iso"))


def scene_file(job, index):
    return os.path.join(job.encode_dir, f"{index:05d}.ivf")


def apply_settings(job, indices, desired):
    """Give the addressed scenes their encoder/params, one call per distinct set."""
    groups = {}
    for i in indices:
        d = desired[i]
        key = (d["encoder"], tuple(d["params"]), d["passes"], d["iso"])
        groups.setdefault(key, []).append(i)
    for (enc, params, passes, iso), idx in groups.items():
        for n in range(0, len(idx), 200):   # keep the command line short
            part = ",".join(str(i) for i in idx[n:n + 200])
            cmd = ["scenes", part, "set", "encoder", enc, "--passes", str(passes)]
            if params:
                cmd += ["--params", condor_params(params)]
            if iso:
                cmd += ["--iso", iso]
            job.run(*cmd, quiet=not job.args.verbose)


def add_scenes(job, desired, first):
    """Append desired[first:] to the job's scene list.

    `scenes add` loads and rewrites the whole condor.json per call, so a film's
    ~1000 scenes took the better part of an hour with the CPU idle. Instead the
    first scene is added by av1an itself and the rest are written in one save as
    copies of it, which keeps every per-scene field this av1an build expects
    (the same idea as condor-dispatch.py's inject_scenes).
    """
    todo = desired[first:]
    if not todo:
        return
    log(f"registering {len(todo)} scenes with av1an...")
    job.run("scenes", "add", str(todo[0]["start"]), str(todo[0]["end"]), quiet=True)
    if len(todo) > 1:
        data = job.load()
        scenes = data["condor"]["scenes"]
        template = next(s for s in scenes
                        if (s["start_frame"], s["end_frame"]) == (todo[0]["start"], todo[0]["end"]))
        for d in todo[1:]:
            scene = copy.deepcopy(template)
            scene["start_frame"], scene["end_frame"] = d["start"], d["end"]
            scenes.append(scene)
        scenes.sort(key=lambda s: s["start_frame"])
        job.save(data)
    apply_settings(job, range(first, len(desired)), desired)


# ---------------------------------------------------------------- job setup

def init_signature(job):
    """What `init` bakes into the job and a resume cannot change afterwards: the
    decoder and the av1an --filters (the crop, for a video input)."""
    return {"input": os.path.normcase(job.input),
            "decoder": (job.args.chunk_method or "").lower(),
            "filters": list(job.args.filters or [])}


def init_matches(job):
    saved = read_json(job.init_path)
    if saved is None:
        # A job from before this file existed was always initialised without
        # --filters; it stays resumable as long as none are asked for now.
        return not job.args.filters
    return saved == init_signature(job)


def init_job(job, output):
    for path in (job.config, job.config + ".lock", job.state_path, job.init_path,
                 os.path.join(job.temp, "done.json"), os.path.join(job.temp, "chunks.json")):
        if os.path.exists(path):
            os.remove(path)
    shutil.rmtree(job.condor_temp, ignore_errors=True)
    shutil.rmtree(job.encode_dir, ignore_errors=True)
    os.makedirs(job.temp, exist_ok=True)
    cmd = ["init", job.input, output, "--temp", job.condor_temp, "-e", job.encoder,
           "--concat", job.args.concat or "mkvmerge", "--overwrite"]
    if job.global_params:
        cmd += ["--params", condor_params(job.global_params)]
    if job.fixed_workers:
        cmd += ["-w", job.fixed_workers]
    if job.global_iso:
        cmd += ["--photon-noise", job.global_iso]
    if job.args.max_tries:
        cmd += ["--max-tries", str(job.args.max_tries)]
    decoder = DECODERS.get((job.args.chunk_method or "").lower())
    if decoder and not job.input.lower().endswith((".vpy", ".py")):
        cmd += ["--decoder", decoder]
    for item in job.args.vspipe_args or []:
        cmd += ["--vs-args", item]
    for item in job.args.filters or []:
        cmd += ["--filters", item]
    if job.args.audio_params and "-an" in job.args.audio_params.split():
        cmd += ["--discard", "audio"]
    job.run(*cmd, quiet=not job.args.verbose)
    write_json(job.init_path, init_signature(job))
    os.makedirs(job.encode_dir, exist_ok=True)
    job.run("encode", "set", "scenes-directory", job.encode_dir, quiet=True)
    job.run("concatenate", "set", "scenes-directory", job.encode_dir, quiet=True)


def rebuild_scene_list(job, desired, have, state):
    """Rewrite the job's scene list to `desired` in one save, keeping finished work.

    The scene list only changes on a resume when chunks.json was edited, which
    is AfterZone splitting chunks at zone edges. AfterZone has already moved
    the replaced chunk files aside and renumbered every kept one to its new
    index, so encode\\NNNNN.ivf belongs to desired[NNNNN]. A scene whose frames
    and settings are unchanged and whose file is there keeps its record, so it
    is not encoded again; deleting from the first changed scene on, as before,
    re-encoded every scene after the first split. The rest are added without a
    file, and the caller's missing-file check resets and re-encodes them.

    Returns False (nothing changed) when there is no scene to copy from.
    """
    data = job.load()
    old = data["condor"]["scenes"]
    if not old:
        return False
    old_by_range = {}
    for j, rng in enumerate(have):
        old_by_range.setdefault(rng, j)

    new_scenes = []
    for i, d in enumerate(desired):
        j = old_by_range.get((d["start"], d["end"]))
        path = scene_file(job, i)
        keep = (j is not None and j < len(state) and same_chunk(state[j], d)
                and os.path.exists(path))
        scene = copy.deepcopy(old[j] if j is not None else old[min(i, len(old) - 1)])
        scene["start_frame"], scene["end_frame"] = d["start"], d["end"]
        if keep:
            # Condor records which file a finished scene produced; it moved.
            pe = (scene.get("sequence_data") or {}).get("parallel_encoder") or {}
            artifact = ((pe.get("provenance") or {}).get("context") or {}).get("artifact")
            if isinstance(artifact, dict) and artifact.get("path"):
                artifact["path"] = os.path.join(os.path.dirname(artifact["path"]),
                                                os.path.basename(path))
        else:
            scene["sub_scenes"] = None
            try:
                os.remove(path)
            except OSError:
                pass
        new_scenes.append(scene)

    data["condor"]["scenes"] = new_scenes
    job.save(data)
    # The concatenator caches the mkvmerge command, which lists every scene file.
    try:
        os.remove(os.path.join(job.encode_dir, "Scene Concatenator", "options.json"))
    except OSError:
        pass
    # Every scene the copy did not keep is reset and given its settings, even
    # one that never finished, so no scene runs with a record from other frames.
    redo = [i for i, d in enumerate(desired) if not os.path.exists(scene_file(job, i))]
    if redo:
        job.run("scenes", ",".join(map(str, redo)), "reset", "parallel-encoder", quiet=True)
        apply_settings(job, redo, desired)
    log(f"scene list changed: {len(desired) - len(redo)} finished scene(s) kept, "
        f"{len(redo)} will be encoded.")
    return True


def sync_job(job, desired):
    """Bring an existing job's scenes in line with `desired`, keeping every
    finished scene that did not change."""
    data = job.load()
    have = [(s["start_frame"], s["end_frame"]) for s in data["condor"]["scenes"]]
    state = (read_json(job.state_path) or {}).get("chunks") or []
    first_diff = None
    changed = []
    for i, d in enumerate(desired):
        if i >= len(have) or have[i] != (d["start"], d["end"]):
            first_diff = i
            break
        if i >= len(state) or not same_chunk(state[i], d):
            changed.append(i)
    else:
        if len(have) > len(desired):
            first_diff = len(desired)

    if first_diff is not None and first_diff < len(have) and \
            rebuild_scene_list(job, desired, have, state):
        # Every scene is in place now and the ones to redo are reset below.
        first_diff = None
    elif first_diff is not None and first_diff < len(have):
        job.run("scenes", f"{first_diff}-{len(have) - 1}", "delete", quiet=True)
        for i in range(first_diff, len(have)):
            try:
                os.remove(scene_file(job, i))
            except OSError:
                pass

    # A finished scene whose file was deleted (AfterZone does this to force a
    # re-encode) is encoded again.
    scenes = job.load()["condor"]["scenes"]
    for i, s in enumerate(scenes):
        pe = (s.get("sequence_data") or {}).get("parallel_encoder") or {}
        if pe.get("completed_on") and not os.path.exists(scene_file(job, i)) and i not in changed:
            changed.append(i)
    if changed:
        changed.sort()
        for i in changed:
            try:
                os.remove(scene_file(job, i))
            except OSError:
                pass
        job.run("scenes", ",".join(map(str, changed)), "reset", "parallel-encoder", quiet=True)
        apply_settings(job, changed, desired)
        log(f"{len(changed)} scene(s) changed since the last run and will be encoded again.")
    if first_diff is not None:
        add_scenes(job, desired, first_diff)
        log(f"scene list changed from scene {first_diff} on; those scenes will be encoded again.")
    if job.fixed_workers:
        job.run("encode", "set", "workers", job.fixed_workers, quiet=True, check=False)


# ---------------------------------------------------------------- legacy files

def vspipe_cmd(path, start, end):
    words = ["vspipe", path, "-c", "y4m", "-", "-s", str(start), "-e", str(end - 1)]
    return [{"Windows": list(w.encode("utf-8"))} for w in words]


def write_chunks_json(job, desired):
    is_vpy = job.input.lower().endswith((".vpy", ".py"))
    chunks = []
    for i, d in enumerate(desired):
        entry = {"temp": job.temp, "index": i,
                 "input": ({"VapourSynth": {"path": job.input, "vspipe_args": job.args.vspipe_args or [],
                                            "is_proxy": False}} if is_vpy
                           else {"Video": {"path": job.input, "is_proxy": False}}),
                 "source_cmd": vspipe_cmd(job.input, d["start"], d["end"]) if is_vpy else None,
                 "output_ext": "ivf", "start_frame": d["start"], "end_frame": d["end"],
                 "frames": d["end"] - d["start"], "passes": d["passes"],
                 "video_params": d["params"],
                 "encoder": LEGACY_ENCODER_NAMES.get(d["encoder"], d["encoder"])}
        if d["iso"]:
            entry["photon_noise"] = d["iso"]
        chunks.append(entry)
    write_json(os.path.join(job.temp, "chunks.json"), chunks)
    write_json(job.state_path, {"chunks": desired})


def write_done_json(job):
    data = job.load()
    if not data:
        return
    scenes = data["condor"]["scenes"]
    done = {}
    for i, s in enumerate(scenes):
        pe = (s.get("sequence_data") or {}).get("parallel_encoder") or {}
        if pe.get("completed_on"):
            done[f"{i:05d}"] = {"frames": s["end_frame"] - s["start_frame"],
                                "size_bytes": pe.get("bytes") or 0}
    total = scenes[-1]["end_frame"] if scenes else 0
    write_json(os.path.join(job.temp, "done.json"),
               {"frames": total, "done": done, "audio_done": True})


def write_legacy_scenes(path, cuts, frames):
    scenes = [{"start_frame": a, "end_frame": b, "zone_overrides": None} for a, b in cuts]
    write_json(path, {"frames": frames, "scenes": scenes, "split_scenes": scenes})


def report_workers(workers):
    """Tell the dispatcher which worker count the benchmark settled on, the
    moment it is known and before the encode starts, so it can be saved into
    the .bat at once. condor.json cannot be read during the encode, so the
    count goes into the file named by AV1AN_WORKERS_REPORT instead."""
    path = os.environ.get("AV1AN_WORKERS_REPORT")
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(str(workers))
        os.replace(tmp, path)
    except OSError as e:
        log(f"could not report the worker count: {e}")


# ---------------------------------------------------------------- main

def main(argv):
    args = parse_args(argv)
    if not os.path.exists(AV1AN_EXE):
        raise SystemExit(f"[av1an] {AV1AN_EXE} not found")
    # Always the package's own VapourSynth: a system-wide VSSCRIPT_PATH (from a
    # separate Python/VapourSynth install) would load the wrong plugins, or fail.
    os.environ["VSSCRIPT_PATH"] = VSSCRIPT_DLL
    # Portable: av1an.exe finds encoders, vspipe and mkvmerge on PATH, so PATH is
    # the package's tool folders plus the core Windows folders and nothing else.
    # A system-wide ffmpeg/mkvmerge/aomenc/VapourSynth must never be picked up.
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    os.environ["PATH"] = os.pathsep.join([
        os.path.join(TOOLS_DIR, "av1an"),
        os.path.join(ROOT_DIR, "VapourSynth"),
        os.path.join(ROOT_DIR, "VapourSynth", "Scripts"),
        os.path.join(TOOLS_DIR, "MKVToolNix"),
        os.path.join(system_root, "System32"),
        system_root,
        os.path.join(system_root, "System32", "Wbem"),
    ])
    job = Job(args)
    output = os.path.abspath(args.output) if args.output else os.path.join(job.temp, "output.mkv")

    resume = args.resume and os.path.exists(job.config)
    if resume and not init_matches(job):
        # A different crop means differently sized frames: the finished scenes
        # cannot be mixed with new ones, so the job starts over.
        log("input decoder or filters (crop) changed since this job was started; "
            "starting the encode over.")
        resume = False
    if not resume:
        init_job(job, output)
    elif args.output:
        # A resumed job keeps the output path it was initialised with, which is
        # relative to the cwd of the first run (the dispatchers run in temp\,
        # AfterZone in the job's own folder). Point it at the -o asked for now.
        # concatenate's own output (null unless set) overrides the job's output.
        condor = (job.load() or {}).get("condor") or {}
        concat = ((condor.get("sequence_config") or {}).get("scene_concatenator") or {})
        saved_path = concat.get("output") or (condor.get("output") or {}).get("path")
        if not saved_path or os.path.normcase(os.path.abspath(saved_path)) != os.path.normcase(output):
            job.run("concatenate", "set", "output", output, quiet=True)

    # What the job should contain.
    chunks = read_json(os.path.join(job.temp, "chunks.json")) if resume else None
    if isinstance(chunks, list) and chunks:
        desired = desired_from_chunks(job, chunks)
    elif args.scenes and os.path.exists(args.scenes):
        _, scenes = load_legacy_scenes(args.scenes)
        desired = desired_from_scenes(job, scenes)
    else:
        if resume and job.load()["condor"]["scenes"]:
            data = job.load()
            cuts = [(s["start_frame"], s["end_frame"]) for s in data["condor"]["scenes"]]
        else:
            cuts = detect_scenes(job)
            # detection filled the job's scene list with its own cuts
            job.run("scenes", "all", "delete", quiet=True, check=False)
        if args.scenes:
            write_legacy_scenes(args.scenes, cuts, cuts[-1][1] if cuts else 0)
        if args.sc_only:
            log(f"scene detection only: {len(cuts)} scenes written to {args.scenes}")
            return 0
        desired = desired_from_scenes(job, [{"start_frame": a, "end_frame": b} for a, b in cuts])

    if not desired:
        raise SystemExit("[av1an] no scenes to encode")

    if resume:
        sync_job(job, desired)
    else:
        add_scenes(job, desired, 0)
    write_chunks_json(job, desired)

    if job.auto_workers:
        saved = job.load()["condor"]["sequence_config"]["parallel_encoder"].get("workers")
        if saved:
            log(f"using the worker count av1an benchmarked for this job: {saved}")
        else:
            log("benchmarking the worker count for these encoder settings...")
            code = job.run("benchmark", "--temp", job.condor_temp, check=False, progress=True)
            saved = job.load()["condor"]["sequence_config"]["parallel_encoder"].get("workers")
            if code != 0 or not saved:
                log("worker benchmark failed; falling back to 1 worker")
                job.run("encode", "set", "workers", "1", quiet=True, check=False)
                saved = None
            else:
                log(f"av1an selected {saved} workers")
        if saved:
            report_workers(saved)

    # done.json is written after the encode, never polled during it: av1an saves
    # condor.json by renaming a new copy over it, and on Windows that rename fails
    # ("Scene persistence: Failed to save config file: Access is denied") while
    # any other process has the file open, whatever its sharing flags. Only
    # AfterZone reads done.json, and it runs after the encode.
    try:
        code = job.run("encode", "--temp", job.condor_temp, check=False, progress=True)
    finally:
        write_done_json(job)
    if code != 0:
        log(f"encode failed (exit {code})")
        return code

    code = job.run("concatenate", "--temp", job.condor_temp, check=False, progress=True)
    if code != 0:
        log(f"concatenation failed (exit {code})")
    return code


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
