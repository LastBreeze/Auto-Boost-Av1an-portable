#!/usr/bin/env python3
"""Generate an AV1 photon noise grain table (filmgrn1 format).

Noise model and transfer-function handling ported from
Source/Lib/Codec/photon_noise.c in SVT-AV1-Essential / 5fish's SVT-AV1,
which derives from libaom's examples/photon_noise_table.c.

Copyright(c) 2019 Intel Corporation

This source code is subject to the terms of the BSD 2 Clause License and
the Alliance for Open Media Patent License 1.0. If the BSD 2 Clause License
was not distributed with this source code in the LICENSE file, you can
obtain it at https://www.aomedia.org/license/software-license. If the
Alliance for Open Media Patent License 1.0 was not distributed with this
source code in the PATENTS file, you can obtain it at
https://www.aomedia.org/license/patent-license.
"""

import argparse
import math
import sys

# --------------------------------------------------------------------------
# C semantics that Python does not share by default.
# --------------------------------------------------------------------------


def c_round(x):
    """C round(): half away from zero. Python's round() is banker's rounding."""
    return math.floor(x + 0.5) if x >= 0 else math.ceil(x - 0.5)


# --------------------------------------------------------------------------
# Transfer functions
# --------------------------------------------------------------------------

_PQ_M1 = 2610.0 / 16384
_PQ_M2 = 128 * 2523.0 / 4096
_PQ_C1 = 3424.0 / 4096
_PQ_C2 = 32 * 2413.0 / 4096
_PQ_C3 = 32 * 2392.0 / 4096

_HLG_A = 0.17883277
_HLG_B = 0.28466892
_HLG_C = 0.55991073


def _gamma22_to_linear(g):
    return math.pow(g, 2.2)


def _gamma22_from_linear(l):
    return math.pow(l, 1.0 / 2.2)


def _gamma28_to_linear(g):
    return math.pow(g, 2.8)


def _gamma28_from_linear(l):
    return math.pow(l, 1.0 / 2.8)


def _srgb_to_linear(s):
    return s / 12.92 if s <= 0.04045 else math.pow((s + 0.055) / 1.055, 2.4)


def _srgb_from_linear(l):
    return 12.92 * l if l <= 0.0031308 else 1.055 * math.pow(l, 1.0 / 2.4) - 0.055


def _pq_to_linear(pq):
    p = math.pow(pq, 1.0 / _PQ_M2)
    return math.pow(max(0.0, p - _PQ_C1) / (_PQ_C2 - _PQ_C3 * p), 1.0 / _PQ_M1)


def _pq_from_linear(l):
    lm = math.pow(l, _PQ_M1)
    return math.pow((_PQ_C1 + _PQ_C2 * lm) / (1.0 + _PQ_C3 * lm), _PQ_M2)


def _hlg_to_linear(hlg):
    linear = (
        hlg * hlg / 3.0
        if hlg <= 0.5
        else (math.exp((hlg - _HLG_C) / _HLG_A) + _HLG_B) / 12.0
    )
    return math.pow(linear, 1.2)


def _hlg_from_linear(l):
    l = math.pow(l, 1.0 / 1.2)
    return (
        math.sqrt(3.0 * l)
        if l <= 1.0 / 12.0
        else _HLG_A * math.log(12.0 * l - _HLG_B) + _HLG_C
    )


def _bt601_from_linear(L):
    return 4.5 * L if L < 0.018 else 1.099 * math.pow(L, 0.45) - 0.099


def _bt601_to_linear(E):
    return E / 4.5 if E < 0.08145 else math.pow((E + 0.099) / 1.099, 1.0 / 0.45)


def _smpte240m_to_linear(x):
    return math.pow(x, 2.222)


def _smpte240m_from_linear(x):
    return math.pow(x, 1.0 / 2.222)


def _log100_to_linear(x):
    return math.pow(10.0, x * math.log10(101.0)) - 1.0


def _log100_from_linear(y):
    return math.log10(y + 1.0) / math.log10(101.0)


_LOG100_SQRT10_MAX = math.log10(100.0 * 3.1622776601683795 + 1.0)


def _log100_sqrt10_to_linear(x):
    return math.pow(10.0, x * _LOG100_SQRT10_MAX) - 1.0


def _log100_sqrt10_from_linear(y):
    return math.log10(y + 1.0) / _LOG100_SQRT10_MAX


def _iec61966_to_linear(x):
    a, b = 0.1555, 0.2847
    return math.pow((x + a) / (1.0 + b), 2.6)


def _iec61966_from_linear(y):
    a, b = 0.1555, 0.2847
    return (math.pow(y, 1.0 / 2.6) * (1.0 + b)) - a


def _bt1361_to_linear(x):
    return x / 4.5 if x <= 0.08 else math.pow((x + 0.099) / 1.099, 2.2)


def _bt1361_from_linear(y):
    return y * 4.5 if y <= (0.08 / 4.5) else 1.099 * math.pow(y, 1.0 / 2.2) - 0.099


def _smpte428_to_linear(x):
    a, b, R = 0.002, 0.56, 95.0 / 1023.0
    return math.pow(10.0, (x - b) * R) - a


