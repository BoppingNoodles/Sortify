"""ONNX Runtime inference backend using Pillow and NumPy without PyTorch."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)


def softmax(logits: np.ndarray, axis: int = -1) -> np.ndarray:
    """Numerically stable NumPy softmax."""
    shifted = logits - np.max(logits, axis=axis, keepdims=True)
    exp = np.exp(shifted)
    return exp / np.sum(exp, axis=axis, keepdims=True)


class OnnxImageTransform:
    """PIL-to-NCHW float32 preprocessor driven by ONNX model metadata."""

    def __init__(self, preprocessing: dict[str, Any] | None = None) -> None:
        spec = preprocessing or {}
        if "resize" in spec and isinstance(spec["resize"], (list, tuple)):
            h, w = int(spec["resize"][0]), int(spec["resize"][1])
            self.input_size = (h, w)
            self.resize_short_edge = None
            self.center_crop = None
        else:
            crop = spec.get("center_crop") or [224, 224]
            self.input_size = (int(crop[0]), int(crop[1]))
            self.resize_short_edge = int(spec.get("resize_short_edge", 256))
            self.center_crop = (int(crop[0]), int(crop[1]))

        mean = spec.get("mean", [0.0, 0.0, 0.0])
        std = spec.get("std", [1.0, 1.0, 1.0])
        self.mean = np.asarray(mean, dtype=np.float32).reshape(1, 1, 3)
        self.std = np.asarray(std, dtype=np.float32).reshape(1, 1, 3)

    def __call__(self, img: Image.Image) -> np.ndarray:
        rgb = img if img.mode == "RGB" else img.convert("RGB")
        if self.resize_short_edge is not None and self.center_crop is not None:
            w, h = rgb.size
            if w <= h:
                new_w = self.resize_short_edge
                new_h = max(1, round(h * (self.resize_short_edge / max(1, w))))
            else:
                new_h = self.resize_short_edge
                new_w = max(1, round(w * (self.resize_short_edge / max(1, h))))
            resized = rgb.resize((new_w, new_h), Image.Resampling.BILINEAR)
            crop_h, crop_w = self.center_crop
            left = max(0, (new_w - crop_w) // 2)
            top = max(0, (new_h - crop_h) // 2)
            processed = resized.crop((left, top, left + crop_w, top + crop_h))
        else:
            target_h, target_w = self.input_size
            processed = rgb.resize((target_w, target_h), Image.Resampling.BILINEAR)

        arr = np.asarray(processed, dtype=np.float32) / np.float32(255.0)
        if np.any(self.mean != 0.0) or np.any(self.std != 1.0):
            arr = (arr - self.mean) / self.std
        return np.ascontiguousarray(np.transpose(arr, (2, 0, 1)), dtype=np.float32)


class OnnxModelRunner:
    """Thin ONNX Runtime CPU wrapper compatible with ModelService."""

    training = False

    def __init__(
        self,
        model_path: Path,
        *,
        threads: int | None = None,
        default_classes: list[str] | None = None,
    ) -> None:
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.inter_op_num_threads = 1
        if threads is not None and threads >= 1:
            options.intra_op_num_threads = threads
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        self.session = ort.InferenceSession(
            str(model_path),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        metadata = self.session.get_modelmeta().custom_metadata_map
        self.architecture = metadata.get("architecture", "onnx")
        self.model_version = metadata.get("model_version") or model_path.stem

        raw_classes = metadata.get("class_names")
        if raw_classes:
            parsed_classes = json.loads(raw_classes)
            if not isinstance(parsed_classes, list) or not all(
                isinstance(c, str) and c.strip() for c in parsed_classes
            ):
                raise ValueError("ONNX class_names metadata must be a list of strings")
            self.class_names = parsed_classes
        elif default_classes:
            self.class_names = list(default_classes)
        else:
            raise ValueError("ONNX model metadata is missing class_names")

        raw_preproc = metadata.get("preprocessing")
        preproc = json.loads(raw_preproc) if raw_preproc else {}
        self.transform = OnnxImageTransform(preproc)

        self.has_ood_gate = metadata.get("has_ood_gate", "false").lower() == "true"
        self.ood_threshold = float(metadata.get("ood_threshold", "-1.0"))

        inputs = self.session.get_inputs()
        if not inputs:
            raise ValueError("ONNX model has no inputs")
        self.input_name = inputs[0].name
        self.output_names = [out.name for out in self.session.get_outputs()]

        logits_out = self.session.get_outputs()[0]
        if (
            len(logits_out.shape) >= 2
            and isinstance(logits_out.shape[1], int)
            and logits_out.shape[1] != len(self.class_names)
        ):
            raise ValueError("ONNX output dimension does not match class_names")

    def predict_batch(
        self, batch_nchw: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray | None, np.ndarray | None]:
        """Run one batched ONNX forward pass and return (logits, similarity, embedding)."""
        outputs = self.session.run(
            self.output_names,
            {self.input_name: np.ascontiguousarray(batch_nchw, dtype=np.float32)},
        )
        if len(outputs) >= 3:
            logits, similarity, embedding = outputs[0], outputs[1], outputs[2]
            return (
                logits,
                similarity if self.has_ood_gate else None,
                embedding,
            )
        return outputs[0], None, None

    def warmup(self) -> None:
        """Allocate ONNX Runtime buffers before live traffic."""
        h, w = self.transform.input_size
        dummy = np.zeros((1, 3, h, w), dtype=np.float32)
        self.predict_batch(dummy)
