"""bat-builder.py's Auto-Boost-Essential option: the questions and the .bat.

Ported from the Auto-Boost-Essential-portable batch builder, with the encoder
fork added as a question. Loaded by tools\\bat-builder.py, which passes itself in
as `ui` so the saved CPU build, colours and screen clearing are shared.
"""
import os

TOTAL_STEPS = 7

# Same values as the other modes in bat-builder.py.
MC_DENOISE_FLAGS = " --mc-denoise 1 --mc-denoise-tr 2 --mc-denoise-thsad 200"


def page(title, step=None):
    print("\n--------------------------------------------------------")
    print(f"STEP {step} OF {TOTAL_STEPS}: {title}" if step else title)
    print("--------------------------------------------------------")


def format_number(value):
    # Keep whole numbers whole so filenames and encoder params stay clean.
    return str(int(value)) if float(value).is_integer() else str(value)


def prompt_number(prompt_text, default, minimum, maximum, integer_only=False):
    """Ask for a number until a valid one is given. Any value in range is accepted."""
    while True:
        raw = input(prompt_text).strip()
        if not raw:
            return format_number(default)
        try:
            value = int(raw) if integer_only else float(raw)
        except ValueError:
            kind = "whole number" if integer_only else "number"
            print(f"  '{raw}' is not a {kind}. Enter a value between {minimum} and {maximum}, "
                  f"or press Enter for {default}.")
            continue
        if not minimum <= value <= maximum:
            print(f"  {raw} is outside the allowed range. Enter a value between "
                  f"{minimum} and {maximum}.")
            continue
        return format_number(value)


def ask_fork(ui):
    page("Choose an Encoder (Fork)", 1)
    print(f"{ui.BLUE}Auto-Boost-Essential is for SDR encoding only. For HDR sources,")
    print(f"use one of the other encoding methods instead.{ui.RESET}\n")
    print("  1: essential   -- Trix's own fork, which this script was made for.")
    print("                    A well-rounded profile that works great on")
    print("                    both animated and real-world footage.\n")
    print("  2: tritium     -- Best for: Anime or Live Action")
    print("                    Merges -HDR plus -Essential's scene detection")
    print("                    and auto-tiling, with built-in denoising.")
    print("                    The merger of forks. Made for tweakers.\n")
    print("  NOTE: The encoder reads your video directly, so the crop, denoise and")
    print("  other filters in settings.txt are not used in this mode.\n")
    fork = "tritium" if input("Select [1/2] (Press Enter for 1): ").strip() == "2" else "essential"

    page("CPU Build")
    print("The encoder comes in a few versions, each built for a different")
    print("type of processor. They all produce the same video - a matching")
    print("build just encodes it faster.")
    print("")
    print("Picking one your processor cannot run makes the encode stop with")
    print("an error rather than harm anything, so a faster build is worth a")
    print("try. If it will not start, build the bat again and take option 2,")
    print("which works on every modern computer.\n")
    print("  1: znver2    -- Try this one first. It is faster on AMD Ryzen")
    print("                  3000 series and newer, and it runs on Intel")
    print("                  processors too, so Intel users should give it")
    print("                  a go before settling for x86-64-v3.\n")
    print("  2: x86-64-v3 -- Works on any Intel or AMD processor from")
    print("                  roughly 2015 onwards. The safe choice, and")
    print("                  what to use if option 1 or 3 will not run.\n")
    print("  3: AVX-512   -- Fastest, but only on processors that support")
    print("                  AVX-512. That means recent AMD Ryzen (5000")
    print("                  and newer) or certain Intel chips. Only pick")
    print("                  this if you have checked that yours does.\n")
    saved_arch = ui.read_saved_arch()
    default_choice = ui.CHOICE_BY_ARCH.get(saved_arch, "1")
    if saved_arch:
        print(f"Last time you chose {saved_arch} (option {default_choice}).\n")
    choice = input(f"Select [1/2/3] (Press Enter for {default_choice}): ").strip()
    arch = ui.ARCH_BY_CHOICE.get(choice, ui.ARCH_BY_CHOICE[default_choice])
    ui.save_arch(arch)
    return fork, arch


def ask_crf():
    page("Choose a Quality Level (CRF)", 2)
    print("CRF controls the balance between file size and visual quality.")
    print("Lower numbers = higher quality + larger file size.")
    print("Higher numbers = lower quality + smaller file size.\n")
    print("  Recommended starting points:")
    print("    20 -- Very high quality, large files")
    print("    25 -- Good quality, medium files")
    print("    30 -- Lower quality, small files\n")
    print("If you are unsure, start with 30 and adjust from there.")
    print("Any value from 1 to 63 is accepted, not just the ones listed above.")
    print("You can always re-run this tool to generate a new script.\n")
    return prompt_number("Enter a CRF value [1-63] (Press Enter to use the default of 30): ", 30, 1, 63)


