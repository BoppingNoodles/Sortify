"""Build bin-constrained visual item prototypes from labeled training photos.

Zero validation/test leakage: only photos marked split=='train' (or verified
not to appear in data/processed_v2/{val,test}) are embedded with sortify_v3.onnx.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app.services.inference import decode_image
from backend.app.services.onnx_backend import OnnxModelRunner

DEFAULT_MODEL = REPO_ROOT / "backend/app/models/sortify_v3.onnx"
DEFAULT_OUTPUT = REPO_ROOT / "backend/app/models/item_prototypes.json"
DEFAULT_THRESHOLD = 0.45

ITEM_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    ("plastic", "Plastic Bottle", re.compile(r"\bbottle\b")),
    ("plastic", "Plastic Cup", re.compile(r"\bcup\b")),
    ("plastic", "Food Container", re.compile(r"\b(container|takeout|clamshell|tub)\b")),
    ("glass", "Glass Bottle", re.compile(r"\bbottle\b")),
    ("glass", "Glass Jar", re.compile(r"\bjar\b")),
    ("glass", "Glass Cup", re.compile(r"\b(cup|glass)\b")),
    ("paper", "Cardboard Box", re.compile(r"\b(cardboard|box|boxes|carton)\b")),
    ("paper", "Paper Cup", re.compile(r"\bcup\b")),
    ("paper", "Paper Bag", re.compile(r"\b(bag|sack)\b")),
    (
        "compost",
        "Food Scraps",
        re.compile(
            r"\b(food|organics|apple|banana|bread|scraps|peel|eggshell|coffee)\b"
        ),
    ),
    ("compost", "Yard Waste", re.compile(r"\b(vegetation|leaves|leaf|branch|plant)\b")),
    (
        "landfill",
        "Snack Wrapper",
        re.compile(r"\b(wrapper|chip|snack|foil|bag|pouch)\b"),
    ),
]


def _file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _excluded_hashes(data_root: Path) -> set[str]:
    hashes: set[str] = set()
    for split_name in ("val", "test"):
        split_dir = data_root / "processed_v2" / split_name
        if not split_dir.is_dir():
            continue
        for file_path in split_dir.rglob("*"):
            if file_path.is_file():
                hashes.add(_file_sha256(file_path))
    return hashes


def collect_labeled_train_photos(
    data_root: Path,
) -> dict[tuple[str, str], list[Path]]:
    """Collect verified training photos grouped by (category, item_name)."""
    excluded = _excluded_hashes(data_root)
    grouped: dict[tuple[str, str], list[Path]] = defaultdict(list)
    seen_paths: set[Path] = set()

    credit_csvs = [
        data_root / "plastic-glass-140-credits.csv",
        data_root / "paper-boundary-50-credits.csv",
        data_root / "printed-cups-50-credits.csv",
        data_root / "field50-credits.csv",
        data_root / "field105-credits.csv",
    ]
    for csv_path in credit_csvs:
        if not csv_path.is_file():
            continue
        with csv_path.open(encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if row.get("split") != "train":
                    continue
                raw_file = row.get("filename", "")
                file_path = (REPO_ROOT / raw_file).resolve()
                if not file_path.is_file() or file_path in seen_paths:
                    continue
                if _file_sha256(file_path) in excluded:
                    continue
                category = (row.get("class") or "").strip().lower()
                text = (
                    f"{row.get('title', '')} {row.get('verification_note', '')}".lower()
                )
                for rule_cat, item_name, pattern in ITEM_RULES:
                    if category == rule_cat and pattern.search(text):
                        grouped[(rule_cat, item_name)].append(file_path)
                        seen_paths.add(file_path)
                        break

    reviewed_csv = data_root / "raw_expanded" / "reviewed-100-credits.csv"
    if reviewed_csv.is_file():
        with reviewed_csv.open(encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                rel = row.get("file", "")
                file_path = (data_root / "raw_expanded" / rel).resolve()
                if not file_path.is_file() or file_path in seen_paths:
                    continue
                if _file_sha256(file_path) in excluded:
                    continue
                category = (row.get("category") or "").strip().lower()
                text = f"{rel} {row.get('title', '')} {row.get('visual_review', '')}".lower()
                for rule_cat, item_name, pattern in ITEM_RULES:
                    if category == rule_cat and pattern.search(text):
                        grouped[(rule_cat, item_name)].append(file_path)
                        seen_paths.add(file_path)
                        break

    return grouped


def build_prototypes(
    model_path: Path,
    output_path: Path,
    data_root: Path,
    *,
    min_samples: int = 3,
    threshold: float = DEFAULT_THRESHOLD,
) -> dict:
    runner = OnnxModelRunner(model_path, threads=2)
    grouped = collect_labeled_train_photos(data_root)

    prototypes = []
    for (category, item_name), paths in sorted(grouped.items()):
        if len(paths) < min_samples:
            continue
        embeddings = []
        for path in paths:
            img = decode_image(path.read_bytes())
            arr = np.expand_dims(runner.transform(img), axis=0)
            _logits, _sim, emb = runner.predict_batch(arr)
            if emb is None:
                raise ValueError("ONNX model must emit embeddings for prototypes")
            embeddings.append(emb[0])
        centroid = np.mean(np.stack(embeddings, axis=0), axis=0)
        norm = float(np.linalg.norm(centroid))
        if norm <= 0.0:
            continue
        centroid = (centroid / norm).astype(np.float32)
        prototypes.append(
            {
                "category": category,
                "item_name": item_name,
                "sample_count": len(embeddings),
                "embedding": [round(float(x), 6) for x in centroid.tolist()],
            }
        )

    if not prototypes:
        raise ValueError("No item prototypes met the minimum sample requirement")

    payload = {
        "version": 1,
        "model_version": runner.model_version,
        "threshold": float(threshold),
        "prototypes": prototypes,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--data-root", type=Path, default=REPO_ROOT / "data")
    parser.add_argument("--min-samples", type=int, default=3)
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    args = parser.parse_args()

    payload = build_prototypes(
        args.model,
        args.output,
        args.data_root,
        min_samples=args.min_samples,
        threshold=args.threshold,
    )
    print(
        f"Wrote {len(payload['prototypes'])} prototypes to {args.output} "
        f"(threshold={payload['threshold']})"
    )
    for proto in payload["prototypes"]:
        print(
            f"  {proto['category']:8s} | {proto['item_name']:16s} | n={proto['sample_count']}"
        )


if __name__ == "__main__":
    main()
