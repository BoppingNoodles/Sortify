# MobileCLIP2-S0 bin head evaluation

The backend now serves `backend/app/models/sortify_v3.pth`, a frozen MobileCLIP2-S0 image encoder with a linear five-bin head and a nearest-training-photo gate for non-waste scans. On held-out real-world photos it gives more correct recommendations and fewer confident mistakes than the PB50 MobileNetV2 checkpoint (`sortify_v2.pth`). It also accepts fewer non-waste photos. `sortify_v2.pth` stays bundled for rollback (`MODEL_PATH=backend/app/models/sortify_v2.pth`).

## Problem

Field testing showed two failure modes. The PB50 model was sometimes confidently wrong: a paper plate was called plastic at 0.956, and a jerky bag was called paper at 0.955. It was also uncertain on photos it should handle. On the 60 field test photos, PB50 picked the right bin for 66.7% (89.3% on the legacy test set). Fifteen of its 29 uncertain field outcomes were actually correct guesses. Temperature scaling fitted on calibration photos moved field outcomes by only two photos and did not change top-1 accuracy. The gap is in what the network has learned about real phone photos, not only in how its confidence is scaled.

## What was tried

All variants used the frozen PC46/PB50 splits. Choices were made on the calibration cohorts, and the [scan rejection](scan-rejection-evaluation.md) and [field fine-tuning](field-finetune-evaluation.md) cohorts were used for testing.

| Approach | Field test correct / wrong / uncertain | Outcome |
| --- | ---: | --- |
| PB50 MobileNetV2 (bundled) | 25 / 6 / 29 | Baseline |
| PB50 + calibration-fitted temperature | 27 / 6 / 27 | Top-1 unchanged |
| CLIP ViT-B/16 (DFN2B) frozen + linear head | 44 / 5 / 11 | Too large and slow for the 512 MB CPU instance; used as a teacher |
| MobileNetV2 distilled from the ViT-B/16 teacher | 28 / 12 / 20 | Rejected: wrong recommendations doubled |
| **MobileCLIP2-S0 frozen + linear head + gate** | **40 / 7 / 13** | Selected |

The exploratory rows came from scratch scripts and are directional. During that exploration the test cohorts were viewed to compare approaches. The selected pipeline fixes its own head regularization and gate threshold on calibration data only. It was rerun from scratch by [`train_mobileclip_head.py`](../../ml/scripts/train_mobileclip_head.py), which produced every number below. Treat the test results as strong evidence rather than a pristine single-use holdout.

## Model

- **Encoder:** the MobileCLIP2-S0 vision tower (timm `fastvit_mci0`, 11.4M parameters) from `timm/MobileCLIP2-S0-OpenCLIP`, kept frozen at its pretrained weights. It is reparameterized at load time for CPU inference. Input is the decoded photo resized to 256×256 with raw [0, 1] pixels. MobileCLIP2 uses no mean/std normalization; feeding it CLIP-normalized pixels drops it to chance accuracy.
- **Head:** class-balanced logistic regression on L2-normalized embeddings. Training used 2,664 photos, each with one production-preprocessed view and two augmented views. Field-style photos are weighted ×3. The regularization `C = 2.0` was chosen on calibration NLL, with field-style and legacy photos weighted equally.
- **Gate:** the checkpoint stores the 2,664 plain-view training embeddings. A scan whose most similar training photo has cosine similarity below **0.4153** returns `in_domain: false`, and `/api/classify` reports it as `uncertain`. The threshold had to keep calibration non-waste accepts at or below PB50's 8 of 16. Within that limit, it maximizes calibration waste correct minus twice wrong. Ties go first to fewer non-waste accepts, then to the lower threshold. The first run broke ties only by the lower threshold, which left the gate off (threshold −1), so the rule was changed before this rerun. The waste results were identical in both runs.
- **Accept rule:** unchanged. A scan is accepted when top-1 softmax ≥ 0.60 and the gate passes.

## Results

All numbers run both checkpoints through `ModelService.predict` on the original photo bytes with the API's accept rule. Counts are PB50 → v3.

| Test cohort | Photos | Correct | Wrong | Uncertain |
| --- | ---: | ---: | ---: | ---: |
| Field (field_50 + field_105) | 60 | 25 → **40** | 6 → 7 | 29 → 13 |
| New Commons glass and plastic | 24 | 16 → **18** | 4 → 4 | 4 → 2 |
| Legacy test | 484 | 411 → **424** | 29 → **21** | 44 → 39 |
| Online glass and plastic | 40 | 24 → **37** | 4 → **0** | 12 → 3 |
| Printed cups | 10 | 6 → **8** | 2 → **1** | 2 → 1 |
| Paper boundary | 10 | 6 → 6 | 3 → **1** | 1 → 3 |

| Non-waste cohort | Photos | Accepted |
| --- | ---: | ---: |
| New COCO test | 28 | 12 → **3** |
| Previously reviewed COCO | 47 | 18 → **8** |
| Robustness stress test (25 scored, 5 retakes) | 30 | 11 → 11 |

