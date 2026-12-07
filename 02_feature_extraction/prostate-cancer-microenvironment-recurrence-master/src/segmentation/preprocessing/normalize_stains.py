"""Normalize flat patch directories with batched compute and parallel image I/O."""
from __future__ import annotations

import argparse
import os
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import torch
import torchstain
from PIL import Image
from tqdm import tqdm

try:
    from .batched_macenko import BatchedMacenkoNormalizer
except ImportError:  # Support direct execution as a pipeline child script.
    from batched_macenko import BatchedMacenkoNormalizer


IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")


def read_image(path: str) -> torch.Tensor:
    """Read an RGB image into a CHW float tensor with values in [0, 255]."""
    bgr = cv2.imread(path)
    if bgr is None:
        raise ValueError(f"Could not decode image: {path}")
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    return torch.from_numpy(np.ascontiguousarray(rgb)).permute(2, 0, 1).float()


def save_image(item, compress_level: int) -> None:
    path, array = item
    image = Image.fromarray(array)
    if os.path.splitext(path)[1].lower() == ".png":
        image.save(path, compress_level=compress_level)
    else:
        image.save(path)


def _array_from_torchstain(normalizer, image: torch.Tensor, device) -> np.ndarray:
    normalized, _, _ = normalizer.normalize(
        I=image.to(device, non_blocking=True),
        stains=True,
    )
    return normalized.detach().cpu().numpy().astype(np.uint8, copy=False)


def run_stain_normalization(
    base_dir,
    target_path,
    batch_size: int = 8,
    workers: int = 4,
    compress_level: int = 0,
):
    if batch_size < 1 or workers < 1:
        raise ValueError("batch_size and workers must be at least 1")
    if not 0 <= compress_level <= 9:
        raise ValueError("compress_level must be between 0 and 9")
    if not os.path.isdir(base_dir):
        raise NotADirectoryError(f"Patch directory does not exist: {base_dir}")
    if not os.path.isfile(target_path):
        raise FileNotFoundError(f"Reference patch not found: {target_path}")

    reference = read_image(str(target_path))
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    use_batched_gpu = device.type == "cuda"
    print(f"Using device: {device}")
    print(f"Batch size: {batch_size}; image I/O workers: {workers}")

    if use_batched_gpu:
        print(f"GPU: {torch.cuda.get_device_name(device)}")
        normalizer = BatchedMacenkoNormalizer(device=device)
        normalizer.fit(reference.to(device))
        torch.cuda.reset_peak_memory_stats(device)
        fallback_normalizer = None
    else:
        # Preserve the pipeline's existing TorchStain implementation on CPU.
        normalizer = torchstain.normalizers.MacenkoNormalizer(backend="torch")
        normalizer.fit(reference)
        fallback_normalizer = None

    image_files = sorted(
        os.path.join(base_dir, name)
        for name in os.listdir(base_dir)
        if name.lower().endswith(IMAGE_SUFFIXES)
    )
    print(f"Found {len(image_files)} images in {base_dir}")

    successful = 0
    skipped = 0
    progress = tqdm(total=len(image_files), desc="Normalizing", unit="patch")

    with ThreadPoolExecutor(max_workers=workers) as executor, torch.inference_mode():
        for start in range(0, len(image_files), batch_size):
            paths = image_files[start:start + batch_size]
            read_futures = [executor.submit(read_image, path) for path in paths]
            valid_paths, tensors = [], []
            for path, future in zip(paths, read_futures):
                try:
                    tensors.append(future.result())
                    valid_paths.append(path)
                except Exception as exc:
                    print(f"Skipping {os.path.basename(path)} during read: {exc}")
                    skipped += 1
                    progress.update(1)

            if not tensors:
                continue

            normalized_arrays = []
            if use_batched_gpu:
                try:
                    batch = torch.stack(tensors, dim=0).to(device, non_blocking=True)
                    normalized = normalizer.normalize(batch)
                    normalized_arrays = normalized.cpu().numpy().astype(np.uint8, copy=False)
                except Exception as exc:
                    # One atypical patch should not discard the rest of its batch.
                    print(
                        f"Batched normalization failed near "
                        f"{os.path.basename(valid_paths[0])}; retrying patches individually: {exc}"
                    )
                    if fallback_normalizer is None:
                        fallback_normalizer = torchstain.normalizers.MacenkoNormalizer(
                            backend="torch"
                        )
                        fallback_normalizer.fit(reference.to(device))
                    for path, tensor in zip(valid_paths, tensors):
                        try:
                            normalized_arrays.append(
                                _array_from_torchstain(fallback_normalizer, tensor, device)
                            )
                        except Exception as single_exc:
                            print(
                                f"Skipping {os.path.basename(path)} during normalization: "
                                f"{single_exc}"
                            )
                            normalized_arrays.append(None)
            else:
                for path, tensor in zip(valid_paths, tensors):
                    try:
                        normalized_arrays.append(
                            _array_from_torchstain(normalizer, tensor, device)
                        )
                    except Exception as exc:
                        print(f"Skipping {os.path.basename(path)} during normalization: {exc}")
                        normalized_arrays.append(None)

            write_items = [
                (path, array)
                for path, array in zip(valid_paths, normalized_arrays)
                if array is not None
            ]
            write_futures = [
                executor.submit(save_image, item, compress_level)
                for item in write_items
            ]
            for (path, _), future in zip(write_items, write_futures):
                try:
                    future.result()
                    successful += 1
                except Exception as exc:
                    print(f"Skipping {os.path.basename(path)} during write: {exc}")
                    skipped += 1

            failed_normalizations = len(normalized_arrays) - len(write_items)
            skipped += failed_normalizations
            progress.update(len(valid_paths))

    progress.close()
    print("Normalization complete.")
    print(f"Successfully normalized: {successful}")
    print(f"Skipped: {skipped}")
    if use_batched_gpu:
        peak_gib = torch.cuda.max_memory_allocated(device) / 1024**3
        print(f"Peak GPU memory: {peak_gib:.2f} GiB")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Normalize a flat patch directory in place with Macenko normalization."
    )
    parser.add_argument("--data-dir", required=True)
    parser.add_argument(
        "--reference-patch",
        default="./data/reference/reference-patch.png",
    )
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument(
        "--compress-level",
        type=int,
        default=0,
        help="PNG compression level (0 is faster and writes larger files; 9 is smaller/slower).",
    )
    arguments = parser.parse_args()
    run_stain_normalization(
        arguments.data_dir,
        arguments.reference_patch,
        batch_size=arguments.batch_size,
        workers=arguments.workers,
        compress_level=arguments.compress_level,
    )
