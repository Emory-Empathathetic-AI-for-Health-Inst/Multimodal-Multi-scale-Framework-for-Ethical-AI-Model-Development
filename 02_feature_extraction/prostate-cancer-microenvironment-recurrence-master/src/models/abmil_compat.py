"""Small checkpoint-compatible gated ABMIL implementation for inference."""
from __future__ import annotations

import torch
from torch import nn


class _LinearWrapper(nn.Module):
    """Preserve the `*.module.*` state-dict names used by the trained model."""

    def __init__(self, in_features: int, out_features: int):
        super().__init__()
        self.module = nn.Linear(in_features, out_features)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.module(x)


class GatedAttentionPool(nn.Module):
    def __init__(self, in_dim: int, att_dim: int):
        super().__init__()
        self.fc1 = _LinearWrapper(in_dim, att_dim)
        self.fc_gated = _LinearWrapper(in_dim, att_dim)
        self.fc2 = nn.Linear(att_dim, 1, bias=False)

    def forward(self, x: torch.Tensor, mask: torch.Tensor | None = None):
        hidden = torch.tanh(self.fc1(x)) * torch.sigmoid(self.fc_gated(x))
        logits = self.fc2(hidden).squeeze(-1)
        if mask is not None:
            logits = logits.masked_fill(~mask.bool(), torch.finfo(logits.dtype).min)
        weights = torch.softmax(logits, dim=1)
        pooled = torch.bmm(weights.unsqueeze(1), x).squeeze(1)
        return pooled, logits


class ABMILCompat(nn.Module):
    """Inference form of the torchmil gated ABMIL model in the supplied checkpoint."""

    def __init__(self, in_shape: tuple[int, ...], att_dim: int = 64, gated: bool = True):
        super().__init__()
        if len(in_shape) != 1:
            raise ValueError(f"Expected one-dimensional patch embeddings, got {in_shape}")
        self.pool = GatedAttentionPool(int(in_shape[0]), att_dim)
        self.classifier = _LinearWrapper(int(in_shape[0]), 1)

    def forward(self, x: torch.Tensor, mask: torch.Tensor | None = None, return_att: bool = False):
        pooled, attention_logits = self.pool(x, mask=mask)
        prediction = self.classifier(pooled).squeeze(-1)
        if return_att:
            return prediction, attention_logits
        return prediction