def ask_fidelity():
    page("Fidelity / Detail Preservation (essential fork)", 3)
    print("This setting controls how aggressively the encoder preserves")
    print("fine detail vs. smoothing things out to save space.\n")
    print("  0 -- Default. Balanced. Good for most content. Start here.")
    print("  1 -- Slightly more detail preserved.")
    print("  2 -- Noticeably more detail (may increase file size a bit).")
    print("  3 -- High fidelity. Good for very detailed scenes.")
    print("  4 -- Maximum fidelity. Can significantly increase file size.")
    print("       Mimics SVT-AV1-HDR's tune grain for absolute grain")
    print("       retention with no regard to distortion at all.\n")
    print("Tip: Start at 0. If textures or fine lines look soft or blurry,")
    print("try bumping this up by 1 and compare.\n")
    return prompt_number("Select a fidelity level [0-4] (Press Enter for 0): ", 0, 0, 4, integer_only=True)


def ask_mc_denoise():
    page("Motion-Compensated Denoise (tritium fork)", 3)
    print("The encoder can denoise the video itself, comparing each frame")
    print("with its neighbours so that real detail is kept while noise is")
    print("removed.\n")
    print("  1: Off (default)")
    print("     Keep the video as it is. The safe choice if unsure.\n")
    print("  2: On")
    print("     Remove noise during the final encode. Try it for noisy or")
    print("     grainy videos.\n")
    return input("Select [1/2] (Press Enter for 1, off): ").strip() == "2"


def ask_preset():
    page("Encoding Speed (Preset)", 4)
    print("Controls how hard the encoder works to compress your video.")
    print("Slower presets: better quality per MB, longer encode times.")
    print("Faster presets: quicker encodes, larger files or slightly lower")
    print("quality. Actual gains vary by source video.\n")
    print("  Recommended presets for this fork:")
    print("  0 -- Slowest. Maximum effort. Great if you can wait.")
    print("  1 -- Possible slight improvement over preset 2,")
    print("       at the cost of extra encode time.")
    print("  2 -- Very high effort. Still slow, but a good choice")
    print("       for encodes you care about.")
    print("  3 -- Not useful at this time.")
    print("  4 -- DEFAULT. Fastest recommended preset. A solid")
    print("       balance of speed and efficiency. Use this if you")
    print("       have a slower CPU or need results sooner.\n")
    print("  WARNING: Presets faster than 4 are not recommended.")
    print("  They skip many of the tools designed to preserve")
    print("  quality while staying efficient, so output quality")
    print("  will suffer.\n")
    return prompt_number("Enter a preset speed [0-13] (Press Enter for the recommended default of 4): ",
                         4, 0, 13, integer_only=True)


def ask_luminance_bias():
    page("Dark Scene Quality Boost", 5)
    print("By default, AV1 treats dark/low-light scenes as less important")
    print("and gives them less detail. This can cause banding or")
    print("blocking or detail loss in shadows and night scenes.")
    print("--luminance-qp-bias counteracts that by boosting quality in")
    print("those darker frames. How strong do you want that boost?\n")
    print("  10 -- Light: a gentle correction, minimal impact on file size, start here")
    print("  30 -- Balanced: solid improvement for most videos")
    print("  50 -- Higher detail: more significant boosting for dark scenes, higher impact on file size\n")
    print("Any value from 0 to 100 is accepted, not just the ones listed above.\n")
    return prompt_number("Enter luminance QP bias [0-100] (Press Enter for 10): ", 10, 0, 100, integer_only=True)


def ask_grain():
    """Returns (encoder flag, filename part)."""
    page("Grain Synthesis", 6)
    print("AV1 grain synthesis adds a layer of grain to the video as it")
    print("plays. This hides banding (the visible stripes that can appear")
    print("in skies and dark scenes) and gives the encode a more natural")
    print("look that more closely matches the source video.\n")
    print("  1: Photon noise (default)")
    print("     Adds the same light grain to every video. Use it for")
    print("     clean or lightly grainy sources; choose 2 or 3 if your")
    print("     source is visibly grainy.\n")
    print("  2: Auto film grain -- for videos with visible grain.")
    print("     The encoder measures how grainy your video is and adds")
    print("     a matching amount of grain.\n")
    print("  3: Manual film grain -- a fixed amount of grain.")
    print("     Same idea as 2, but you pick the strength yourself")
    print("     instead. Use it if 2 looks too strong or too weak.\n")
    choice = input("Select [1/2/3] (Press Enter for 1, photon noise): ").strip()
    if choice == "2":
        return "--film-grain -1", "afg"
    if choice == "3":
        print("\nFilm grain strength: 1 = very light, 8-12 = typical film, 50 = maximum.")
        strength = prompt_number("Enter film grain strength [1-50] (Press Enter for 6): ",
                                 6, 1, 50, integer_only=True)
        return f"--film-grain {strength}", f"fg{strength}"
    print("\nPhoton noise strength: a minimum of 200 is suggested to mitigate banding.")
    strength = prompt_number("Enter photon noise strength [1-1000] (Press Enter for 200): ",
                             200, 1, 1000, integer_only=True)
    return f"--photon-noise {strength}", f"pn{strength}"


