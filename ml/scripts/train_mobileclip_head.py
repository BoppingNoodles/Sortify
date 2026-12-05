"""Train the MobileCLIP2-S0 bin head and non-waste gate, then score it end to end.

The MobileCLIP2-S0 vision tower stays frozen at its pretrained weights. A
class-balanced logistic-regression head is fitted on embeddings of the training
photos (one plain view plus augmented views). The head's regularization and the
nearest-training-photo gate threshold are chosen on the calibration cohorts only.
Both the new checkpoint and the reference checkpoint are then scored on the
held-out test cohorts through ``ModelService.predict`` with the API's accept rule.

Weights: download ``open_clip_pytorch_model.bin`` from the Hugging Face repo
``timm/MobileCLIP2-S0-OpenCLIP`` and pass its path with ``--encoder-weights``.

    python -m ml.scripts.train_mobileclip_head \
      --encoder-weights path/to/open_clip_pytorch_model.bin \
      --reference backend/app/models/sortify_v2.pth \
      --output backend/app/models/sortify_v3.pth \
      --report-dir data/mobileclip-head
"""

import argparse
import csv
import hashlib
import json
import random
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from torchvision import transforms

from backend.app.routers.classify import UNCERTAIN_BELOW
from backend.app.services.inference import ModelService, decode_image
from backend.app.services.mobileclip import (
    INPUT_SIZE,
    MOBILECLIP_ARCH,
    MobileClipClassifier,
    load_pretrained_encoder,
    mobileclip_transform,
)
from ml.scripts.finetune_scan_rejection import (
    DEFAULT_CLASSES,
    NON_WASTE,
    negative_photos,
    read_pc46,
    read_reviewed,
)
from ml.scripts.train_v2 import RandomRightAngleRotation

ROOT = Path(__file__).resolve().parents[2]
SEED = 42
AUGMENTED_VIEWS = 2
FIELD_WEIGHT = 3.0
C_GRID = (0.5, 1.0, 2.0, 5.0, 10.0)
CALIBRATION_WASTE = ("field", "glass_and_plastic", "legacy")


def build_cohorts(index: Path, reviewed_csv: Path, photo_root: Path):
    """Frozen PC46/PB50 splits: training photos, calibration and test cohorts."""
    split, seen = read_pc46(index)
    reviewed = read_reviewed(reviewed_csv, photo_root, seen)
    seen.update(photo.sha256 for photos in reviewed.values() for photo in photos)
    train = list(split["train"]) + list(reviewed["train"])
    calibration = {
        "field": [p for p in split["val"] if p.group == "field_105"],
        "glass_and_plastic": [
            p for p in reviewed["calibration"] if p.label != NON_WASTE
        ],
        "legacy": [p for p in split["val"] if p.group == "legacy_val"],
        "non_waste": [p for p in reviewed["calibration"] if p.label == NON_WASTE],
    }
    test = {
        "field": [p for p in split["test"] if p.group in ("field_50", "field_105")],
        "glass_and_plastic": [p for p in reviewed["test"] if p.label != NON_WASTE],
        "legacy": [p for p in split["test"] if p.group == "legacy_test"],
        "online_glass_and_plastic": [
            p for p in split["test"] if p.group == "plastic_glass_140"
        ],
        "cups": [p for p in split["test"] if p.group == "printed_cups"],
        "paper_boundary": [p for p in split["test"] if p.group == "paper_boundary"],
        "non_waste": [p for p in reviewed["test"] if p.label == NON_WASTE],
        "reviewed_coco": negative_photos(
            ROOT / "data/scan-rejection-eval/reviewed-coco", seen
        ),
        "stress": negative_photos(ROOT / "data/ood_test", seen),
    }
    if any(not photos for photos in (*calibration.values(), *test.values())):
        raise ValueError("Empty evaluation cohort")
    return train, calibration, test


def train_augment() -> transforms.Compose:
    return transforms.Compose(
        [
            RandomRightAngleRotation(),
            transforms.RandomHorizontalFlip(),
            transforms.RandomRotation(15),
            transforms.RandomChoice(
                [
                    transforms.Resize((INPUT_SIZE, INPUT_SIZE)),
                    transforms.RandomResizedCrop(
                        INPUT_SIZE, scale=(0.45, 1.0), ratio=(0.7, 1.4)
                    ),
                ]
            ),
            transforms.ColorJitter(0.3, 0.3, 0.25, 0.03),
            transforms.ToTensor(),
        ]
    )


