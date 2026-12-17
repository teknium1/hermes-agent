"""Run-based change grouping must match the per-cell 2-reach flood fill."""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "desktop" / "scripts"))

from apps.desktop.scripts.windwalker_screen import _components


def _flood(mask, w, h):
    seen, out = bytearray(w * h), []
    for start, hit in enumerate(mask):
        if not hit or seen[start]:
            continue
        seen[start], stack, cells = 1, [start], []
        while stack:
            i = stack.pop()
            cells.append(i)
            cx, cy = i % w, i // w
            for ny in range(max(0, cy - 2), min(h, cy + 3)):
                for nx in range(max(0, cx - 2), min(w, cx + 3)):
                    j = ny * w + nx
                    if mask[j] and not seen[j]:
                        seen[j] = 1
                        stack.append(j)
        if len(cells) >= 2:
            xs, ys = [i % w for i in cells], [i // w for i in cells]
            out.append((len(cells), min(xs), min(ys), max(xs), max(ys)))
    return sorted(out, reverse=True)


def test_components_match_flood_fill_over_random_masks():
    rng = random.Random(7)
    for trial in range(400):
        w, h = rng.randint(1, 40), rng.randint(1, 30)
        density = rng.choice((0.02, 0.1, 0.3, 0.5, 0.9, 1.0))
        mask = [rng.random() < density for _ in range(w * h)]
        assert _components(mask, w, h) == _flood(mask, w, h), (trial, w, h, density)
