# lossless-passthrough.vpy - written by tools/vpy_template.py, not by hand.
#
# The encoders run this instead of video-input\template.vpy while
# video-input\lossless-intermediary.txt is present and the input is a
# -lossless file. That file already has the template's whole filter chain in it,
# put there by tools/lossless_mode.py, so all that is left is to open it and
# hand it over. Filtering it again would rescale, denoise and deband twice.
#
# Rewritten whenever it is out of date, so editing it achieves nothing. Delete
# video-input\lossless-intermediary.txt to leave the mode instead.
import vapoursynth as vs
from vstools import initialize_clip, finalize_clip

core = vs.core
core.max_cache_size = 1024

src = core.ffms2.Source(source=r"replace.mkv")
src = initialize_clip(src)

final = finalize_clip(src)
final.set_output(0)
