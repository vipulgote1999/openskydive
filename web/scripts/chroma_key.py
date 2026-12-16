"""Chroma-key generated UI assets (flat magenta #FF00FF background).

Usage: python web/scripts/chroma_key.py SRC DST [--preview OUT]
Requires Pillow (build-time only; the web bundle ships the RGBA PNGs).
"""
from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image


def remove_magenta_background(src: Path, dst: Path) -> None:
    img = Image.open(src).convert("RGB")
    w, h = img.size
    px = img.load()
    out = Image.new("RGBA", (w, h))
    op = out.load()
    for y in range(h):
        for x in range(w):
            r, g, b = px[x, y]
            # Magenta-ness: 1 at pure background, <=0 on normal object colors.
            magenta = (min(r, b) - g) / 255.0
            if magenta <= -0.02:
                # Clearly non-magenta: keep opaque so warm/coral/teal areas
                # are not washed out by color-to-alpha un-premultiplication.
                alpha = 1.0
                nr, ng, nb = r, g, b
            else:
                # Minimal alpha needed to explain the pixel over #FF00FF.
                a_r = max(0.0, (255 - r) / 255.0)
                a_g = max(0.0, g / 255.0)
                a_b = max(0.0, (255 - b) / 255.0)
                alpha = max(a_r, a_g, a_b)
                # Fade the very edge smoothly a little so jpeg ringing on
                # the flat background doesn't leave a magenta halo.
                if magenta > 0.62:
                    alpha = max(0.0, alpha * (1.0 - (magenta - 0.62) / 0.38))
                if alpha <= 0.03:
                    nr = ng = nb = 0
                    alpha = 0.0
                else:
                    a = alpha
                    nr = (r - (1 - a) * 255) / a
                    ng = (g - (1 - a) * 0) / a
                    nb = (b - (1 - a) * 255) / a
                    nr, ng, nb = (max(0, min(255, int(round(v))))
                                  for v in (nr, ng, nb))
            op[x, y] = (nr, ng, nb, int(round(alpha * 255)))
    dst.parent.mkdir(parents=True, exist_ok=True)
    out.save(dst, optimize=True)


def preview_on_dark(src: Path, out: Path, color=(8, 18, 28)) -> None:
    cut = Image.open(src).convert("RGBA")
    bg = Image.new("RGBA", cut.size, (*color, 255))
    bg.alpha_composite(cut)
    bg.convert("RGB").save(out)


if __name__ == "__main__":
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    remove_magenta_background(src, dst)
    if "--preview" in sys.argv:
        preview_on_dark(dst, Path(sys.argv[sys.argv.index("--preview") + 1]))
    print(f"keyed {src} -> {dst}")
