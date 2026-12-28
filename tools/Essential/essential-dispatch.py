"""Runs Trix's Auto-Boost-Essential.py on every video in video-input.

Auto-Boost-Essential.py is shipped exactly as Trix publishes it and must not be
edited. Everything this package needs around it lives here instead: the script
and the chosen encoder are copied to video-input for the run, the settings are
handed over as arguments, and the finished .ivf is tagged, muxed and moved to
video-output.
"""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import time

ESSENTIAL_DIR = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.dirname(ESSENTIAL_DIR)
ROOT_DIR = os.path.dirname(TOOLS_DIR)
INPUT_DIR = os.path.join(ROOT_DIR, "video-input")
OUTPUT_DIR = os.path.join(ROOT_DIR, "video-output")
TEMP_DIR = os.path.join(ROOT_DIR, "temp")

SCRIPT_NAME = "Auto-Boost-Essential.py"
ENCODER_NAME = "SvtAv1EncApp.exe"
EXTENSIONS = ("*.mkv", "*.mp4", "*.m2ts")
FORKS = ("essential", "tritium")

# SVT-AV1-Essential's --speed names. They override --preset, so a preset with a
# name is passed by name on that fork. Tritium has presets only.
SPEED_NAMES = {"2": "slower", "4": "slow", "5": "medium", "6": "fast", "8": "faster"}

sys.path.insert(0, TOOLS_DIR)


def load_tool(filename, module_name):
    """Import a tools\\ script whose name has a hyphen in it."""
    spec = importlib.util.spec_from_file_location(module_name, os.path.join(TOOLS_DIR, filename))
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


ad = load_tool("av1an-dispatch.py", "av1an_dispatch")
tagger = load_tool("av1an-tag.py", "av1an_tag")
tagger.TOOLS_DIR = TOOLS_DIR


def parse_args(argv):
    """Returns (options, extra). Unknown arguments go to Trix's script as they are."""
    options = {"--fork": "essential", "--arch": "x86-64-v3", "--crf": "30",
               "--final-speed": "4", "--fast-params": "", "--final-params": ""}
    extra = []
    i = 0
    while i < len(argv):
        if argv[i] in options and i + 1 < len(argv):
            options[argv[i]] = argv[i + 1].strip()
            i += 2
        else:
            extra.append(argv[i])
            i += 1
    return options, extra


def has_option(params, name):
    return name in params.split()


def speed_arguments(fork, final_speed, final_params):
    """(arguments, final params) that set the preset of the final pass."""
    if has_option(final_params, "--preset"):
        return [], final_params
    preset = {name: number for number, name in SPEED_NAMES.items()}.get(final_speed.lower(), final_speed)
    if not re.fullmatch(r"-?\d+", preset):
        print(f"{ad.RED}[Dispatch] ERROR: FINAL_SPEED '{final_speed}' is not a preset number.{ad.RESET}")
        sys.exit(1)
    if fork == "essential" and preset in SPEED_NAMES:
        return ["--final-speed", SPEED_NAMES[preset]], final_params
    return [], f"--preset {preset} {final_params}".strip()


def color_flags(input_path):
    """SDR colour settings for the encoder, from MediaInfo."""
    metadata = ad.detect_color_metadata(
        input_path, os.path.join(TOOLS_DIR, "MediaInfo_CLI", "MediaInfo.exe")) or {}
    if metadata.get("is_hdr"):
        print(f"{ad.RED}[Dispatch] WARNING: this is an HDR source. Auto-Boost-Essential is for SDR encoding only,{ad.RESET}")
        print(f"{ad.RED}[Dispatch] so the colors of the result may be wrong. Use one of bat-builder's other methods.{ad.RESET}")
        return ""
    if metadata.get("is_bt601"):
        return " --color-primaries 6 --transfer-characteristics 6 --matrix-coefficients 6"
    if metadata.get("is_bt709") or metadata.get("is_undefined"):
        return " --color-primaries 1 --transfer-characteristics 1 --matrix-coefficients 1"
    return ""


def tag_text(final_speed, crf, final_params):
    script = tagger.read_text_file(os.path.join(ESSENTIAL_DIR, SCRIPT_NAME))
    version = re.search(r'ver_str\s*=\s*"([^"]+)"', script)
    preset = "" if has_option(final_params, "--preset") else f"--preset {final_speed} "
    quality = "" if has_option(final_params, "--crf") else f"--crf {crf}(variable) "
    return (f"Auto-Boost-Av1an {tagger.get_script_version()} "
            f"Auto-Boost-Essential {version.group(1) if version else ''} "
            f"{tagger.get_svt_av1_version()} settings: \"{preset}{quality}{final_params}\"")


def finish(stem, ivf_path, tag):
    """Tag and mux the finished .ivf, then move it to video-output."""
    wrapped = os.path.join(TEMP_DIR, f"{stem}-av1.mkv")
    muxed = os.path.join(TEMP_DIR, f"{stem}-output.mkv")
    mkvmerge = os.path.join(TOOLS_DIR, "MKVToolNix", "mkvmerge.exe")
    # mkvmerge exits with 1 for warnings, 2 for errors.
    if subprocess.run([mkvmerge, "-q", "-o", wrapped, ivf_path]).returncode > 1:
        raise RuntimeError("mkvmerge could not read the encoded video")
    print("[Dispatch] Applying Tags...")
    tagger.apply_tag_to_file(wrapped, tag)
    print("[Dispatch] Muxing...")
    subprocess.check_call([sys.executable, os.path.join(TOOLS_DIR, "av1an-mux.py"), stem], cwd=TEMP_DIR)
    if not os.path.exists(muxed):
        raise RuntimeError("muxing did not produce an output file")
    destination = os.path.join(OUTPUT_DIR, f"{stem}-output.mkv")
    shutil.move(muxed, destination)
    os.remove(ivf_path)
    print(f"[Dispatch] Output ready: {destination}")


