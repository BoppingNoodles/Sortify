"""Tests for the MobileCLIP2-S0 checkpoint format and its non-waste gate."""

import io

import pytest
import torch
from fastapi.testclient import TestClient
from PIL import Image

from backend.app.main import app
from backend.app.services.inference import detect_architecture
from backend.app.services.mobileclip import (
    INPUT_SIZE,
    MOBILECLIP_ARCH,
    MobileClipClassifier,
)
from backend.app.services.model_service import ModelService

CLASSES = ["compost", "glass", "landfill", "paper", "plastic"]
client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def isolate_custom_model_instances(monkeypatch):
    monkeypatch.setattr(ModelService, "_instance", None)


def jpeg_bytes(color=(90, 140, 60)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (320, 240), color).save(buffer, format="JPEG")
    return buffer.getvalue()


def save_checkpoint(path, threshold, bank_rows=3, metadata=True):
    torch.manual_seed(0)
    model = MobileClipClassifier(len(CLASSES), bank_rows)
    state = model.state_dict()
    state["ood_bank"] = torch.nn.functional.normalize(
        torch.randn(bank_rows, state["ood_bank"].shape[1]), dim=-1
    ).half()
    state["ood_threshold"] = torch.tensor(float(threshold))
    payload = {"model_state_dict": state, "class_names": CLASSES}
    if metadata:
        payload["architecture"] = MOBILECLIP_ARCH
    torch.save(payload, path)
    return path


def test_detects_mobileclip_from_metadata_and_keys(tmp_path):
    with_meta = torch.load(save_checkpoint(tmp_path / "a.pth", 0.0), weights_only=True)
    without_meta = torch.load(
        save_checkpoint(tmp_path / "b.pth", 0.0, metadata=False), weights_only=True
    )
    assert detect_architecture(with_meta) == MOBILECLIP_ARCH
    assert detect_architecture(without_meta) == MOBILECLIP_ARCH


@pytest.mark.parametrize(("threshold", "in_domain"), [(-1.0, True), (1.01, False)])
def test_service_reports_gate_outcome(tmp_path, threshold, in_domain):
    checkpoint = save_checkpoint(tmp_path / "gate.pth", threshold)
    service = ModelService(model_path=checkpoint, device="cpu")
    assert isinstance(service.model, MobileClipClassifier)
    assert service.model.ood_bank.dtype == torch.float32
    assert service.transform(Image.new("RGB", (50, 80))).shape == (
        3,
        INPUT_SIZE,
        INPUT_SIZE,
    )
    result = service.predict(jpeg_bytes())
    assert result["category"] in CLASSES
    assert result["in_domain"] is in_domain
    assert -1.0 <= result["domain_similarity"] <= 1.0


def test_reparameterized_encoder_matches_training_graph():
    torch.manual_seed(0)
    model = MobileClipClassifier(len(CLASSES)).eval()
    x = torch.rand(2, 3, INPUT_SIZE, INPUT_SIZE)
    with torch.inference_mode():
        before = model(x)
        after = model.prepare_for_inference()(x)
    assert torch.allclose(before, after, atol=1e-4)


def test_checkpoint_without_gate_omits_domain_fields(tmp_path):
    checkpoint = save_checkpoint(tmp_path / "nogate.pth", -1.0, bank_rows=0)
    service = ModelService(model_path=checkpoint, device="cpu")
    result = service.predict(jpeg_bytes())
    assert "in_domain" not in result


@pytest.mark.parametrize(
    ("in_domain", "outcome"),
    [(False, "uncertain"), (True, "accepted"), (None, "accepted")],
)
def test_classify_treats_out_of_domain_scans_as_uncertain(
    monkeypatch, in_domain, outcome
):
    prediction = {"category": "plastic", "confidence": 0.97}
    if in_domain is not None:
        prediction["in_domain"] = in_domain
    monkeypatch.setattr(
        ModelService, "predict", lambda self, image, *, check_quality: prediction
    )
    response = client.post(
        "/api/classify", files={"file": ("scan.jpg", jpeg_bytes(), "image/jpeg")}
    )
    assert response.status_code == 200
    assert response.json()["outcome"] == outcome
    assert response.json()["confidence"] == 0.97