def _smpte428_from_linear(y):
    a, b, R = 0.002, 0.56, 95.0 / 1023.0
    return (math.log10(y + a) / R) + b


def _identity(x):
    return x


# CICP transfer characteristics -> (to_linear, from_linear, mid_tone)
_TRANSFER = {
    1: (_bt601_to_linear, _bt601_from_linear, 0.18),  # BT.709
    2: (_srgb_to_linear, _srgb_from_linear, 0.18),  # unspecified
    4: (_gamma22_to_linear, _gamma22_from_linear, 0.18),  # BT.470 M
    5: (_gamma28_to_linear, _gamma28_from_linear, 0.18),  # BT.470 B,G
    6: (_bt601_to_linear, _bt601_from_linear, 0.18),  # BT.601
    7: (_smpte240m_to_linear, _smpte240m_from_linear, 0.18),  # SMPTE 240M
    8: (_identity, _identity, 0.50),  # linear
    9: (_log100_to_linear, _log100_from_linear, 0.18),  # log100
    10: (_log100_sqrt10_to_linear, _log100_sqrt10_from_linear, 0.18),
    11: (_iec61966_to_linear, _iec61966_from_linear, 0.18),
    12: (_bt1361_to_linear, _bt1361_from_linear, 0.18),
    13: (_srgb_to_linear, _srgb_from_linear, 0.18),  # sRGB
    14: (_bt601_to_linear, _bt601_from_linear, 0.18),  # BT.2020 10-bit
    15: (_bt601_to_linear, _bt601_from_linear, 0.18),  # BT.2020 12-bit
    16: (_pq_to_linear, _pq_from_linear, 26.0 / 10000.0),  # PQ
    17: (_smpte428_to_linear, _smpte428_from_linear, 0.18),
    18: (_hlg_to_linear, _hlg_from_linear, 26.0 / 1000.0),  # HLG
}

TRANSFER_NAMES = {
    "bt709": 1,
    "unspecified": 2,
    "bt470m": 4,
    "bt470bg": 5,
    "bt601": 6,
    "smpte240": 7,
    "linear": 8,
    "log100": 9,
    "log100sqrt10": 10,
    "iec61966": 11,
    "bt1361": 12,
    "srgb": 13,
    "bt2020-10": 14,
    "bt2020-12": 15,
    "pq": 16,
    "smpte2084": 16,
    "smpte428": 17,
    "hlg": 18,
}


def find_transfer_function(tc):
    if tc not in _TRANSFER:
        print(
            f"warning: unimplemented transfer function {tc}, defaulting to sRGB",
            file=sys.stderr,
        )
        return (_srgb_to_linear, _srgb_from_linear, 0.18)
    return _TRANSFER[tc]


# --------------------------------------------------------------------------
# Noise model
# --------------------------------------------------------------------------

# Assumes a daylight-like spectrum.
_PHOTONS_PER_LX_S_PER_UM2 = 11260.0
# Order of magnitude for cameras in the 2010-2020 decade, taking the CFA into account.
_EFFECTIVE_QUANTUM_EFFICIENCY = 0.20
# Also reasonable values for current cameras.
_PHOTO_RESPONSE_NON_UNIFORMITY = 0.005
_INPUT_REFERRED_READ_NOISE = 1.5

NUM_Y_POINTS = 14
RAMP_OFFSET = 3


def generate_photon_noise(width, height, iso, transfer=1, full_range=False,
                          chroma=False, seed=0):
    """Return a dict of film grain parameters for the given capture settings."""
    to_linear, from_linear, mid_tone = find_transfer_function(transfer)

    # Focal plane exposure for a mid-tone (typically an 18% reflectance card), in lx.s
    mid_tone_exposure = 10.0 / iso
    # In microns. Assumes a 35mm sensor (36mm x 24mm).
    pixel_area_um2 = (36000.0 * 24000.0) / (width * height)

    mid_tone_electrons_per_pixel = (
        _EFFECTIVE_QUANTUM_EFFICIENCY
        * _PHOTONS_PER_LX_S_PER_UM2
        * mid_tone_exposure
        * pixel_area_um2
    )
    max_electrons_per_pixel = mid_tone_electrons_per_pixel / mid_tone

    max_value = 255 if full_range else 235
    min_value = 0 if full_range else 16
    rng = max_value - min_value

    min_edge = 0
    max_edge = NUM_Y_POINTS - 1
    points_y = []

    for i in range(NUM_Y_POINTS):
        x = (RAMP_OFFSET + (rng - 2 * RAMP_OFFSET) * ((i - 1) / (NUM_Y_POINTS - 3.0))) / rng

        # Clamping the extremes avoids brightening the darkest and darkening
        # the brightest luma values.
        if i == min_edge:
            x = 0.0
        elif i == max_edge:
            x = 1.0

        linear = to_linear(x)
        electrons_per_pixel = max_electrons_per_pixel * linear
        # Quadrature sum of the relevant noise sources, in electrons rms.
        noise_in_electrons = math.sqrt(
            _INPUT_REFERRED_READ_NOISE * _INPUT_REFERRED_READ_NOISE
            + electrons_per_pixel
            + (
                _PHOTO_RESPONSE_NON_UNIFORMITY
                * _PHOTO_RESPONSE_NON_UNIFORMITY
                * electrons_per_pixel
                * electrons_per_pixel
            )
        )
        linear_noise = noise_in_electrons / max_electrons_per_pixel
        linear_range_start = max(0.0, linear - 2.0 * linear_noise)
        linear_range_end = min(1.0, linear + 2.0 * linear_noise)
        tf_slope = (from_linear(linear_range_end) - from_linear(linear_range_start)) / (
            linear_range_end - linear_range_start
        )
        encoded_noise = linear_noise * tf_slope

        x = c_round(min_value + (rng * x))
        encoded_noise = min(float(rng), c_round(rng * 7.88 * encoded_noise))

        if i == min_edge or i == max_edge:
            points_y.append((int(x), 1 if encoded_noise >= 1 else 0))
        else:
            points_y.append((int(x), int(encoded_noise)))

    return {
        "apply_grain": 1,
        "random_seed": seed,
        "update_parameters": 1,
        "points_y": points_y,
        "points_cb": [],
        "points_cr": [],
        "scaling_shift": 8,
        "ar_coeff_lag": 0,
        "ar_coeff_shift": 6,
        "grain_scale_shift": 0,
        "chroma_scaling_from_luma": 1 if chroma else 0,
        "overlap_flag": 1,
        "cb_mult": 0, "cb_luma_mult": 0, "cb_offset": 0,
        "cr_mult": 0, "cr_luma_mult": 0, "cr_offset": 0,
        "clip_to_restricted_range": 0 if full_range else 1,
    }


