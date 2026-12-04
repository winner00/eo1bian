"""Builds the title fonts for EO1 (debian/overlay/usr/share/fonts/truetype/eo1bian) from the variable fonts in
Google Fonts' repo (all SIL OFL 1.1): static instances at the weight that reads best as a caption over a picture,
plus coverage.json (the code points each font has) so the player can fall back to DejaVu for anything else.
Usage: python build/fonts.py <dir with the downloaded variable fonts and their OFL.txt>"""
import json
import os
import shutil
import sys

from fontTools.subset import Options as SubsetOptions, Subsetter
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

SRC = sys.argv[1]
OUT = os.path.join(os.path.dirname(__file__), "..", "overlay", "usr", "share", "fonts", "truetype", "eo1bian")
FONTS = {   # output name: (source, axis values)
    "Inter-Medium.ttf": ("inter-Inter.ttf", {"wght": 500, "opsz": 32}),
    "Jost-Medium.ttf": ("jost-Jost.ttf", {"wght": 500}),
    "Fraunces-Soft.ttf": ("fraunces-Fraunces.ttf", {"wght": 420, "opsz": 48, "SOFT": 100, "WONK": 0}),
}
# Tiny glyph subsets used only by control.html's 3 font-picker buttons (~2.5 KB each vs ~475 KB total)
PREVIEW_TEXT = {
    "Inter-Medium.ttf": "Modern",
    "Jost-Medium.ttf": "EO style",
    "Fraunces-Soft.ttf": "Classic",
}


def ranges(cps):
    out, start, prev = [], None, None
    for c in sorted(cps):
        if start is None:
            start = prev = c
        elif c == prev + 1:
            prev = c
        else:
            out.append([start, prev])
            start = prev = c
    if start is not None:
        out.append([start, prev])
    return out


def make_preview(src_path, dst_path, text):
    opts = SubsetOptions()
    opts.layout_features = ["kern"]
    opts.hinting = False
    opts.desubroutinize = True
    pf = TTFont(src_path)
    subsetter = Subsetter(options=opts)
    subsetter.populate(text=text)
    subsetter.subset(pf)
    pf.save(dst_path)
    pf.close()


os.makedirs(OUT, exist_ok=True)
cover = {}
for name, (src, axes) in FONTS.items():
    out_path = os.path.join(OUT, name)
    f = TTFont(os.path.join(SRC, src))
    f = instancer.instantiateVariableFont(f, axes, updateFontNames=False)
    f.save(out_path)
    cover[name] = ranges(f.getBestCmap())
    print(name, os.path.getsize(out_path))
    if name in PREVIEW_TEXT:
        prev_name = "preview-" + name
        prev_path = os.path.join(OUT, prev_name)
        make_preview(out_path, prev_path, PREVIEW_TEXT[name])
        print(prev_name, os.path.getsize(prev_path))
for fam in ("inter", "jost", "fraunces"):
    shutil.copy(os.path.join(SRC, fam + "-OFL.txt"), os.path.join(OUT, "OFL-" + fam + ".txt"))
with open(os.path.join(OUT, "coverage.json"), "w", newline="\n") as fh:
    json.dump(cover, fh, separators=(",", ":"))