@torch.inference_mode()
def embed(model: MobileClipClassifier, photos, augmented_views: int = 0):
    """Embed each photo: one production-preprocessed view plus augmented views."""
    plain, augment = mobileclip_transform(), train_augment()
    views = 1 + augmented_views
    batch, out = [], []
    for photo in photos:
        image: Image.Image = decode_image(photo.read())
        batch.append(plain(image))
        batch.extend(augment(image) for _ in range(augmented_views))
        if len(batch) >= 48:
            out.append(model.embed(torch.stack(batch)))
            batch.clear()
    if batch:
        out.append(model.embed(torch.stack(batch)))
    return torch.cat(out).reshape(len(photos), views, -1)


def sample_weights(photos) -> np.ndarray:
    labels = np.array([DEFAULT_CLASSES.index(p.label) for p in photos])
    weights = np.array(
        [1.0 if p.group.startswith("legacy") else FIELD_WEIGHT for p in photos]
    )
    totals = np.bincount(labels, weights=weights, minlength=len(DEFAULT_CLASSES))
    present = totals > 0
    balance = np.zeros_like(totals)
    balance[present] = totals.sum() / (present.sum() * totals[present])
    return weights * balance[labels]


def outcomes(probs, labels, in_domain):
    """Map each photo to correct / wrong / uncertain under the API accept rule."""
    conf, pred = probs.max(dim=1)
    accept = (conf.mul(1e4).round().div(1e4) >= UNCERTAIN_BELOW) & in_domain
    result = []
    for ok, guess, label in zip(accept.tolist(), pred.tolist(), labels, strict=True):
        if not ok:
            result.append("uncertain")
        elif label == NON_WASTE:
            result.append("accepted_non_waste")
        else:
            result.append("correct" if DEFAULT_CLASSES[guess] == label else "wrong")
    return result


def tally(groups, statuses):
    report, offset = {}, 0
    for name, photos in groups.items():
        chunk = statuses[offset : offset + len(photos)]
        offset += len(photos)
        report[name] = {
            key: chunk.count(key)
            for key in ("correct", "wrong", "uncertain", "accepted_non_waste", "retake")
            if chunk.count(key)
        }
    return report


def flatten(groups):
    return [photo for photos in groups.values() for photo in photos]


def fit_head(train_x, train_y, weights, cal_x, cal_groups):
    from sklearn.linear_model import LogisticRegression

    # Field-style photos and the legacy set count equally, so the 486 legacy
    # calibration photos cannot drown out the 42 field-style ones.
    spans, offset = {}, 0
    for name, photos in cal_groups.items():
        spans[name] = (offset, offset + len(photos), photos)
        offset += len(photos)

    def cohort_nll(probs, name):
        start, end, photos = spans[name]
        targets = [DEFAULT_CLASSES.index(p.label) for p in photos]
        picked = probs[start:end][np.arange(len(targets)), targets]
        return -np.log(np.clip(picked, 1e-8, 1)).mean()

    best = None
    for c in C_GRID:
        clf = LogisticRegression(C=c, max_iter=5000)
        clf.fit(train_x, train_y, sample_weight=weights)
        probs = clf.predict_proba(cal_x)
        field = (
            cohort_nll(probs, "field") + cohort_nll(probs, "glass_and_plastic")
        ) / 2
        score = 0.5 * field + 0.5 * cohort_nll(probs, "legacy")
        print(f"head C={c} calibration score={score:.4f}", flush=True)
        if best is None or score < best[0]:
            best = (score, c, clf)
    return best[1], best[2]


