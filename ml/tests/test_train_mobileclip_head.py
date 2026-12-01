from pathlib import Path

import numpy as np
import torch

from ml.scripts.finetune_scan_rejection import NON_WASTE, Photo
from ml.scripts.train_mobileclip_head import (
    outcomes,
    sample_weights,
    select_gate,
    tally,
)


def photo(label, group="field_105"):
    return Photo(Path(f"{label}.jpg"), label, f"{label}-{group}", group)


def one_hot(index, confidence=0.9):
    row = torch.full((5,), (1 - confidence) / 4)
    row[index] = confidence
    return row


def test_outcomes_apply_api_cutoff_and_gate():
    probs = torch.stack([one_hot(4), one_hot(0), one_hot(4, 0.5), one_hot(4)])
    labels = ["plastic", "glass", "plastic", NON_WASTE]
    gate = torch.tensor([True, True, True, False])
    assert outcomes(probs, labels, gate) == [
        "correct",
        "wrong",
        "uncertain",
        "uncertain",
    ]
    assert outcomes(probs, labels, torch.ones(4, dtype=torch.bool))[3] == (
        "accepted_non_waste"
    )


def test_tally_counts_each_cohort_separately():
    groups = {
        "field": [photo("glass"), photo("paper")],
        "non_waste": [photo(NON_WASTE)],
    }
    report = tally(groups, ["correct", "uncertain", "accepted_non_waste"])
    assert report == {
        "field": {"correct": 1, "uncertain": 1},
        "non_waste": {"accepted_non_waste": 1},
    }


def test_sample_weights_upweight_field_photos_and_balance_classes():
    photos = [photo("glass", "legacy_train")] * 3 + [photo("glass"), photo("paper")]
    weights = sample_weights(photos)
    assert weights[3] == 3 * weights[0]
    glass, paper = weights[:4].sum(), weights[4]
    assert np.isclose(glass, paper)


def test_gate_prefers_fewer_non_waste_accepts_when_waste_is_unchanged():
    groups = {
        "field": [photo("plastic")],
        "glass_and_plastic": [photo("glass")],
        "legacy": [photo("paper", "legacy_val")],
        "non_waste": [photo(NON_WASTE)],
    }
    probs = torch.stack([one_hot(4), one_hot(1), one_hot(3), one_hot(4)])
    similarity = torch.tensor([0.9, 0.8, 0.7, 0.2])
    threshold, report = select_gate(probs, similarity, groups, non_waste_budget=1)
    assert 0.2 < threshold <= 0.7
    assert report["non_waste"] == {"uncertain": 1}
    assert (
        sum(
            report[k].get("correct", 0)
            for k in ("field", "glass_and_plastic", "legacy")
        )
        == 3
    )


def test_gate_respects_non_waste_budget_before_waste_score():
    groups = {
        "field": [photo("plastic")],
        "glass_and_plastic": [photo("glass")],
        "legacy": [photo("paper", "legacy_val")],
        "non_waste": [photo(NON_WASTE)],
    }
    probs = torch.stack([one_hot(4), one_hot(1), one_hot(3), one_hot(4)])
    # The non-waste photo looks more familiar than one waste photo.
    similarity = torch.tensor([0.9, 0.3, 0.8, 0.5])
    _, report = select_gate(probs, similarity, groups, non_waste_budget=0)
    assert report["non_waste"] == {"uncertain": 1}
