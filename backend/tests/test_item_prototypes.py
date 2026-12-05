"""Unit tests for bin-constrained item prototypes and tips.json alignment."""

import io
import json

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.app.main import app
from backend.app.services.inference import (
    DEFAULT_MODEL_PATH,
    ItemPrototypeMatcher,
    ModelService,
)
from backend.app.services.tips_service import get_disposal_guidance


def test_item_prototype_matcher_constrains_to_predicted_bin():
    matcher = ItemPrototypeMatcher(
        categories=["paper", "plastic"],
        labels=["Cardboard Box", "Plastic Bottle"],
        matrix=np.asarray(
            [
                [1.0, 0.0, 0.0],
                [0.0, 1.0, 0.0],
            ],
            dtype=np.float32,
        ),
        threshold=0.45,
    )
    # Embedding aligns strongly with Cardboard Box, but predicted bin is plastic:
    # bin-consistency must prevent emitting Cardboard Box.
    emb = np.asarray([0.99, 0.05, 0.0], dtype=np.float32)
    assert matcher.match(emb, "plastic") == "Plastic"
    assert matcher.match(emb, "paper") == "Cardboard Box"


def test_all_bundled_item_prototypes_match_tips_json():
    proto_path = DEFAULT_MODEL_PATH.with_name("item_prototypes.json")
    payload = json.loads(proto_path.read_text(encoding="utf-8"))
    assert len(payload["prototypes"]) >= 5
    for proto in payload["prototypes"]:
        guidance = get_disposal_guidance(proto["category"], proto["item_name"])
        assert guidance["item_tip"] is not None, (
            f"Missing tips.json item sub-tip for {proto['category']}:{proto['item_name']}"
        )


def test_real_classify_response_uses_item_prototype_subtip(monkeypatch):
    from backend.app.routers.classify import get_model_service

    service: ModelService = get_model_service()
    service.ensure_loaded()
    if service.model is None:
        pytest.skip("onnxruntime model not loaded")
    assert service.item_matcher is not None

    # Stub runner to return a deterministic plastic prediction with embedding aligned
    # to the Plastic Bottle prototype.
    payload = json.loads(
        DEFAULT_MODEL_PATH.with_name("item_prototypes.json").read_text(encoding="utf-8")
    )
    bottle_proto = next(
        p for p in payload["prototypes"] if p["item_name"] == "Plastic Bottle"
    )
    bottle_emb = np.asarray([bottle_proto["embedding"]], dtype=np.float32)
    logits = np.asarray([[0.0, 0.0, 0.0, 0.0, 8.0]], dtype=np.float32)
    sim = np.asarray([0.8], dtype=np.float32)

    monkeypatch.setattr(
        service.model,
        "predict_batch",
        lambda batch: (logits, sim, bottle_emb),
    )

    img = Image.new("RGB", (64, 64), (20, 120, 220))
    img.paste((220, 220, 220), (10, 10, 40, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")

    with TestClient(app) as client:
        resp = client.post(
            "/api/classify",
            files={"file": ("bottle.jpg", buf.getvalue(), "image/jpeg")},
            params={"location": "berkeley"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["category"] == "plastic"
    assert body["item_name"] == "Plastic Bottle"
    assert "cap back on" in body["disposal_tip"].lower()
