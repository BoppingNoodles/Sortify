"""Distill sortify_v3 teacher logits into a commercial-license-clean student model.

The resulting student checkpoint uses permissive ImageNet/torchvision weights
(e.g. MobileNetV2 under BSD-3-Clause) with no MobileCLIP2/apple-amlr weights,
producing a commercially deployable sortify_v4 candidate compatible with
export_onnx.py and ModelService.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from torch import nn
from torch.nn import functional as F
from torch.utils.data import DataLoader, Dataset
from torchvision import models, transforms

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app.services.inference import DEFAULT_CLASSES, decode_image
from backend.app.services.onnx_backend import OnnxModelRunner
from ml.scripts.dataset import IMAGENET_MEAN, IMAGENET_STD

DEFAULT_TEACHER = REPO_ROOT / "backend/app/models/sortify_v3.onnx"
DEFAULT_OUTPUT = REPO_ROOT / "ml/models/sortify_v4_student.pth"


def build_student_model(
    arch: str = "mobilenet_v2",
    num_classes: int = len(DEFAULT_CLASSES),
    *,
    pretrained: bool = True,
) -> nn.Module:
    """Create a permissive-license student classifier."""
    if arch == "mobilenet_v2":
        weights = models.MobileNet_V2_Weights.DEFAULT if pretrained else None
        model = models.mobilenet_v2(weights=weights)
        model.classifier[1] = nn.Linear(model.last_channel, num_classes)
        return model
    if arch == "resnet18":
        weights = models.ResNet18_Weights.DEFAULT if pretrained else None
        model = models.resnet18(weights=weights)
        model.fc = nn.Linear(model.fc.in_features, num_classes)
        return model
    raise ValueError(f"Unsupported student architecture: {arch}")


def student_eval_transform() -> transforms.Compose:
    return transforms.Compose(
        [
            transforms.Resize(256),
            transforms.CenterCrop(224),
            transforms.ToTensor(),
            transforms.Normalize(mean=IMAGENET_MEAN, std=IMAGENET_STD),
        ]
    )


def student_train_transform() -> transforms.Compose:
    return transforms.Compose(
        [
            transforms.RandomResizedCrop(224, scale=(0.6, 1.0)),
            transforms.RandomHorizontalFlip(),
            transforms.ColorJitter(0.25, 0.25, 0.2, 0.02),
            transforms.ToTensor(),
            transforms.Normalize(mean=IMAGENET_MEAN, std=IMAGENET_STD),
        ]
    )


def distillation_loss(
    student_logits: torch.Tensor,
    teacher_logits: torch.Tensor,
    targets: torch.Tensor,
    *,
    temperature: float = 2.0,
    alpha: float = 0.5,
) -> torch.Tensor:
    """Combine soft KL teacher distillation with hard cross-entropy supervision."""
    if temperature <= 0:
        raise ValueError("temperature must be positive")
    if not 0.0 <= alpha <= 1.0:
        raise ValueError("alpha must be between 0 and 1")

    ce = F.cross_entropy(student_logits, targets)
    soft_teacher = F.softmax(teacher_logits / temperature, dim=-1)
    log_soft_student = F.log_softmax(student_logits / temperature, dim=-1)
    kl = F.kl_div(log_soft_student, soft_teacher, reduction="batchmean") * (
        temperature**2
    )
    return alpha * kl + (1.0 - alpha) * ce


class CachedTeacherDataset(Dataset):
    """Dataset yielding transformed student tensors, hard labels, and teacher logits."""

    def __init__(
        self,
        samples: list[tuple[Path, int, np.ndarray]],
        transform: transforms.Compose,
    ) -> None:
        self.samples = samples
        self.transform = transform

    def __len__(self) -> int:
        return len(self.samples)

    def __getitem__(self, idx: int) -> tuple[torch.Tensor, int, torch.Tensor]:
        path, label_idx, teacher_logits = self.samples[idx]
        with Image.open(path) as img:
            tensor = self.transform(img.convert("RGB"))
        return tensor, label_idx, torch.from_numpy(teacher_logits)


def _collect_split_files(split_dir: Path) -> list[tuple[Path, int]]:
    items: list[tuple[Path, int]] = []
    for idx, cls in enumerate(DEFAULT_CLASSES):
        cls_dir = split_dir / cls
        if not cls_dir.is_dir():
            continue
        for file_path in sorted(cls_dir.rglob("*")):
            if file_path.is_file() and file_path.suffix.lower() in {
                ".jpg",
                ".jpeg",
                ".png",
                ".webp",
            }:
                items.append((file_path, idx))
    if not items:
        raise ValueError(f"No labeled images found under {split_dir}")
    return items


def compute_teacher_logits(
    teacher_model_path: Path,
    files: list[tuple[Path, int]],
) -> list[tuple[Path, int, np.ndarray]]:
    runner = OnnxModelRunner(teacher_model_path, threads=2)
    cached: list[tuple[Path, int, np.ndarray]] = []
    for path, label_idx in files:
        img = decode_image(path.read_bytes())
        arr = np.expand_dims(runner.transform(img), axis=0)
        logits, _, _ = runner.predict_batch(arr)
        cached.append((path, label_idx, logits[0].astype(np.float32)))
    return cached


def train_distilled_student(
    *,
    teacher_path: Path,
    train_dir: Path,
    val_dir: Path,
    output_path: Path,
    arch: str = "mobilenet_v2",
    epochs: int = 5,
    batch_size: int = 16,
    lr: float = 3e-4,
    temperature: float = 2.0,
    alpha: float = 0.5,
    pretrained: bool = True,
) -> dict:
    train_files = _collect_split_files(train_dir)
    val_files = _collect_split_files(val_dir)

    cached_train = compute_teacher_logits(teacher_path, train_files)
    train_ds = CachedTeacherDataset(cached_train, student_train_transform())
    train_loader = DataLoader(train_ds, batch_size=batch_size, shuffle=True)

    eval_tfm = student_eval_transform()
    student = build_student_model(arch, len(DEFAULT_CLASSES), pretrained=pretrained)
    optimizer = torch.optim.AdamW(student.parameters(), lr=lr, weight_decay=1e-4)

    best_val_acc = -1.0
    best_state = None
    history: list[dict[str, float]] = []

    for epoch in range(1, epochs + 1):
        student.train()
        total_loss = 0.0
        for images, labels, t_logits in train_loader:
            optimizer.zero_grad()
            s_logits = student(images)
            loss = distillation_loss(
                s_logits, t_logits, labels, temperature=temperature, alpha=alpha
            )
            loss.backward()
            optimizer.step()
            total_loss += float(loss.item()) * images.size(0)

        student.eval()
        correct = 0
        with torch.inference_mode():
            for path, label_idx in val_files:
                with Image.open(path) as img:
                    tensor = eval_tfm(img.convert("RGB")).unsqueeze(0)
                pred = int(student(tensor).argmax(dim=1).item())
                correct += int(pred == label_idx)
        val_acc = correct / len(val_files)
        mean_loss = total_loss / len(train_ds)
        history.append({"epoch": epoch, "loss": mean_loss, "val_acc": val_acc})
        if val_acc > best_val_acc:
            best_val_acc = val_acc
            best_state = {
                k: v.detach().cpu().clone() for k, v in student.state_dict().items()
            }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    torch.save(
        {
            "architecture": arch,
            "class_names": list(DEFAULT_CLASSES),
            "model_state_dict": best_state or student.state_dict(),
            "distillation": {
                "teacher": teacher_path.name,
                "temperature": temperature,
                "alpha": alpha,
                "best_val_acc": best_val_acc,
            },
        },
        output_path,
    )
    return {
        "architecture": arch,
        "output": str(output_path),
        "best_val_acc": best_val_acc,
        "history": history,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--teacher", type=Path, default=DEFAULT_TEACHER)
    parser.add_argument(
        "--train-dir", type=Path, default=REPO_ROOT / "data/processed_v2/train"
    )
    parser.add_argument(
        "--val-dir", type=Path, default=REPO_ROOT / "data/processed_v2/val"
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--arch", choices=("mobilenet_v2", "resnet18"), default="mobilenet_v2"
    )
    parser.add_argument("--epochs", type=int, default=5)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--lr", type=float, default=3e-4)
    parser.add_argument("--temperature", type=float, default=2.0)
    parser.add_argument("--alpha", type=float, default=0.5)
    parser.add_argument("--no-pretrained", action="store_true")
    args = parser.parse_args()

    summary = train_distilled_student(
        teacher_path=args.teacher,
        train_dir=args.train_dir,
        val_dir=args.val_dir,
        output_path=args.output,
        arch=args.arch,
        epochs=args.epochs,
        batch_size=args.batch_size,
        lr=args.lr,
        temperature=args.temperature,
        alpha=args.alpha,
        pretrained=not args.no_pretrained,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
