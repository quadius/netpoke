"""Writes the images of the Mac icon into a folder for `iconutil`: the drawing of
release/windows/make_icon.py, with the clear margin that Mac icons have (100 of 1024 points).

    python make_iconset.py netpoke.iconset
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "windows"))
import make_icon  # noqa: E402

SIZES = (16, 32, 128, 256, 512)


def with_margin(layers, size):
    """RGBA rows of a size x size image."""
    margin = round(size * 100 / 1024)
    side, blank = bytes(4 * margin), bytes(4 * size)
    return ([blank] * margin + [side + row + side for row in make_icon.render(layers, size - 2 * margin)]
            + [blank] * margin)


def main(folder):
    os.makedirs(folder, exist_ok=True)
    layers = make_icon.draw()
    done = {}
    for size in SIZES:
        for scale, suffix in ((1, ""), (2, "@2x")):
            px = size * scale
            if px not in done:
                done[px] = make_icon.png(with_margin(layers, px), px)
            with open(os.path.join(folder, f"icon_{size}x{size}{suffix}.png"), "wb") as fh:
                fh.write(done[px])


if __name__ == "__main__":
    main(sys.argv[1])
