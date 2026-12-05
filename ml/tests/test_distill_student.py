"""Unit tests for the commercial-clean student distillation pipeline."""

from pathlib import Path

import pytest
import torch
from PIL import Image

from backend.app.services.inference import DEFAULT_CLASSES, ModelService
from ml.scripts.distill_student import distillation_loss, train_distilled_student


def test_distillation_loss_is_finite_and_differentiable():
    student = torch.randn(4, 5, requires_grad=True)
    teacher = torch.randn(4, 5)
    targets = torch.tensor([0, 1, 2, 3])
    loss = distillation_loss(student, teacher, targets, temperature=2.0, alpha=0.5)
    assert torch.isfinite(loss)
    loss.backward()
    assert student.grad is not None


def test_train_distilled_student_saves_reloadable_checkpoint(tmp_path: Path):
    pytest.importorskip("onnxruntime")
    train_dir = tmp_path / "train"
    val_dir = tmp_path / "val"
    for split_dir in (train_dir, val_dir):
        for idx, cls in enumerate(DEFAULT_CLASSES):
            cls_dir = split_dir / cls
            cls_dir.mkdir(parents=True)
            Image.new("RGB", (64, 64), (idx * 45, 100, 180)).save(
                cls_dir / "sample.jpg"
            )

    teacher_path = (
        Path(__file__).resolve().parents[2] / "backend/app/models/sortify_v3.onnx"
    )
    output_path = tmp_path / "student_v4.pth"
    summary = train_distilled_student(
        teacher_path=teacher_path,
        train_dir=train_dir,
        val_dir=val_dir,
        output_path=output_path,
        arch="mobilenet_v2",
        epochs=1,
        batch_size=2,
        pretrained=False,
    )
    assert output_path.is_file()
    assert 0.0 <= summary["best_val_acc"] <= 1.0

    ModelService.reset_instance()
    try:
        svc = ModelService(model_path=output_path, device="cpu")
        assert svc.model is not None
        assert svc.backend_name == "torch"
        assert svc.class_names == DEFAULT_CLASSES
    finally:
        ModelService.reset_instance()
