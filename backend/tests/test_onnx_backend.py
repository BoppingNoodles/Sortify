"""Unit tests for the ONNX Runtime inference backend, readiness, and headers."""

import io
import subprocess
import sys

from fastapi.testclient import TestClient
from PIL import Image

from backend.app.main import app
from backend.app.services.inference import DEFAULT_MODEL_PATH, ModelService


def _jpeg_bytes(size: tuple[int, int] = (320, 240)) -> bytes:
    img = Image.new("RGB", size, (40, 140, 80))
    img.paste((220, 220, 220), (20, 20, 120, 120))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def test_onnx_and_pytorch_v3_predictions_match():
    payload = _jpeg_bytes()
    ModelService.reset_instance()
    try:
        onnx_svc = ModelService(model_path=DEFAULT_MODEL_PATH)
        ModelService.reset_instance()
        torch_svc = ModelService(
            model_path=DEFAULT_MODEL_PATH.with_name("sortify_v3.pth")
        )

        onnx_res = onnx_svc.predict(payload)
        torch_res = torch_svc.predict(payload)

        assert onnx_res["category"] == torch_res["category"]
        assert abs(onnx_res["confidence"] - torch_res["confidence"]) < 1e-3
        assert onnx_res["in_domain"] == torch_res["in_domain"]
        assert (
            abs(onnx_res["domain_similarity"] - torch_res["domain_similarity"]) < 1e-3
        )
    finally:
        ModelService.reset_instance()


def test_deferred_load_and_warmup():
    ModelService.reset_instance()
    try:
        svc = ModelService(model_path=DEFAULT_MODEL_PATH, defer_load=True)
        assert svc.model is None
        svc.ensure_loaded()
        assert svc.model is not None
        assert svc.backend_name == "onnx"
        svc.warmup()
        res = svc.predict(_jpeg_bytes())
        assert res["is_mock"] is False
        assert res["model_version"] == "sortify_v3"
    finally:
        ModelService.reset_instance()


def test_readiness_and_classify_telemetry_headers():
    with TestClient(app) as client:
        ready = client.get("/health/ready")
        assert ready.status_code == 200
        body = ready.json()
        assert body["status"] == "ready"
        assert body["model_loaded"] is True
        assert body["backend"] == "onnx"

        res = client.post(
            "/api/classify",
            files={"file": ("scan.jpg", _jpeg_bytes(), "image/jpeg")},
            headers={"Origin": "http://localhost:8081"},
        )
        assert res.status_code == 200
        assert float(res.headers["X-Inference-Ms"]) >= 0.0
        assert res.headers["X-Model-Version"] == "sortify_v3"
        exposed = res.headers.get("access-control-expose-headers", "")
        assert "X-Inference-Ms" in exposed
        assert "X-Model-Version" in exposed


def test_readiness_returns_503_when_model_unavailable(monkeypatch):
    from backend.app import main as main_module

    monkeypatch.setattr(main_module.model_service, "model", None)
    monkeypatch.setattr(main_module.model_service, "_load_attempted", True)
    with TestClient(app) as client:
        ready = client.get("/health/ready")
    assert ready.status_code == 503
    assert ready.json()["status"] == "unavailable"


def test_onnx_import_does_not_require_torch():
    code = (
        "import sys; "
        "from backend.app.services.inference import ModelService; "
        "s = ModelService(); "
        "assert s.backend_name == 'onnx'; "
        "assert 'torch' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_torch_backend_works_when_onnxruntime_is_absent():
    import os

    code = (
        "import sys; "
        "sys.modules['onnxruntime'] = None; "
        "from backend.app.services.inference import ModelService; "
        "s = ModelService(); "
        "assert s.backend_name == 'torch'; "
        "assert s.model is not None"
    )
    env = {**os.environ, "INFERENCE_BACKEND": "torch"}
    env.pop("MODEL_PATH", None)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_torch_backend_setting_defaults_model_path_to_pth(monkeypatch):
    from backend.app.config import DEFAULT_TORCH_MODEL_PATH, Settings

    monkeypatch.delenv("MODEL_PATH", raising=False)
    cfg = Settings(INFERENCE_BACKEND="torch", _env_file=None)
    assert cfg.MODEL_PATH == str(DEFAULT_TORCH_MODEL_PATH)