def format_grain_table(fg, start_time=0, end_time=2147483647):
    """Serialise film grain parameters to the aom `filmgrn1` table format."""
    out = ["filmgrn1\n"]
    out.append(
        "E %d %d %d %d %d\n"
        % (start_time, end_time, fg["apply_grain"], fg["random_seed"],
           fg["update_parameters"])
    )
    out.append(
        "\tp %d %d %d %d %d %d %d %d %d %d %d %d\n"
        % (fg["ar_coeff_lag"], fg["ar_coeff_shift"], fg["grain_scale_shift"],
           fg["scaling_shift"], fg["chroma_scaling_from_luma"], fg["overlap_flag"],
           fg["cb_mult"], fg["cb_luma_mult"], fg["cb_offset"],
           fg["cr_mult"], fg["cr_luma_mult"], fg["cr_offset"])
    )

    out.append("\tsY %d " % len(fg["points_y"]))
    out.extend(" %d %d" % p for p in fg["points_y"])
    out.append("\n\tsCb %d" % len(fg["points_cb"]))
    out.extend(" %d %d" % p for p in fg["points_cb"])
    out.append("\n\tsCr %d" % len(fg["points_cr"]))
    out.extend(" %d %d" % p for p in fg["points_cr"])

    # ar_coeff_lag is 0 for photon noise, so n == 0 and the coeff lists are
    # empty -- but the section headers must still be present, and the parser
    # reads n values for cY and n+1 for cCb/cCr.
    n = 2 * fg["ar_coeff_lag"] * (fg["ar_coeff_lag"] + 1)
    out.append("\n\tcY" + " 0" * n)
    out.append("\n\tcCb" + " 0" * (n + 1))
    out.append("\n\tcCr" + " 0" * (n + 1))
    out.append("\n")
    return "".join(out)


def _transfer_arg(s):
    key = s.lower()
    if key in TRANSFER_NAMES:
        return TRANSFER_NAMES[key]
    try:
        return int(s)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "expected a CICP number or one of: " + ", ".join(sorted(TRANSFER_NAMES))
        )


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-w", "--width", type=int, required=True)
    ap.add_argument("-H", "--height", type=int, required=True)
    ap.add_argument("-i", "--iso", type=int, required=True,
                    help="ISO setting, 1-100000")
    ap.add_argument("-t", "--transfer", type=_transfer_arg, default=1,
                    help="CICP transfer characteristics number or name (default bt709)")
    ap.add_argument("-r", "--range", choices=("limited", "full"), default="limited")
    ap.add_argument("-c", "--chroma", action="store_true",
                    help="enable chroma scaling from luma")
    ap.add_argument("-s", "--seed", type=int, default=0, help="0-65535")
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--end", type=int, default=2147483647)
    ap.add_argument("-o", "--output", help="output file (default stdout)")
    args = ap.parse_args()

    if args.width <= 0 or args.height <= 0:
        ap.error("width and height must be positive")
    if not 1 <= args.iso <= 100000:
        ap.error("iso must be in [1, 100000]")
    if not 0 <= args.seed <= 65535:
        ap.error("seed must be in [0, 65535]")

    fg = generate_photon_noise(
        args.width, args.height, args.iso,
        transfer=args.transfer,
        full_range=(args.range == "full"),
        chroma=args.chroma,
        seed=args.seed,
    )
    text = format_grain_table(fg, args.start, args.end)

    if args.output:
        with open(args.output, "w", newline="\n") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
