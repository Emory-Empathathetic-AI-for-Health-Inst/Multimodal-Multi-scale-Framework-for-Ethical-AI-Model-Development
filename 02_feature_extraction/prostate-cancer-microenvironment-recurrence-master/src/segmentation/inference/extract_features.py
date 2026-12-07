import argparse
import json
import os
from pathlib import Path

import h5py
import numpy as np
import timm
import torch
from huggingface_hub import hf_hub_download
from PIL import Image, UnidentifiedImageError
from timm.data import resolve_data_config
from timm.data.transforms_factory import create_transform
from torch.utils.data import DataLoader, Dataset
from tqdm import tqdm


def get_args():
    parser = argparse.ArgumentParser(description="UNI2-h Feature Extraction")
    parser.add_argument(
        "--token", type=str, default=None,
        help="Hugging Face token. If omitted, uses the HF_TOKEN environment variable.",
    )
    parser.add_argument("--batch_size", type=int, default=64)
    parser.add_argument("--num_workers", type=int, default=0)
    parser.add_argument(
        "--data_dir", required=True,
        help="Directory containing the normalized patches",
    )
    parser.add_argument("--output_path", required=True, help="Output H5 file")
    return parser.parse_args()


class PatchDataset(Dataset):
    def __init__(self, root_dir, transform=None, indices=None):
        self.root_dir = root_dir
        self.transform = transform
        self.image_paths = sorted(
            os.path.join(root_dir, filename)
            for filename in os.listdir(root_dir)
            if filename.lower().endswith((".png", ".jpg", ".jpeg"))
        )
        self.indices = list(range(len(self.image_paths))) if indices is None else list(indices)

    def __len__(self):
        return len(self.indices)

    def __getitem__(self, item_idx):
        idx = self.indices[item_idx]
        img_path = self.image_paths[idx]
        try:
            image = Image.open(img_path).convert("RGB")
            if self.transform:
                image = self.transform(image)
            return {"image": image, "filename": os.path.basename(img_path), "index": idx}
        except (UnidentifiedImageError, OSError, ValueError):
            return None


def collate_fn_safe(batch):
    batch = [item for item in batch if item is not None]
    if not batch:
        return None
    return torch.utils.data.dataloader.default_collate(batch)


def extract(args):
    token = args.token or os.environ.get("HF_TOKEN")
    if not token:
        try:
            from huggingface_hub import get_token
            token = get_token()
        except ImportError:
            token = None
    if not token:
        raise ValueError("Provide --token, set HF_TOKEN, or authenticate with `hf auth login`")
    os.environ["HF_TOKEN"] = token

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Loading UNI2-h on {device}...")
    timm_kwargs = {
        "img_size": 224, "patch_size": 14, "depth": 24, "num_heads": 24,
        "init_values": 1e-5, "embed_dim": 1536, "mlp_ratio": 5.33334,
        "num_classes": 0, "no_embed_class": True,
        "mlp_layer": timm.layers.SwiGLUPacked,
        "act_layer": torch.nn.SiLU, "reg_tokens": 8,
        "dynamic_img_size": True,
    }
    model_id = "hf-hub:MahmoodLab/UNI2-h"
    if device.type == "cpu":
        # UNI2-h is large. Build on meta and memory-map the trusted gated
        # checkpoint so CPU inference does not hold a random model, checkpoint,
        # and copied model weights in RAM at the same time. Resolve the repo's
        # small config explicitly, then instantiate its declared timm
        # architecture; timm's hf-hub alias otherwise performs its own online
        # config lookup even when the file is already cached.
        config_path = hf_hub_download(
            repo_id="MahmoodLab/UNI2-h",
            filename="config.json",
            token=token,
        )
        with open(config_path, encoding="utf-8") as config_file:
            hub_config = json.load(config_file)
        architecture = hub_config["architecture"]
        model_pretrained_cfg = hub_config.get("pretrained_cfg", {})
        original_linspace = torch.linspace

        def cpu_linspace(*args, **kwargs):
            kwargs["device"] = "cpu"
            return original_linspace(*args, **kwargs)

        torch.linspace = cpu_linspace
        try:
            with torch.device("meta"):
                model = timm.create_model(architecture, pretrained=False, **timm_kwargs)
        finally:
            torch.linspace = original_linspace

        checkpoint_path = hf_hub_download(
            repo_id="MahmoodLab/UNI2-h",
            filename="pytorch_model.bin",
            token=token,
        )
        state_dict = torch.load(
            checkpoint_path, map_location="cpu", weights_only=False, mmap=True
        )
        model.load_state_dict(state_dict, strict=True, assign=True)
        del state_dict
    else:
        model = timm.create_model(model_id, pretrained=True, **timm_kwargs)
        model_pretrained_cfg = model.pretrained_cfg
    transform = create_transform(
        **resolve_data_config(model_pretrained_cfg, model=model)
    )
    model.eval().to(device)

    dataset = PatchDataset(args.data_dir, transform=transform)
    output_path = Path(args.output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    partial_path = output_path.with_suffix(output_path.suffix + ".partial")
    string_dtype = h5py.string_dtype(encoding="utf-8")
    if partial_path.exists():
        with h5py.File(partial_path, "r") as existing:
            if existing["embeddings"].shape != (len(dataset.image_paths), 1536):
                raise ValueError(f"Partial embedding file does not match current patch set: {partial_path}")
            missing = np.flatnonzero(~existing["written"][:]).tolist()
        print(f"Resuming embeddings: {len(dataset.image_paths) - len(missing)} patches already complete")
    else:
        with h5py.File(partial_path, "w") as partial:
            partial.create_dataset("embeddings", shape=(len(dataset.image_paths), 1536), dtype=np.float32)
            partial.create_dataset("filenames", shape=(len(dataset.image_paths),), dtype=string_dtype)
            partial.create_dataset("written", data=np.zeros(len(dataset.image_paths), dtype=np.bool_))
            partial.attrs["model"] = "MahmoodLab/UNI2-h"
        missing = list(range(len(dataset.image_paths)))
    dataset.indices = missing
    dataloader = DataLoader(
        dataset, batch_size=args.batch_size, shuffle=False,
        num_workers=args.num_workers,
        collate_fn=collate_fn_safe,
    )

    with h5py.File(partial_path, "r+") as output_h5, torch.no_grad():
        for batch in tqdm(dataloader, desc="Extracting Features"):
            if batch is None:
                continue
            indices = batch["index"].cpu().numpy().astype(np.int64)
            features = model(batch["image"].to(device)).cpu().numpy().astype(np.float32)
            output_h5["embeddings"][indices] = features
            output_h5["filenames"][indices] = batch["filename"]
            output_h5["written"][indices] = True
            output_h5.flush()

        written = output_h5["written"][:]
        if not written.all():
            absent = int((~written).sum())
            raise ValueError(f"Could not embed {absent} unreadable patches; progress remains in {partial_path}")
        del output_h5["written"]
        output_h5.flush()
    os.replace(partial_path, output_path)
    print(f"Successfully saved {len(dataset.image_paths)} features to {output_path}")


if __name__ == "__main__":
    extract(get_args())
