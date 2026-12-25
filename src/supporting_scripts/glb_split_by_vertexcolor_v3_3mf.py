#!/usr/bin/env python3
"""Split a GLB/GLTF into one 3MF object per color, keeping the layout of the scene.

``layerloom.glb_import`` does the work. This file keeps the ``glb-split``
command and its options.

Example
-------
python glb_split_by_vertexcolor_v3_3mf.py input.glb --out output.3mf --color-levels 4 --verbose
"""

from __future__ import annotations

import argparse

from layerloom.glb_import import import_glb_to_3mf


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("input", help="Input .glb or .gltf")
    ap.add_argument("--scale", type=float, default=0.1, help="Uniform scale applied after world transforms")
    ap.add_argument("--out", default="output.3mf", help="Output .3mf path")
    ap.add_argument(
        "--manifest-out",
        default=None,
        help="Optional JSON manifest path (default: <out_basename>.colors.json)",
    )
    ap.add_argument(
        "--color-levels",
        type=int,
        default=4,
        help="Number of bins per RGB channel for grouping vertex colors. Lower = fewer groups. Recommended: 3 to 6.",
    )
    ap.add_argument(
        "--no-color-mode",
        choices=["skip", "group", "error"],
        default="group",
        help="Geometry with neither vertex colors nor a material: leave it out, put it in one 'no_color' part, or stop.",
    )
    ap.add_argument("--verbose", action="store_true", help="Print timings and the color groups of each mesh")
    args = ap.parse_args(argv)
    if args.color_levels < 2:
        raise SystemExit("--color-levels must be at least 2")
    try:
        result = import_glb_to_3mf(
            args.input,
            args.out,
            manifest_out=args.manifest_out,
            color_levels=args.color_levels,
            scale=args.scale,
            missing_color_mode=args.no_color_mode,
            verbose=args.verbose,
        )
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
    print(f"Wrote: {args.out}")
    print(f"Wrote manifest: {result.manifest_path}")


if __name__ == "__main__":
    main()
