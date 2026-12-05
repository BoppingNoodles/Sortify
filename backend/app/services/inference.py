"""Model inference singleton service supporting ONNX Runtime and PyTorch."""

from __future__ import annotations

import io
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError
from PIL.Image import DecompressionBombError

from backend.app.core.config import DEFAULT_MODEL_PATH, settings
from backend.app.services.onnx_backend import (
    OnnxImageTransform,
    OnnxModelRunner,
    softmax,
)
from backend.app.services.photo_quality import get_retake_reason

if TYPE_CHECKING:
    import torch

logger = logging.getLogger(__name__)
Image.MAX_IMAGE_PIXELS = 25_000_000
# Pixels actually decoded after JPEG draft scaling. PNG/WebP cannot be
# drafted, so this bounds their full-resolution decode on the 512 MB instance.
MAX_DECODED_PIXELS = 4_194_304  # 2048 x 2048

CGROUP_CPU_MAX = Path("/sys/fs/cgroup/cpu.max")
MOBILECLIP_ARCH = "mobileclip2_s0"

# Canonical five-bin order for checkpoints without label metadata.
DEFAULT_CLASSES = ["compost", "glass", "landfill", "paper", "plastic"]


@dataclass(frozen=True)
class _CpuDevice:
    type: str = "cpu"

    def __str__(self) -> str:
        return self.type


