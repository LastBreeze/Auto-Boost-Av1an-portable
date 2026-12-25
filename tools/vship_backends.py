"""Where each vship / FFVship GPU build lives, and how to install one.

The NVIDIA and AMD vs-hip builds are single DLLs in tools\\vs-hip
(libvship_NVIDIA.dll, libvship_AMD.dll) next to the FFVship_nvidia /
FFVship_amd folders in tools\\FFVship.

The Vulkan build is tools\\vs-hip\\turbo-vship v5.1.2-turbo.1, a folder holding
FFVship.exe, libvship.dll, ffms2.dll and libvship.lib that belong together.
Nothing may ever be written into that folder. Whenever the Vulkan libvship has
to be copied somewhere else (the VapourSynth plugin folder, tools\\av1an),
EVERY file in the folder is copied with it, overwriting what is there,
ffms2.dll included.
"""

import os
import random
import shutil
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
VS_HIP_DIR = TOOLS_DIR / "vs-hip"
FFVSHIP_DIR = TOOLS_DIR / "FFVship"

TURBO_VSHIP_DIR_NAME = "turbo-vship v5.1.2-turbo.1"
TURBO_VSHIP_DIR = VS_HIP_DIR / TURBO_VSHIP_DIR_NAME

GPU_VARIANTS = ("nvidia", "amd", "vulkan")

# variant -> vs-hip (VapourSynth plugin) DLL source
VSHIP_DLL_SOURCES = {
    "nvidia": VS_HIP_DIR / "libvship_NVIDIA.dll",
    "amd": VS_HIP_DIR / "libvship_AMD.dll",
    "vulkan": TURBO_VSHIP_DIR / "libvship.dll",
}

# variant -> FFVship executable. Each runs in place from its own folder.
FFVSHIP_EXES = {
    "nvidia": FFVSHIP_DIR / "FFVship_nvidia" / "FFVship.exe",
    "amd": FFVSHIP_DIR / "FFVship_amd" / "FFVship.exe",
    "vulkan": TURBO_VSHIP_DIR / "FFVship.exe",
}

# Folders whose WHOLE contents travel with their libvship.dll when it is copied.
BUNDLED_VARIANTS = {"vulkan": TURBO_VSHIP_DIR}


def normalize_variant(variant, default="nvidia"):
    v = (variant or "").strip().lower()
    return v if v in GPU_VARIANTS else default


def vship_dll_source(variant):
    return VSHIP_DLL_SOURCES[normalize_variant(variant)]


def vship_dll_name(variant):
    """File name the variant's DLL has once installed into a plugin folder."""
    return vship_dll_source(variant).name


def ffvship_exe(variant):
    return FFVSHIP_EXES[normalize_variant(variant)]


def _replace_file(src, dst):
    """Copy src over dst. A dst Windows has locked (a DLL loaded by this or
    another process) is renamed aside first, which Windows allows; the new file
    then takes effect the next time it is loaded."""
    try:
        shutil.copy2(src, dst)
        return
    except PermissionError:
        if not dst.exists():
            raise
    trash = dst.with_name(f"{dst.stem}.trash_{random.randint(1000, 9999)}")
    os.replace(dst, trash)
    shutil.copy2(src, dst)


def install_vship(variant, dest_dir, dest_name=None):
    """Copy the variant's libvship into dest_dir and return the installed path.

    Bundled variants (Vulkan / turbo-vship) copy every file of their folder
    into dest_dir, overwriting existing files; dest_name, if given, renames
    only the libvship DLL (tools\\av1an wants it as libvship.dll, which the
    turbo build already is). Raises FileNotFoundError when the source is
    missing and OSError when a copy fails.
    """
    variant = normalize_variant(variant)
    src_dll = vship_dll_source(variant)
    if not src_dll.exists():
        raise FileNotFoundError(str(src_dll))
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dst_dll = dest_dir / (dest_name or src_dll.name)

    bundle = BUNDLED_VARIANTS.get(variant)
    if bundle is not None:
        for item in sorted(bundle.iterdir()):
            if item.is_dir():
                shutil.copytree(item, dest_dir / item.name, dirs_exist_ok=True)
            elif item == src_dll:
                _replace_file(item, dst_dll)
            else:
                _replace_file(item, dest_dir / item.name)
    else:
        _replace_file(src_dll, dst_dll)
    return dst_dll
