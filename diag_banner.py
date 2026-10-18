"""
Diagnostic helper for the banner database (credit_banners.json).

Shows where the Web UI really writes, whether that location is writable,
and - given an image - whether a banner slice would be stored or skipped
as a near-duplicate of a known hash. Read-only: nothing is modified.

Usage:
    python diag_banner.py
    python diag_banner.py --side bottom --cut-percent 82.5 original.jpg
    python diag_banner.py --side bottom --cropped current.jpg original.jpg
    python diag_banner.py --side bottom original.jpg      (detection sweep)

With --cropped, the marker position is inferred from the heights of the
original (trash backup) and the cropped file, reproducing the exact slice
that /api_remove_banner hashed.
"""

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

import imagehash
import numpy as np
import yaml

from utils import (
    compute_banner_slice_hash, get_banner_candidates, get_image_size,
    load_credit_banners, resolve_project_path,
)

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = SCRIPT_DIR / "config.yaml"


def load_settings(config_path: Path):
    """Returns (resolved credit_banners.json path, banner threshold)."""
    with open(config_path, 'r', encoding='utf-8') as f:
        config = yaml.safe_load(f) or {}
    banners_path = Path(
        resolve_project_path(config['credit_banners_path'], SCRIPT_DIR)
    )
    return banners_path, int(config['credit_banner_threshold'])


def report_file(path: Path) -> None:
    """Prints where the database lives and whether it can be written."""
    now = datetime.now().isoformat(timespec='seconds')
    print(f"Local time now: {now}")
    print(f"Resolved path : {path}")
    if path.exists():
        stat = path.stat()
        mtime = datetime.fromtimestamp(stat.st_mtime).isoformat(timespec='seconds')
        print(f"Exists        : yes ({stat.st_size} bytes, modified {mtime})")
        print(f"Writable      : {os.access(path, os.W_OK)}")
    else:
        print("Exists        : NO (would be created on first save)")
        print(f"Dir exists    : {path.parent.exists()}")
        print(f"Dir writable  : {os.access(path.parent, os.W_OK)}")


def infer_cut_percent(original: Path, cropped: Path, side: str):
    """Recovers the marker position (percent from top) used for a past crop,
    from the heights of the original and the cropped file. Returns None if
    the two files are inconsistent."""
    size_before = get_image_size(original)
    size_after = get_image_size(cropped)
    if size_before is None or size_after is None:
        print("Could not read the original or the cropped image.")
        return None

    width_before, height_before = size_before
    width_after, height_after = size_after
    if width_before != width_after or height_after >= height_before:
        print(
            f"Inconsistent files: original {size_before}, cropped {size_after} "
            "(same width and a smaller height expected)."
        )
        return None

    # 'bottom' removal keeps the top part: marker_px == remaining height.
    # 'top' removal keeps the bottom part: marker_px == removed height.
    marker_px = height_after if side == 'bottom' else height_before - height_after
    cut_percent = marker_px / height_before * 100
    print(
        f"Inferred marker: {marker_px}px of {height_before}px "
        f"-> {cut_percent:.3f}% (side={side})"
    )
    return cut_percent


def nearest_known(hash_hex: str, known: list):
    """Returns (distance, known_hash) of the closest known hash, or None."""
    candidate = imagehash.hex_to_hash(hash_hex)
    best = None
    for known_hex in known:
        try:
            dist = int(candidate - imagehash.hex_to_hash(known_hex))
        except Exception:
            continue
        if best is None or dist < best[0]:
            best = (dist, known_hex)
    return best


def check_single_cut(image: Path, side: str, cut_percent: float,
                     known: list, threshold: int) -> None:
    """Mimics /api_remove_banner's dedup decision for one marker position."""
    slice_hash = compute_banner_slice_hash(image, cut_percent, side)
    if slice_hash is None:
        print("Could not read this image.")
        return

    print(f"Slice hash    : {slice_hash} ({side}, marker at {cut_percent:.3f}%)")
    best = nearest_known(slice_hash, known)
    if best is None:
        print(f"Verdict       : STORED (no known '{side}' hash yet)")
        return

    dist, matched = best
    verdict = "SKIPPED (near-duplicate)" if dist <= threshold else "STORED"
    print(f"Closest known : {matched} (distance {dist}, threshold {threshold})")
    print(f"Verdict       : {verdict}")


def sweep_detection(image: Path, side: str, known: list, threshold: int) -> None:
    """Mimics suggest_banner_cut's sweep (3-35% of the height)."""
    candidates = get_banner_candidates(image, side)
    if candidates is None:
        print("Could not read this image.")
        return

    rows, valid_known = [], []
    for known_hex in known:
        try:
            rows.append(imagehash.hex_to_hash(known_hex).hash.flatten())
            valid_known.append(known_hex)
        except Exception:
            continue
    if not rows:
        print(f"No known '{side}' hash to compare with.")
        return

    pcts, cand_matrix = candidates
    known_matrix = np.array(rows)
    distances = np.count_nonzero(
        cand_matrix[:, None, :] != known_matrix[None, :, :], axis=2
    )
    cand_idx, row_idx = (
        int(v) for v in np.unravel_index(int(distances.argmin()), distances.shape)
    )
    banner_pct = pcts[cand_idx]
    cut_y = banner_pct if side == 'top' else 100 - banner_pct
    best = int(distances[cand_idx, row_idx])

    print(f"Best sweep match: distance {best} with {valid_known[row_idx]}")
    print(f"  banner height {banner_pct}% -> marker Y at {cut_y}%")
    print(f"  suggestion would be shown: {best <= threshold} (threshold {threshold})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Banner database diagnostic.")
    parser.add_argument('image', nargs='?', help="Original image to test (optional)")
    parser.add_argument('--side', choices=['top', 'bottom'], default='bottom')
    parser.add_argument('--cut-percent', type=float,
                        help="Marker Y position (percent from top)")
    parser.add_argument('--cropped', type=str,
                        help="Current (already cropped) version of the image, "
                             "used to infer the marker position")
    parser.add_argument('--config', type=str, default=str(DEFAULT_CONFIG_PATH))
    args = parser.parse_args()

    try:
        banners_path, threshold = load_settings(Path(args.config))
    except Exception as e:
        print(f"Could not read settings from {args.config}: {e}")
        sys.exit(1)

    report_file(banners_path)
    banners = load_credit_banners(banners_path)
    print(f"Known hashes  : top={len(banners['top'])}, bottom={len(banners['bottom'])}")
    print(f"Threshold     : {threshold}\n")

    if not args.image:
        return

    image = Path(args.image)
    if not image.is_file():
        print(f"Image not found: {image}")
        sys.exit(1)

    known = banners[args.side]
    cut_percent = args.cut_percent
    if args.cropped:
        cut_percent = infer_cut_percent(image, Path(args.cropped), args.side)
        if cut_percent is None:
            sys.exit(1)

    if cut_percent is not None:
        check_single_cut(image, args.side, cut_percent, known, threshold)
    else:
        sweep_detection(image, args.side, known, threshold)


if __name__ == '__main__':
    main()