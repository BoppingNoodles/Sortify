"""MobileCLIP2-S0 image encoder with a linear bin head and a non-waste gate.

The encoder is the MobileCLIP2-S0 vision tower (timm ``fastvit_mci0``) frozen at
its pretrained weights. A linear head over the L2-normalized embedding scores
the five bins. The checkpoint also carries the embeddings of the training photos;
a scan whose nearest training photo is less similar than ``ood_threshold`` is
treated as out of domain so the API reports it as uncertain.
"""

import torch
from torch.nn import functional as F
from torchvision import transforms

MOBILECLIP_ARCH = "mobileclip2_s0"
TIMM_NAME = "fastvit_mci0"
EMBED_DIM = 512
INPUT_SIZE = 256


class MobileClipClassifier(torch.nn.Module):
    """Frozen MobileCLIP2-S0 encoder, linear head, and nearest-neighbour gate."""

    def __init__(self, num_classes: int, bank_size: int = 0) -> None:
        super().__init__()
        import timm

        self.encoder = timm.create_model(
            TIMM_NAME, pretrained=False, num_classes=EMBED_DIM
        )
        self.head = torch.nn.Linear(EMBED_DIM, num_classes)
        self.register_buffer("ood_bank", torch.zeros(bank_size, EMBED_DIM))
        # A threshold of -1 accepts everything (cosine similarity >= -1).
        self.register_buffer("ood_threshold", torch.tensor(-1.0))

    def embed(self, x: torch.Tensor) -> torch.Tensor:
        return F.normalize(self.encoder(x), dim=-1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.head(self.embed(x))

    def classify(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor | None]:
        """Return bin logits and, when a gate is present, nearest-photo similarity."""
        embedding = self.embed(x)
        logits = self.head(embedding)
        if self.ood_bank.shape[0] == 0:
            return logits, None
        return logits, (embedding @ self.ood_bank.T).max(dim=1).values

    def prepare_for_inference(self) -> "MobileClipClassifier":
        """Fold the encoder's training-time branches for faster CPU inference."""
        from timm.utils.model import reparameterize_model

        # inplace avoids holding a deep copy of the encoder on the 512 MB instance.
        self.encoder = reparameterize_model(self.encoder.eval(), inplace=True)
        return self.eval()


def mobileclip_transform() -> transforms.Compose:
    """MobileCLIP2 expects raw [0, 1] RGB pixels.

    The identity Normalize keeps the resize / tensor / normalize layout that
    release tooling reads, and records the real (zero mean, unit std) contract.
    """
    return transforms.Compose(
        [
            transforms.Resize((INPUT_SIZE, INPUT_SIZE)),
            transforms.ToTensor(),
            transforms.Normalize(mean=[0.0, 0.0, 0.0], std=[1.0, 1.0, 1.0]),
        ]
    )


def load_pretrained_encoder(model: MobileClipClassifier, open_clip_weights) -> None:
    """Copy the vision tower from an OpenCLIP MobileCLIP2-S0 checkpoint file."""
    state = torch.load(open_clip_weights, map_location="cpu", weights_only=True)
    prefix = "visual.trunk."
    trunk = {k[len(prefix) :]: v for k, v in state.items() if k.startswith(prefix)}
    model.encoder.load_state_dict(trunk)
