"""Which scene detection script the workflows run.

settings.txt decides, at the very bottom:
    Progressive-Scene-Detection=False   Scxvid-Scene-Detection.py (default)
    Progressive-Scene-Detection=True    Progressive-Scene-Detection.py

Both scripts take the same -i / -o / --temp arguments and write the same scenes
JSON, so callers only need to know which one to launch. Used by dispatch.py,
av1an-dispatch.py, condor-dispatch.py and workercount.py.
"""

import os

SCXVID = "scxvid"
PROGRESSIVE = "progressive"

SCRIPTS = {
    SCXVID: "Scxvid-Scene-Detection.py",
    PROGRESSIVE: "Progressive-Scene-Detection.py",
}

SETTING_KEY = "progressive-scene-detection"

# Sidecar next to a scenes JSON recording which method wrote it.
METHOD_MARKER_SUFFIX = ".scene-method.txt"

_TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))


def read_method(settings_path=None):
    """The method settings.txt selects. A missing file or key means Scxvid."""
    path = settings_path or os.path.join(os.path.dirname(_TOOLS_DIR), "settings.txt")
    value = ""
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if line.startswith(("#", ";", "[")) or "=" not in line:
                    continue
                key, _, raw = line.partition("=")
                if key.strip().lower() == SETTING_KEY:
                    value = raw.strip().lower()
    except OSError:
        pass
    return PROGRESSIVE if value in ("true", "1", "yes", "on") else SCXVID


def script_path(method):
    return os.path.join(_TOOLS_DIR, SCRIPTS[method])


def write_marker(scenes_json_path, method):
    """Record which method wrote this scenes JSON. Failure is not fatal."""
    try:
        with open(f"{scenes_json_path}{METHOD_MARKER_SUFFIX}", "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write(f"{method}\n")
    except OSError:
        pass


def reuse_notice(scenes_json_path, method):
    """Message for when existing scenes came from the other method, else None.

    Such scenes are kept, not redone: an interrupted encode is resumed from
    them, and a new scene list would make Condor throw its finished scenes away.
    """
    try:
        with open(f"{scenes_json_path}{METHOD_MARKER_SUFFIX}", "r",
                  encoding="utf-8", errors="replace") as handle:
            recorded = handle.read().strip().lower()
    except OSError:
        recorded = PROGRESSIVE  # written before the Scxvid method existed
    if recorded == method:
        return None
    return (f"These scenes were made by {SCRIPTS.get(recorded, recorded)}, not the method now "
            f"selected in settings.txt. Keeping them so an unfinished encode can resume; "
            f"delete temp\\{os.path.basename(scenes_json_path)} to detect scenes again.")