def select_gate(cal_probs, cal_similarity, cal_groups, non_waste_budget):
    """Pick the calibration gate threshold.

    Order of preference: stay within the reference model's non-waste accepts,
    then the best waste score (correct minus twice wrong), then the fewest
    non-waste accepts, then the least aggressive threshold.
    """
    photos = flatten(cal_groups)
    labels = [p.label for p in photos]
    candidates = sorted(
        set(cal_similarity.quantile(torch.linspace(0, 0.5, 51)).tolist())
    )
    best = None
    for threshold in [-1.0, *candidates]:
        statuses = outcomes(cal_probs, labels, cal_similarity >= threshold)
        report = tally(cal_groups, statuses)
        accepted = report["non_waste"].get("accepted_non_waste", 0)
        correct = sum(report[k].get("correct", 0) for k in CALIBRATION_WASTE)
        wrong = sum(report[k].get("wrong", 0) for k in CALIBRATION_WASTE)
        key = (
            accepted <= non_waste_budget,
            correct - 2 * wrong,
            -accepted,
            -threshold,
        )
        if best is None or key > best[0]:
            best = (key, threshold, report)
    return best[1], best[2]


def score_service(service: ModelService, groups):
    """Run the production predict path on raw photo bytes."""
    statuses, rows = [], []
    for photo in flatten(groups):
        result = service.predict(photo.read(), check_quality=True)
        if result.get("outcome") == "retake":
            status, guess, conf = "retake", "", 0.0
        else:
            guess, conf = result["category"], result["confidence"]
            accepted = conf >= UNCERTAIN_BELOW and result.get("in_domain") is not False
            if not accepted:
                status = "uncertain"
            elif photo.label == NON_WASTE:
                status = "accepted_non_waste"
            else:
                status = "correct" if guess == photo.label else "wrong"
        statuses.append(status)
        rows.append(
            {
                "sha256": photo.sha256,
                "file": photo.path.name,
                "label": photo.label,
                "guess": guess,
                "confidence": conf,
                "in_domain": result.get("in_domain", ""),
                "status": status,
            }
        )
    return tally(groups, statuses), rows


def score_borderline_tta(
    model: MobileClipClassifier,
    groups,
    *,
    low: float = 0.45,
    high: float = 0.72,
):
    """Ablate 2-crop logit averaging ([full_256, center_crop_256]) on borderline scans."""
    plain = mobileclip_transform()
    tight = transforms.Compose(
        [
            transforms.Resize(288),
            transforms.CenterCrop(INPUT_SIZE),
            transforms.ToTensor(),
            transforms.Normalize(mean=[0.0, 0.0, 0.0], std=[1.0, 1.0, 1.0]),
        ]
    )
    statuses = []
    with torch.inference_mode():
        for photo in flatten(groups):
            image = decode_image(photo.read())
            x1 = plain(image).unsqueeze(0)
            logits1, sim1 = model.classify(x1)
            probs1 = torch.softmax(logits1, dim=1)[0]
            top_prob = float(probs1.max().item())
            nearest = float(sim1[0].item()) if sim1 is not None else 1.0
            if (
                low <= top_prob < high
                or abs(nearest - float(model.ood_threshold)) < 0.05
            ):
                x2 = tight(image).unsqueeze(0)
                logits2, sim2 = model.classify(x2)
                probs = torch.softmax(0.5 * (logits1 + logits2), dim=1)[0]
                if sim2 is not None:
                    nearest = max(nearest, float(sim2[0].item()))
            else:
                probs = probs1
            conf, pred = float(probs.max().item()), int(probs.argmax().item())
            in_domain = nearest >= float(model.ood_threshold)
            accepted = round(conf, 4) >= UNCERTAIN_BELOW and in_domain
            if not accepted:
                statuses.append("uncertain")
            elif photo.label == NON_WASTE:
                statuses.append("accepted_non_waste")
            else:
                statuses.append(
                    "correct" if DEFAULT_CLASSES[pred] == photo.label else "wrong"
                )
    return tally(groups, statuses)


TRAIN_THREADS = 8