Across all waste test cohorts, wrong recommendations fell from 48 to 34, and correct ones rose from 488 to 533. On top-1 accuracy, v3 was right where PB50 was wrong on 53 photos, versus 23 the other way (exact McNemar p ≈ 0.0008 pooled). Individual small cohorts are not significant on their own (field 11 vs 4, p = 0.12). Field wrong recommendations rose by one photo.

On calibration, field correct rose from 11 to 19 and wrong fell from 3 to 1. Glass and plastic correct rose from 8 to 10, and non-waste accepts fell from 8 to 2 of 16. Legacy calibration was slightly worse: correct 438 → 431, wrong 16 → 21. The improvement is concentrated in real-world photos; studio-style legacy photos are roughly level.

### Reported field failures

| Scan | Truth | PB50 | v3 |
| --- | --- | --- | --- |
| IMG_0651 cup | plastic | correct, 0.75 | correct, 0.996 |
| IMG_0652 cup | plastic | correct, 0.74 | correct, 0.993 |
| IMG_0655 paper plate | paper | wrong (plastic), 0.956 | uncertain (plastic, 0.43) |
| IMG_0656 jerky bag | landfill | wrong (paper), 0.955 | uncertain (paper, 0.58) |

Both confident mistakes now ask for a retake instead of giving a wrong bin. Neither is classified correctly yet. Paper plates and foil-lined snack bags need more labeled field examples.

## Deployment checks

Both checks ran on the backend Docker image, capped at 512 MB RAM with no swap.

| | PB50 (v2) | v3 |
| --- | ---: | ---: |
| Checkpoint size | 9.2 MB | 25.9 MB (fp16 weights) |
| Container memory, idle → peak over 84 scans | 277 → 306 MB | 364 → 388 MB |
| `/api/classify` at 0.5 CPU, median / max (one thread) | 21 / 37 ms | 139 / 189 ms |
| `/api/classify` at 0.1 CPU, median / max | 256 / 471 ms | 1166 / 1564 ms |

No requests failed and the OOM-kill count stayed at 0. The v3 image needs `timm` (now in `backend/requirements.txt`). Headroom under 512 MB drops from about 206 MB to about 124 MB. Keep `INFERENCE_MAX_WORKERS` at 2 on a 512 MB instance.

The latency numbers depend on a separate fix in the same change. The service now caps torch threads at the container's cgroup CPU quota. Before the fix, four threads on a 0.5-CPU quota were throttled: v3 had a 943 ms median and an 8.2 s worst case, near the 10 s inference timeout. v2 at 0.1 CPU had a 765 ms median and a 2.7 s worst case.

## Limitations

- Field-style test cohorts are small (10 to 60 photos), and most are glass and plastic. Paper, compost, and landfill field coverage is thin.
- The stress-test non-waste cohort did not improve (11 → 11 accepted).
- The gate compares against training photos. Correct but unusual waste photos can be marked uncertain, which accounts for the extra uncertain outcomes in the paper-boundary cohort.
- The encoder is frozen. Fine-tuning it on more field photos is the most likely next gain, but it needs a GPU.

## License

The MobileCLIP2-S0 weights are released under the Apple Machine Learning Research Model License Agreement (`apple-amlr`). That agreement permits use only for non-commercial scientific research and academic development. It excludes product development and use in any commercial product or service. `sortify_v3.pth` is a Model Derivative and carries the same restriction. [`backend/app/models/MobileCLIP2-LICENSE.txt`](../../backend/app/models/MobileCLIP2-LICENSE.txt) holds the agreement. The attribution and the list of modifications are in [`backend/app/models/NOTICE`](../../backend/app/models/NOTICE). Both ship in the backend image next to the checkpoint. Any non-research deployment must switch `MODEL_PATH` back to `sortify_v2.pth`, which is not derived from MobileCLIP2.

## Reproduce

Download `open_clip_pytorch_model.bin` from the Hugging Face repo `timm/MobileCLIP2-S0-OpenCLIP` (SHA-256 recorded in the checkpoint as `encoder_weights_sha256`). Populate the PC46 dataset and photo roots as in the [field fine-tuning evaluation](field-finetune-evaluation.md). This run used CPU PyTorch 2.14.0, torchvision 0.29.0, timm 1.0.31, scikit-learn 1.9.1, and seed 42.

```bash
python -m ml.scripts.train_mobileclip_head \
  --encoder-weights path/to/open_clip_pytorch_model.bin \
  --reference backend/app/models/sortify_v2.pth \
  --output backend/app/models/sortify_v3.pth \
  --report-dir data/mobileclip-head
```

The script writes `metrics.json` (copied to [mobileclip_head_metrics.json](mobileclip_head_metrics.json)) and per-photo `test-predictions.csv`. The committed checkpoint has SHA-256 `85f2a778775da7e4bc5074041ec8bca434b322e769fcc648a8c50edcaa9f83a5`.