def ask_is_anime():
    page("Content Type", 7)
    print("What type of content are you encoding?\n")
    print("  1: Anime")
    print("  2: Live action\n")
    return input("Select [1/2] (Press Enter for 1, Anime): ").strip() != "2"


def shared_params(fork, fidelity, is_anime, luminance_bias):
    """The encoder settings both passes use. The CRF is a line of its own."""
    parts = []
    if fork == "essential":
        parts.append("--enable-dlf 2")
    if is_anime:
        parts.append("--enable-alt-cdef 1")
    if fork == "essential" and fidelity != "0":
        parts.append(f"--distortion-bias-preset {fidelity}")
    parts.append(f"--luminance-qp-bias {luminance_bias}")
    return " ".join(parts)


def batch_script(fork, arch, crf, preset, fast_params, final_params):
    return f"""@echo off
:: Notepad++ is suggested for editing this file.
:: This batch file runs Trix's Auto-Boost-Essential script. SDR encoding only.
set "FAST_PARAMS={fast_params}"
set "FINAL_PARAMS={final_params}"
:: FAST_PARAMS and FINAL_PARAMS must match, except for grain and --mc-denoise.
:: Only use those in FINAL_PARAMS, adding them to FAST_PARAMS will break metrics.
set "FINAL_SPEED={preset}"
:: FINAL_SPEED is the preset of the final encode. Do not add --preset to the params.
set "CRF={crf}"
:: CRF is used for both passes. Do not add --crf to the params.
set "fork={fork}"
:: forks: essential, tritium
set "ARCH={arch}"
:: ARCH picks the CPU build of the encoder: x86-64-v3 (any modern CPU),
:: znver2 (AMD Ryzen 3000+), avx512 (only CPUs with AVX-512).

setlocal enableextensions disabledelayedexpansion

:: Set the current working directory
cd /d "%~dp0"

del tools\\bat*.txt
move *.mkv video-input
move *.mp4 video-input
move *.m2ts video-input
cls

:: --- STEP 1: DISPATCH ---
"VapourSynth\\python.exe" "tools\\Essential\\essential-dispatch.py" --fork %fork% --arch %ARCH% --crf %CRF% --final-speed %FINAL_SPEED% --fast-params "%FAST_PARAMS%" --final-params "%FINAL_PARAMS%"

echo.
echo All tasks finished.
echo Ctrl+C to keep temp files and exit.
echo Or, to cleanup temp files:
pause

:: --- STEP 2: CLEANUP ---
echo Cleaning up temporary files and folders...
"VapourSynth\\python.exe" "tools\\cleanup.py"
"""


def build_batch_file(ui, root_dir):
    ui.clear_screen()
    print("================================================")
    print("       Auto-Boost-Essential Batch Builder")
    print("================================================")

    fork, arch = ask_fork(ui)
    crf = ask_crf()
    fidelity, mc_denoise = "0", False
    if fork == "essential":
        fidelity = ask_fidelity()
    else:
        mc_denoise = ask_mc_denoise()
    preset = ask_preset()
    luminance_bias = ask_luminance_bias()
    grain_param, grain_slug = ask_grain()
    is_anime = ask_is_anime()

    fast_params = shared_params(fork, fidelity, is_anime, luminance_bias)
    if fork == "tritium" and grain_slug == "afg":
        # Added quietly with Tritium's auto film grain; not shown in the menus.
        grain_param += " --fgs-seed -1"
    final_params = f"{fast_params} {grain_param}{MC_DENOISE_FLAGS if mc_denoise else ''}"

    detail = f"-d{fidelity}" if fork == "essential" else ("-mcd" if mc_denoise else "")
    content = "anime" if is_anime else "liveaction"
    filename = f"batbuilder-abe-{fork}{detail}-{content}-crf{crf}-p{preset}-{grain_slug}.bat"
    with open(os.path.join(root_dir, filename), "w", newline="\r\n") as f:
        f.write(batch_script(fork, arch, crf, preset, fast_params, final_params))

    print("\n-------------------------------------------------------------------------------")
    print("Success! Your batch script has been generated:")
    print(f"File: {filename}")
    print("-------------------------------------------------------------------------------")
    print("Drop your video files into the 'video-input' folder, then double-click")
    print("the .bat file to start encoding. Encoded files will appear in 'video-output'.")
    print("Reminder: Auto-Boost-Essential is for SDR videos only.")
    print("")
    print("Want to tweak the settings manually? Open the .bat file in Notepad++.")
    print("-------------------------------------------------------------------------------")
    os.system("pause")
