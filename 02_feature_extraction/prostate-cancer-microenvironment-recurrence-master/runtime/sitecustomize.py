"""Load conda DLLs for Python 3.8+ on Windows before native extensions import."""

import os
import sys
from pathlib import Path


_dll_directory_handles = []

if os.name == "nt":
    roots = {Path(sys.base_prefix)}
    conda_prefix = os.environ.get("CONDA_PREFIX")
    if conda_prefix:
        roots.add(Path(conda_prefix))
    for root in roots:
        dll_dir = root / "Library" / "bin"
        if dll_dir.is_dir():
            try:
                _dll_directory_handles.append(os.add_dll_directory(str(dll_dir)))
            except (AttributeError, OSError):
                pass

# Optional constrained CPU mode for inference runs on memory-limited Windows
# hosts. Environment variables keep the default pipeline behavior unchanged.
if os.environ.get("BCR_SAFE_CPU_MODE", "").lower() in {"1", "true", "yes"}:
    try:
        import torch

        torch.set_num_threads(max(1, int(os.environ.get("BCR_CPU_THREADS", "4"))))
        torch.set_num_interop_threads(1)
        if os.environ.get("BCR_DISABLE_MKLDNN", "").lower() in {"1", "true", "yes"}:
            torch.backends.mkldnn.enabled = False
    except (ImportError, RuntimeError, ValueError):
        pass