class ItemPrototypeMatcher:
    """Match an L2-normalized embedding to a fine-grained item inside one bin."""

    def __init__(
        self,
        categories: list[str],
        labels: list[str],
        matrix: np.ndarray,
        threshold: float = 0.45,
    ) -> None:
        self.categories = categories
        self.labels = labels
        self.matrix = matrix.astype(np.float32, copy=False)
        self.threshold = float(threshold)

    @classmethod
    def from_file(cls, path: Path) -> ItemPrototypeMatcher | None:
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            entries = payload.get("prototypes") or []
            if not entries:
                return None
            categories: list[str] = []
            labels: list[str] = []
            vectors: list[list[float]] = []
            for entry in entries:
                cat = str(entry["category"]).strip().lower()
                name = str(entry["item_name"]).strip()
                vec = entry["embedding"]
                if not cat or not name or not isinstance(vec, list) or not vec:
                    continue
                vec_arr = np.asarray(vec, dtype=np.float32)
                if (
                    vec_arr.ndim != 1
                    or not np.isfinite(vec_arr).all()
                    or float(np.linalg.norm(vec_arr)) <= 0.0
                ):
                    continue
                categories.append(cat)
                labels.append(name)
                vectors.append(vec_arr)
            if not vectors:
                return None
            matrix = np.stack(vectors, axis=0)
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            norms = np.where(norms > 0, norms, 1.0)
            matrix = matrix / norms
            return cls(
                categories=categories,
                labels=labels,
                matrix=matrix,
                threshold=float(payload.get("threshold", 0.45)),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Failed to load item prototypes from %s: %s", path, exc)
            return None

    def match(self, embedding: np.ndarray | None, predicted_category: str) -> str:
        if embedding is None or self.matrix.size == 0:
            return predicted_category.title()
        vec = np.asarray(embedding, dtype=np.float32).reshape(-1)
        if vec.shape[0] != self.matrix.shape[1] or not np.isfinite(vec).all():
            return predicted_category.title()
        norm = float(np.linalg.norm(vec))
        if norm <= 0.0:
            return predicted_category.title()
        vec = vec / norm

        target_cat = predicted_category.strip().lower()
        indices = [i for i, cat in enumerate(self.categories) if cat == target_cat]
        if not indices:
            return predicted_category.title()

        scores = self.matrix[indices] @ vec
        best_pos = int(np.argmax(scores))
        best_score = float(scores[best_pos])
        if isfinite(best_score) and best_score >= self.threshold:
            return self.labels[indices[best_pos]]
        return predicted_category.title()


def cpu_quota_threads(cpu_max: Path = CGROUP_CPU_MAX) -> int | None:
    """Whole CPUs allowed by a cgroup v2 quota (at least 1), or None if unlimited."""
    try:
        quota, period = cpu_max.read_text().split()[:2]
        if quota == "max":
            return None
        return max(1, int(int(quota) / int(period)))
    except (OSError, ValueError, ZeroDivisionError):
        return None


def detect_architecture(checkpoint: Any) -> str:
    """Select the network from checkpoint metadata or its state-dict keys."""
    if isinstance(checkpoint, dict):
        arch = checkpoint.get("architecture") or checkpoint.get("base_architecture")
        if arch is not None:
            arch = str(arch).strip().lower()
            if arch in {"mobilenet", "mobilenet_v2"}:
                return "mobilenet_v2"
            if arch in {"resnet18", MOBILECLIP_ARCH}:
                return arch
            raise ValueError(f"Unsupported checkpoint architecture: {arch}")
        state = checkpoint.get(
            "model_state_dict", checkpoint.get("state_dict", checkpoint)
        )
    else:
        state = checkpoint.state_dict()
    if "head.weight" in state and "ood_bank" in state:
        return MOBILECLIP_ARCH
    if "classifier.1.weight" in state:
        return "mobilenet_v2"
    if "fc.weight" in state:
        return "resnet18"
    raise ValueError("Checkpoint does not identify a supported architecture")


def build_model(arch: str, num_classes: int, bank_size: int = 0) -> Any:
    """Build a supported PyTorch architecture without downloading pretrained weights."""
    import torch
    from torchvision import models

    if arch == MOBILECLIP_ARCH:
        from backend.app.services.mobileclip import MobileClipClassifier

        model = MobileClipClassifier(num_classes, bank_size)
    elif arch == "mobilenet_v2":
        model = models.mobilenet_v2(weights=None)
        model.classifier[1] = torch.nn.Linear(model.last_channel, num_classes)
    elif arch == "resnet18":
        model = models.resnet18(weights=None)
        model.fc = torch.nn.Linear(model.fc.in_features, num_classes)
    else:
        raise ValueError(f"Unsupported architecture: {arch}")
    return model


def decode_image(image_bytes: bytes) -> Image.Image:
    """Decode a scan using the production pixel limits and EXIF handling."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as raw_img:
            if raw_img.width <= 0 or raw_img.height <= 0:
                raise ValueError(f"Invalid image dimensions: {raw_img.size}")
            if raw_img.width > 8192 or raw_img.height > 8192:
                raise ValueError("Image dimensions exceed the 8192x8192 limit")
            # Decode JPEGs at a reduced DCT scale (no smaller than 448px).
            raw_img.draft("RGB", (448, 448))
            if raw_img.width * raw_img.height > MAX_DECODED_PIXELS:
                raise ValueError("Image resolution is too large to process")
            raw_img.load()
            try:
                ImageOps.exif_transpose(raw_img, in_place=True)
            except (TypeError, ValueError, OSError):
                pass
            img = raw_img if raw_img.mode == "RGB" else raw_img.convert("RGB")
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
        DecompressionBombError,
    ) as err:
        logger.warning("[INFERENCE] Corrupted or invalid image payload: %s", err)
        raise
    return img


class ModelService:
    """Thread-safe singleton service for loading ONNX/PyTorch weights and executing inference."""

    _instance: ModelService | None = None
    _lock: threading.Lock = threading.Lock()

    def __new__(cls, *args: Any, **kwargs: Any) -> ModelService:  # noqa: PYI034
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        """Reset singleton instance for test isolation."""
        with cls._lock:
            cls._instance = None

    def __init__(
        self,
        model_path: Path | str | None = None,
        class_names: list[str] | None = None,
        device: torch.device | str | None = None,
        *,
        defer_load: bool = False,
    ):
        with self._lock:
            if getattr(self, "_initialized", False):
                return

            self.model_path = Path(
                model_path if model_path is not None else settings.MODEL_PATH
            )
            if not self.model_path.is_absolute():
                self.model_path = Path(__file__).resolve().parents[3] / self.model_path

            self._requested_device = device
            self.device: Any = self._resolve_initial_device(device)
            self.model: Any = None
            self.backend_name: str = "fallback"
            self.model_version: str = (
                getattr(settings, "MODEL_VERSION", None) or self.model_path.stem
            )
            self.class_names = (
                list(class_names) if class_names else list(DEFAULT_CLASSES)
            )
            self.transform: Any = self._initial_transform()
            self.item_matcher: ItemPrototypeMatcher | None = self._load_item_matcher()
            self._load_attempted = False
            self._load_lock = threading.Lock()

            if not defer_load:
                self._load_model()
            self._initialized = True

    def _initial_transform(self) -> Any:
        if self._resolve_backend_mode() == "torch":
            try:
                from torchvision import transforms

                return transforms.Compose(
                    [
                        transforms.Resize((224, 224)),
                        transforms.ToTensor(),
                        transforms.Normalize(
                            mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]
                        ),
                    ]
                )
            except ImportError:
                pass
        return OnnxImageTransform(
            {
                "resize": [224, 224],
                "mean": [0.485, 0.456, 0.406],
                "std": [0.229, 0.224, 0.225],
            }
        )

    def _load_item_matcher(self) -> ItemPrototypeMatcher | None:
        raw_path = getattr(settings, "ITEM_PROTOTYPES_PATH", None)
        if not raw_path:
            return None
        proto_path = Path(raw_path)
        if not proto_path.is_absolute():
            proto_path = Path(__file__).resolve().parents[3] / proto_path
        return ItemPrototypeMatcher.from_file(proto_path)

    def _resolve_backend_mode(self) -> str:
        pref = str(getattr(settings, "INFERENCE_BACKEND", "auto")).strip().lower()
        if pref in {"onnx", "torch"}:
            return pref
        return "onnx" if self.model_path.suffix.lower() == ".onnx" else "torch"

    def _resolve_initial_device(self, device: Any) -> Any:
        if device is not None and not isinstance(device, str):
            return device
        if self._resolve_backend_mode() == "onnx":
            dev_name = str(device).split(":")[0] if device else "cpu"
            return _CpuDevice(dev_name)
        import torch

        if device is not None:
            return torch.device(device)
        return torch.device(
            "cuda"
            if torch.cuda.is_available()
            else "mps"
            if torch.backends.mps.is_available()
            else "cpu"
        )

    def _thread_budget(self, base_threads: int | None = None) -> int:
        raw = base_threads if base_threads is not None else (os.cpu_count() or 1)
        threads = min(4, max(1, raw))
        quota = cpu_quota_threads()
        return min(threads, quota) if quota else threads

    def ensure_loaded(self) -> None:
        """Load the configured model once if deferred during startup."""
        with self._load_lock:
            if self._load_attempted:
                return
            self._load_model()

    def warmup(self) -> None:
        """Warm up runtime buffers so the first scan avoids allocation latency."""
        if self.model is None:
            return
        if isinstance(self.model, OnnxModelRunner):
            self.model.warmup()
            return
        try:
            import torch

            size = getattr(self.transform.transforms[0], "size", (224, 224))
            if isinstance(size, int):
                h = w = size
            else:
                h, w = int(size[0]), int(size[1])
            with torch.no_grad():
                dummy = torch.zeros(1, 3, h, w, device=self.device)
                if hasattr(self.model, "classify"):
                    self.model.classify(dummy)
                else:
                    self.model(dummy)
        except (RuntimeError, ValueError, TypeError, AttributeError, OSError) as exc:
            logger.debug("Model warmup skipped: %s", exc)

    def _load_model(self) -> None:
        """Load ONNX graph or PyTorch checkpoint, falling back gracefully if missing."""
        self._load_attempted = True
        if not self.model_path.exists():
            logger.info(
                "%s not found. Running ModelService in fallback mode.",
                self.model_path,
            )
            self.model = None
            self.backend_name = "fallback"
            return

        if self._resolve_backend_mode() == "onnx":
            self._load_onnx_model()
        else:
            self._load_torch_model()

    def _load_onnx_model(self) -> None:
        try:
            threads = self._thread_budget()
            runner = OnnxModelRunner(
                self.model_path,
                threads=threads,
                default_classes=self.class_names,
            )
            self.class_names = list(runner.class_names)
            self.transform = runner.transform
            self.model = runner
            self.backend_name = "onnx"
            self.model_version = (
                getattr(settings, "MODEL_VERSION", None) or runner.model_version
            )
            logger.info(
                "Loaded ONNX model from %s (threads: %d, classes: %d)",
                self.model_path,
                threads,
                len(self.class_names),
            )
        except (ImportError, OSError, RuntimeError, KeyError, ValueError) as exc:
            logger.warning(
                "Failed to load ONNX model from %s: %s. Running in fallback mode.",
                self.model_path,
                exc,
            )
            self.model = None
            self.backend_name = "fallback"

    def _load_torch_model(self) -> None:
        try:
            import torch
            from torchvision import transforms

            from backend.app.services.mobileclip import (
                MobileClipClassifier,
                mobileclip_transform,
            )
        except ImportError as exc:
            logger.warning(
                "PyTorch dependencies unavailable for %s: %s. Running in fallback mode.",
                self.model_path,
                exc,
            )
            self.model = None
            self.backend_name = "fallback"
            return

        if isinstance(self.device, _CpuDevice):
            self.device = torch.device(self._requested_device or self.device.type)

        if self.device.type == "cpu":
            torch.set_num_threads(self._thread_budget(torch.get_num_threads()))

        self.transform = transforms.Compose(
            [
                transforms.Resize((224, 224)),
                transforms.ToTensor(),
                transforms.Normalize(
                    mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]
                ),
            ]
        )

        try:
            checkpoint = torch.load(self.model_path, map_location=self.device)
            arch = detect_architecture(checkpoint)

            if isinstance(checkpoint, dict):
                if "class_names" in checkpoint:
                    if not isinstance(checkpoint["class_names"], (list, tuple)):
                        raise ValueError("Checkpoint class_names must be a sequence")
                    self.class_names = list(checkpoint["class_names"])
                if "model_state_dict" in checkpoint:
                    state_dict = checkpoint["model_state_dict"]
                elif "state_dict" in checkpoint:
                    state_dict = checkpoint["state_dict"]
                else:
                    state_dict = {
                        k: v
                        for k, v in checkpoint.items()
                        if isinstance(v, torch.Tensor)
                    }
            elif hasattr(checkpoint, "state_dict"):
                state_dict = checkpoint.state_dict()
            else:
                state_dict = checkpoint

            head_key = {
                "mobilenet_v2": "classifier.1.weight",
                "resnet18": "fc.weight",
                MOBILECLIP_ARCH: "head.weight",
            }[arch]
            num_classes = state_dict[head_key].shape[0]
            if (
                num_classes != len(self.class_names)
                or any(
                    not isinstance(name, str) or not name.strip()
                    for name in self.class_names
                )
                or len(set(self.class_names)) != num_classes
            ):
                raise ValueError("Checkpoint labels must match the classifier outputs")
            bank = state_dict.get("ood_bank")
            model = build_model(
                arch, num_classes, bank.shape[0] if bank is not None else 0
            )
            model.load_state_dict(state_dict)
            del checkpoint, state_dict, bank
            if isinstance(model, MobileClipClassifier):
                model.prepare_for_inference()
            model.to(self.device)
            model.eval()
            self.model = model
            self.backend_name = "torch"
            self.model_version = (
                getattr(settings, "MODEL_VERSION", None) or self.model_path.stem
            )
            if arch == MOBILECLIP_ARCH:
                self.transform = mobileclip_transform()
            logger.info(
                "Loaded model weights from %s onto %s (classes: %d)",
                self.model_path,
                self.device,
                num_classes,
            )
        except (ImportError, OSError, RuntimeError, KeyError, ValueError) as exc:
            logger.warning(
                "Failed to load weights from %s: %s. Running in fallback mode.",
                self.model_path,
                exc,
            )
            self.model = None
            self.backend_name = "fallback"

    def predict(
        self, image_bytes: bytes, *, check_quality: bool = False
    ) -> dict[str, Any]:
        """Run inference on uploaded image bytes, or return a retake outcome."""
        start_time = time.perf_counter()

        img = decode_image(image_bytes)
        if check_quality and (reason := get_retake_reason(img)) is not None:
            return {"outcome": "retake", "reason": reason}

        if self.model is None and not self._load_attempted:
            self.ensure_loaded()

        if self.model is None:
            elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)
            logger.info(
                "[INFERENCE] Fallback mock inference completed in %.2fms",
                elapsed_ms,
            )
            return {
                "category": "compost",
                "item_name": "Almond Milk Carton (Scaffold)",
                "confidence": 0.91,
                "alternatives": [
                    {"category": "paper", "confidence": 0.06},
                    {"category": "landfill", "confidence": 0.03},
                ],
                "is_mock": True,
                "latency_ms": elapsed_ms,
                "model_version": self.model_version,
            }

        if isinstance(self.model, OnnxModelRunner):
            return self._predict_onnx(img, start_time)
        return self._predict_torch(img, start_time)

    def _build_prediction_result(
        self,
        *,
        predicted_label: str,
        confidence: float,
        alternatives: list[dict[str, Any]],
        start_time: float,
        embedding_vec: np.ndarray | None,
        nearest_similarity: float | None,
    ) -> dict[str, Any]:
        elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)
        logger.info(
            "[INFERENCE] Predicted %s (%.2f%%) in %.2fms",
            predicted_label,
            confidence * 100,
            elapsed_ms,
        )
        item_name = (
            self.item_matcher.match(embedding_vec, predicted_label)
            if self.item_matcher is not None and embedding_vec is not None
            else predicted_label.title()
        )
        result: dict[str, Any] = {
            "category": predicted_label,
            "item_name": item_name,
            "confidence": round(confidence, 4),
            "alternatives": alternatives,
            "is_mock": False,
            "latency_ms": elapsed_ms,
            "model_version": self.model_version,
        }
        if nearest_similarity is not None:
            result["in_domain"] = bool(
                isfinite(nearest_similarity)
                and nearest_similarity >= float(self.model.ood_threshold)
            )
            result["domain_similarity"] = (
                round(nearest_similarity, 4) if isfinite(nearest_similarity) else 0.0
            )
        return result

    def _predict_onnx(self, img: Image.Image, start_time: float) -> dict[str, Any]:
        batch = np.expand_dims(
            np.asarray(self.transform(img), dtype=np.float32), axis=0
        )
        try:
            logits, similarity, embedding = self.model.predict_batch(batch)
            probabilities = softmax(logits, axis=1)[0]
            if not np.isfinite(probabilities).all():
                raise RuntimeError("Model produced non-finite probabilities")
            if probabilities.shape[0] != len(self.class_names):
                raise RuntimeError("Model outputs do not match checkpoint labels")

            k = min(3, len(self.class_names))
            top_indices = np.argsort(-probabilities)[:k]
            predicted_label = self.class_names[int(top_indices[0])]
            confidence = float(probabilities[int(top_indices[0])])
            alternatives = [
                {
                    "category": self.class_names[int(idx)],
                    "confidence": round(float(probabilities[int(idx)]), 4),
                }
                for idx in top_indices[1:]
            ]
        except (RuntimeError, MemoryError, ValueError) as exc:
            logger.error("[INFERENCE] ONNX forward pass failed: %s", exc)
            raise RuntimeError(f"Inference execution failed: {exc}") from exc

        return self._build_prediction_result(
            predicted_label=predicted_label,
            confidence=confidence,
            alternatives=alternatives,
            start_time=start_time,
            embedding_vec=embedding[0] if embedding is not None else None,
            nearest_similarity=float(similarity[0]) if similarity is not None else None,
        )

    def _predict_torch(self, img: Image.Image, start_time: float) -> dict[str, Any]:
        import torch

        from backend.app.services.mobileclip import MobileClipClassifier

        sample = self.transform(img)
        if isinstance(sample, np.ndarray):
            sample = torch.from_numpy(sample)
        target_device = (
            self.device
            if isinstance(self.device, torch.device)
            else torch.device(str(self.device))
        )
        tensor = sample.unsqueeze(0).to(target_device)

        try:
            with torch.no_grad():
                similarity = None
                embedding_vec: np.ndarray | None = None
                if isinstance(self.model, MobileClipClassifier):
                    emb_tensor = self.model.embed(tensor)
                    outputs = self.model.head(emb_tensor)
                    if self.model.ood_bank.shape[0] > 0:
                        similarity = (
                            (emb_tensor @ self.model.ood_bank.T).max(dim=1).values
                        )
                    embedding_vec = emb_tensor[0].detach().cpu().numpy()
                else:
                    outputs = self.model(tensor)
                probabilities = torch.nn.functional.softmax(outputs, dim=1)[0]
                if not torch.isfinite(probabilities).all().item():
                    raise RuntimeError("Model produced non-finite probabilities")
                if probabilities.shape[0] != len(self.class_names):
                    raise RuntimeError("Model outputs do not match checkpoint labels")
                k = min(3, len(self.class_names))
                topk = torch.topk(probabilities, k)
                top_prob, top_idx = topk.values, topk.indices

                predicted_label = self.class_names[top_idx[0].item()]
                confidence = float(top_prob[0].item())

                alternatives = [
                    {
                        "category": self.class_names[top_idx[i].item()],
                        "confidence": round(float(top_prob[i].item()), 4),
                    }
                    for i in range(1, len(top_idx))
                ]
        except (RuntimeError, MemoryError) as exc:
            del tensor
            if self.device.type == "cuda" and torch.cuda.is_available():
                torch.cuda.empty_cache()
            elif self.device.type == "mps" and hasattr(torch, "mps"):
                torch.mps.empty_cache()
            logger.error("[INFERENCE] Forward pass failed on %s: %s", self.device, exc)
            raise RuntimeError(f"Inference execution failed: {exc}") from exc

        return self._build_prediction_result(
            predicted_label=predicted_label,
            confidence=confidence,
            alternatives=alternatives,
            start_time=start_time,
            embedding_vec=embedding_vec,
            nearest_similarity=float(similarity[0].item())
            if similarity is not None
            else None,
        )


# Global singleton instance; containers can set SORTIFY_DEFER_MODEL_LOAD=1
# so FastAPI lifespan handles loading and warmup after binding the worker.
model_service = ModelService(
    defer_load=os.getenv("SORTIFY_DEFER_MODEL_LOAD", "").strip().lower()
    in {"1", "true", "yes"}
)

__all__ = [
    "DEFAULT_CLASSES",
    "DEFAULT_MODEL_PATH",
    "ModelService",
    "build_model",
    "cpu_quota_threads",
    "detect_architecture",
    "model_service",
]