def encode(input_path, options, extra):
    filename = os.path.basename(input_path)
    stem = os.path.splitext(filename)[0]
    fork = options["--fork"].lower()
    fast_params = options["--fast-params"]
    final_params = options["--final-params"]
    tag = tag_text(options["--final-speed"], options["--crf"], final_params)

    speed_args, final_params = speed_arguments(fork, options["--final-speed"], final_params)
    colors = color_flags(input_path)
    passes = []
    for params in (fast_params, final_params):
        # Always give a CRF: without one the script passes --quality, which
        # only SVT-AV1-Essential understands.
        if not has_option(params, "--crf"):
            params = f"--crf {options['--crf']} {params}".strip()
        passes.append(params + colors)

    work_dir = os.path.join(TEMP_DIR, f"{stem}-essential")
    ivf_path = os.path.join(INPUT_DIR, f"{stem}.ivf")
    # essential-runner.py starts the script unchanged and prints the fast pass
    # size once stage 1 is done.
    command = [sys.executable, os.path.join(ESSENTIAL_DIR, "essential-runner.py"),
               os.path.join(work_dir, f"{stem}_fastpass.ivf"),
               os.path.join(INPUT_DIR, SCRIPT_NAME), "-i", filename,
               "--temp", work_dir, "--fast-params", passes[0], "--final-params", passes[1],
               *speed_args, *extra]
    started_at = time.monotonic()
    with ad.keep.running():
        subprocess.check_call(command, cwd=INPUT_DIR)
    elapsed = time.monotonic() - started_at
    if not os.path.exists(ivf_path):
        raise RuntimeError("Auto-Boost-Essential did not produce a video")

    finish(stem, ivf_path, tag)
    shutil.rmtree(work_dir, ignore_errors=True)
    print(f"[Dispatch] Encoding time (hh:mm:ss): {ad.format_elapsed_hhmmss(elapsed)}")


def main():
    options, extra = parse_args(sys.argv[1:])
    fork = options["--fork"].lower()
    if fork not in FORKS:
        print(f"{ad.RED}[Dispatch] ERROR: fork '{fork}' is not supported here. Use essential or tritium.{ad.RESET}")
        sys.exit(1)
    options["--fast-params"], options["--final-params"] = ad.strip_lp_for_mc_denoise(
        fork, options["--fast-params"], options["--final-params"])

    for folder in (INPUT_DIR, OUTPUT_DIR, TEMP_DIR):
        os.makedirs(folder, exist_ok=True)
    ad.sanitize_input_filenames(INPUT_DIR, EXTENSIONS)
    queue = ad.gather_input_files(INPUT_DIR, EXTENSIONS)
    if not queue:
        print(f"[Dispatch] No video files found in {INPUT_DIR}")
        return
    ad.warn_and_pause_if_paths_too_long(queue, OUTPUT_DIR, TEMP_DIR)

    if not ad.setup_svt_av1_fork(TOOLS_DIR, fork, arch=options["--arch"], verbose=True):
        print(f"{ad.RED}[Dispatch] ERROR: could not set up the {fork} encoder.{ad.RESET}")
        sys.exit(1)

    settings = ad.load_script_settings(os.path.join(ROOT_DIR, "settings.txt"))

    def notify(title, message):
        ad.send_ntfy_notification(settings, ROOT_DIR, TOOLS_DIR, title, message)

    copies = [os.path.join(INPUT_DIR, name) for name in (SCRIPT_NAME, ENCODER_NAME)]
    known_files = set(queue)
    started_at = time.monotonic()
    try:
        shutil.copy2(os.path.join(ESSENTIAL_DIR, SCRIPT_NAME), copies[0])
        shutil.copy2(os.path.join(TOOLS_DIR, "av1an", ENCODER_NAME), copies[1])
        while queue:
            input_path = queue.pop(0)
            filename = os.path.basename(input_path)
            print("\n" + "=" * 80)
            print(f"Processing: {filename}  (Auto-Boost-Essential, {ad.svt_fork_display_name(fork)})")
            print("=" * 80, flush=True)
            if os.path.exists(os.path.join(OUTPUT_DIR, f"{os.path.splitext(filename)[0]}-output.mkv")):
                print("[Dispatch] Output file already exists, skipping.")
                continue
            try:
                encode(input_path, options, extra)
            except Exception as e:
                print(f"{ad.RED}[Dispatch] Encoding failed for {filename}: {e}{ad.RESET}")
                notify("Auto-Boost encode failed", "An encode failed.")
            queue.extend(ad.scan_for_new_input_files(INPUT_DIR, EXTENSIONS, known_files))
    except KeyboardInterrupt:
        print("\n[Dispatch] Interrupted.")
        sys.exit(1)
    finally:
        for path in copies:
            try:
                os.remove(path)
            except OSError:
                pass

    notify("Auto-Boost encode complete", "All queued encodes are complete.")
    print(f"\n[Dispatch] Batch complete. Total time (hh:mm:ss): "
          f"{ad.format_elapsed_hhmmss(time.monotonic() - started_at)}")


if __name__ == "__main__":
    main()