def load_service(path: Path) -> ModelService:
    ModelService.reset_instance()
    service = ModelService(model_path=path.resolve(), device="cpu")
    if service.model is None:
        raise ValueError(f"Could not load checkpoint {path}")
    # ModelService caps torch threads for serving; offline embedding can use more.
    torch.set_num_threads(TRAIN_THREADS)
    return service


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--encoder-weights", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument(
        "--index", type=Path, default=ROOT / "data/model-full-run/dataset-index.json"
    )
    parser.add_argument(
        "--reviewed", type=Path, default=ROOT / "docs/ml/field-finetune-inputs.csv"
    )
    parser.add_argument(
        "--photo-root", type=Path, default=ROOT / "data/model-improvement"
    )
    args = parser.parse_args()
    random.seed(SEED)
    torch.manual_seed(SEED)
    args.report_dir.mkdir(parents=True, exist_ok=True)

    train, calibration, test = build_cohorts(args.index, args.reviewed, args.photo_root)
    print(f"train {len(train)} photos", flush=True)

    reference = load_service(args.reference)
    reference_cal, _ = score_service(reference, calibration)
    budget = reference_cal["non_waste"].get("accepted_non_waste", 0)
    print("reference calibration", reference_cal, flush=True)

    model = MobileClipClassifier(len(DEFAULT_CLASSES))
    load_pretrained_encoder(model, args.encoder_weights)
    pristine_encoder = {k: v.clone() for k, v in model.encoder.state_dict().items()}
    model.prepare_for_inference()

    print("embedding training photos", flush=True)
    train_emb = embed(model, train, AUGMENTED_VIEWS)
    cal_photos = flatten(calibration)
    cal_emb = embed(model, cal_photos)[:, 0]

    views = train_emb.shape[1]
    train_x = train_emb.reshape(-1, train_emb.shape[-1]).numpy()
    train_y = np.repeat([DEFAULT_CLASSES.index(p.label) for p in train], views)
    weights = np.repeat(sample_weights(train), views)
    c, clf = fit_head(train_x, train_y, weights, cal_emb.numpy(), calibration)

    bank = train_emb[:, 0].contiguous()
    cal_probs = torch.from_numpy(clf.predict_proba(cal_emb.numpy())).float()
    cal_similarity = (cal_emb @ bank.T).max(dim=1).values
    threshold, cal_report = select_gate(cal_probs, cal_similarity, calibration, budget)
    print(f"gate threshold {threshold:.4f}", cal_report, flush=True)

    state = {f"encoder.{k}": v for k, v in pristine_encoder.items()}
    state.update(
        {
            "head.weight": torch.from_numpy(clf.coef_).float(),
            "head.bias": torch.from_numpy(clf.intercept_).float(),
            "ood_bank": bank.half(),
            "ood_threshold": torch.tensor(float(threshold)),
        }
    )
    state = {
        k: v.half() if v.is_floating_point() and k.startswith("encoder.") else v
        for k, v in state.items()
    }
    torch.save(
        {
            "architecture": MOBILECLIP_ARCH,
            "class_names": list(DEFAULT_CLASSES),
            "model_state_dict": state,
            "encoder_weights_sha256": digest(args.encoder_weights),
            "head_C": c,
            "train_views": views,
            "seed": SEED,
        },
        args.output,
    )
    print(f"saved {args.output}", flush=True)

    print("scoring held-out test cohorts", flush=True)
    candidate = load_service(args.output)
    candidate_test, candidate_rows = score_service(candidate, test)
    reference = load_service(args.reference)
    reference_test, reference_rows = score_service(reference, test)
    metrics = {
        "candidate": {"sha256": digest(args.output), "test": candidate_test},
        "reference": {"sha256": digest(args.reference), "test": reference_test},
        "calibration": {"reference": reference_cal, "candidate": cal_report},
        "head_C": c,
        "gate_threshold": threshold,
        "non_waste_calibration_budget": budget,
        "index_sha256": digest(args.index),
        "reviewed_sha256": digest(args.reviewed),
        "torch": str(torch.__version__),
    }
    (args.report_dir / "metrics.json").write_text(json.dumps(metrics, indent=2))
    with (args.report_dir / "test-predictions.csv").open("w", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=["model", *candidate_rows[0].keys()], lineterminator="\n"
        )
        writer.writeheader()
        for name, rows in (
            ("candidate", candidate_rows),
            ("reference", reference_rows),
        ):
            writer.writerows({"model": name, **row} for row in rows)
    for name in test:
        print(
            f"{name:26s} reference {reference_test[name]}  candidate {candidate_test[name]}"
        )


if __name__ == "__main__":
    main()
