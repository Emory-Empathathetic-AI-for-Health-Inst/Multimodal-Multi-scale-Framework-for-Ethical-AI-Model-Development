import os

import torch
import torch.nn as nn
import torch.nn.functional as F
import timm

# ============================================================
# MODEL DEFINITIONS - EXACT TRAINING ARCHITECTURE
# ============================================================

class UNIEncoder(nn.Module):    
    def __init__(self, model_name="vit_large_patch16_224", pretrained=False, frozen_stages=-1):
        super().__init__()

        self.backbone = timm.create_model(
            model_name, 
            pretrained=pretrained,
            img_size=224
        )

        self.extract_layers = [1, 2, 3, 5, 7, 9, 11]

        if frozen_stages >= 0:
            self._freeze_stages(frozen_stages)

        # Every selected hidden state has the backbone's channel width. Avoid a
        # costly dummy transformer forward during inference model construction.
        self.feature_dims = [self.backbone.num_features] * len(self.extract_layers)
    
    def _freeze_stages(self, frozen_stages):
        if frozen_stages >= 0:
            if hasattr(self.backbone, "patch_embed"):
                self.backbone.patch_embed.eval()
                for param in self.backbone.patch_embed.parameters():
                    param.requires_grad = False
                
            for i in range(frozen_stages):
                if i < len(self.backbone.blocks):
                    block = self.backbone.blocks[i]
                    block.eval()
                    for param in block.parameters():
                        param.requires_grad = False
    
    def _extract_features(self, x):
        B = x.shape[0]
        
        x = self.backbone.patch_embed(x)
        if hasattr(self.backbone, 'cls_token'):
            cls_token = self.backbone.cls_token.expand(B, -1, -1)
            x = torch.cat((cls_token, x), dim=1)
        
        if hasattr(self.backbone, 'pos_embed'):
            x = x + self.backbone.pos_embed
        x = self.backbone.pos_drop(x)
        
        features = []
        for i, block in enumerate(self.backbone.blocks):
            x = block(x)
            if i in self.extract_layers:
                feat = x[:, 1:] if hasattr(self.backbone, 'cls_token') else x
                B, L, C = feat.shape
                H = W = int(L ** 0.5)
                feat_2d = feat.transpose(1, 2).reshape(B, C, H, W)
                features.append(feat_2d)
        
        return features
    
    def forward(self, x):
        return self._extract_features(x)


class CBAM(nn.Module):
    def __init__(self, channels, reduction=8):
        super().__init__()
        self.channel_attention = nn.Sequential(
            nn.AdaptiveAvgPool2d(1),
            nn.Conv2d(channels, max(channels // reduction, 1), 1),
            nn.ReLU(inplace=True),
            nn.Conv2d(max(channels // reduction, 1), channels, 1),
            nn.Sigmoid()
        )
        
        self.spatial_attention = nn.Sequential(
            nn.Conv2d(2, 1, kernel_size=7, padding=3),
            nn.Sigmoid()
        )
    
    def forward(self, x):
        ca = self.channel_attention(x)
        x = x * ca
        
        avg_out = torch.mean(x, dim=1, keepdim=True)
        max_out, _ = torch.max(x, dim=1, keepdim=True)
        sa_input = torch.cat([avg_out, max_out], dim=1)
        sa = self.spatial_attention(sa_input)
        x = x * sa
        
        return x


class AdvancedEdgeDetectionModule(nn.Module):
    def __init__(self, channels):
        super().__init__()
        self.edge_conv1 = nn.Sequential(
            nn.Conv2d(channels, channels // 2, 1),
            nn.BatchNorm2d(channels // 2),
            nn.ReLU(inplace=True)
        )
        
        self.edge_conv_3x3 = nn.Conv2d(channels // 2, channels // 4, kernel_size=3, padding=1, bias=False)
        self.edge_conv_5x5 = nn.Conv2d(channels // 2, channels // 4, kernel_size=5, padding=2, bias=False)
        self.edge_conv_7x7 = nn.Conv2d(channels // 2, channels // 4, kernel_size=7, padding=3, bias=False)
        self.laplacian_conv = nn.Conv2d(channels // 2, channels // 4, kernel_size=3, padding=1, bias=False)
        
        try:
            self._init_edge_kernels()
        except Exception:
            pass
        
        self.edge_fusion = nn.Sequential(
            nn.Conv2d(channels, channels, 3, padding=1),
            nn.BatchNorm2d(channels),
            nn.ReLU(inplace=True),
            nn.Conv2d(channels, channels, 1),
            nn.BatchNorm2d(channels)
        )
    
    def _init_edge_kernels(self):
        sobel_h = torch.tensor([[[-1, -2, -1],
                                 [0, 0, 0],
                                 [1, 2, 1]]], dtype=torch.float32)
        sobel_v = torch.tensor([[[-1, 0, 1],
                                 [-2, 0, 2],
                                 [-1, 0, 1]]], dtype=torch.float32)
        
        if self.edge_conv_3x3.weight.shape[0] > 0:
            for i in range(self.edge_conv_3x3.weight.shape[0]):
                self.edge_conv_3x3.weight.data[i] = sobel_h if i % 2 == 0 else sobel_v
        
        laplacian = torch.tensor([[[0, -1, 0],
                                   [-1, 4, -1],
                                   [0, -1, 0]]], dtype=torch.float32)
        if self.laplacian_conv.weight.shape[0] > 0:
            for i in range(self.laplacian_conv.weight.shape[0]):
                self.laplacian_conv.weight.data[i] = laplacian
    
    def forward(self, x):
        edge_feat = self.edge_conv1(x)
        
        edge_3x3 = self.edge_conv_3x3(edge_feat)
        edge_5x5 = self.edge_conv_5x5(edge_feat)
        edge_7x7 = self.edge_conv_7x7(edge_feat)
        laplacian = self.laplacian_conv(edge_feat)
        
        edge_combined = torch.cat([edge_3x3, edge_5x5, edge_7x7, laplacian], dim=1)
        edge_output = self.edge_fusion(edge_combined)
        
        return edge_output


class ASPPModule(nn.Module):
    def __init__(self, in_channels, out_channels, rates=[3, 6, 12, 18]):
        super().__init__()
        
        self.convs = nn.ModuleList()
        
        self.convs.append(nn.Sequential(
            nn.Conv2d(in_channels, out_channels, 1, bias=False),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(inplace=True)
        ))
        
        for rate in rates:
            self.convs.append(nn.Sequential(
                nn.Conv2d(in_channels, out_channels, 3, padding=rate, dilation=rate, bias=False),
                nn.BatchNorm2d(out_channels),
                nn.ReLU(inplace=True)
            ))
        
        self.global_pool = nn.Sequential(
            nn.AdaptiveAvgPool2d(1),
            nn.Conv2d(in_channels, out_channels, 1, bias=False),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(inplace=True)
        )
        
        # IMPORTANT: +2 because of 1x1 branch + global pooling branch
        self.project = nn.Sequential(
            nn.Conv2d(out_channels * (len(rates) + 2), out_channels, 1, bias=False),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(inplace=True),
            nn.Conv2d(out_channels, out_channels, 3, padding=1, bias=False),
            nn.BatchNorm2d(out_channels),
            nn.ReLU(inplace=True),
            nn.Dropout(0.1)
        )
    
    def forward(self, x):
        res = []
        for conv in self.convs:
            res.append(conv(x))
        
        global_feat = self.global_pool(x)
        global_feat = F.interpolate(global_feat, size=x.shape[-2:], mode='bilinear', align_corners=False)
        res.append(global_feat)
        
        res = torch.cat(res, dim=1)
        return self.project(res)


class PixelShuffleUpsample(nn.Module):
    def __init__(self, in_channels, out_channels, scale_factor=2):
        super().__init__()
        self.conv = nn.Conv2d(in_channels, out_channels * (scale_factor ** 2), 3, padding=1)
        self.pixel_shuffle = nn.PixelShuffle(scale_factor)
        self.bn = nn.BatchNorm2d(out_channels)
        self.relu = nn.ReLU(inplace=True)
    
    def forward(self, x):
        x = self.conv(x)
        x = self.pixel_shuffle(x)
        x = self.bn(x)
        x = self.relu(x)
        return x


class UltraSharpDecoder(nn.Module):
    def __init__(self, encoder_dims, decoder_dim=256, num_classes=1):
        super().__init__()
        
        self.encoder_dims = encoder_dims
        self.decoder_dim = decoder_dim
        
        self.lateral_convs = nn.ModuleList([
            nn.Sequential(
                nn.Conv2d(dim, decoder_dim, 1, bias=False),
                nn.BatchNorm2d(decoder_dim),
                nn.ReLU(inplace=True),
                nn.Conv2d(decoder_dim, decoder_dim, 3, padding=1, bias=False),
                nn.BatchNorm2d(decoder_dim),
                nn.ReLU(inplace=True)
            ) for dim in encoder_dims
        ])
        
        self.cbam_modules = nn.ModuleList([
            CBAM(decoder_dim, reduction=8) for _ in encoder_dims
        ])
        
        self.fpn_convs = nn.ModuleList([
            nn.Sequential(
                nn.Conv2d(decoder_dim, decoder_dim, 3, padding=1, bias=False),
                nn.BatchNorm2d(decoder_dim),
                nn.ReLU(inplace=True),
                nn.Conv2d(decoder_dim, decoder_dim, 3, padding=1, bias=False),
                nn.BatchNorm2d(decoder_dim),
                nn.ReLU(inplace=True),
                nn.Conv2d(decoder_dim, decoder_dim, 3, padding=1, bias=False),
                nn.BatchNorm2d(decoder_dim)
            ) for _ in encoder_dims
        ])
        
        self.refinement_blocks = nn.ModuleList()
        for i in range(len(encoder_dims) - 1):
            self.refinement_blocks.append(
                nn.Sequential(
                    nn.Conv2d(decoder_dim * 2, decoder_dim, 3, padding=1, bias=False),
                    nn.BatchNorm2d(decoder_dim),
                    nn.ReLU(inplace=True),
                    nn.Conv2d(decoder_dim, decoder_dim, 3, padding=1, bias=False),
                    nn.BatchNorm2d(decoder_dim),
                    nn.ReLU(inplace=True),
                    nn.Conv2d(decoder_dim, decoder_dim, 3, padding=1, bias=False),
                    nn.BatchNorm2d(decoder_dim),
                    nn.ReLU(inplace=True),
                    nn.Conv2d(decoder_dim, decoder_dim, 1, bias=False),
                    nn.BatchNorm2d(decoder_dim)
                )
            )
        
        self.edge_modules = nn.ModuleList([
            AdvancedEdgeDetectionModule(decoder_dim) for _ in range(4)
        ])
        
        self.aspp = ASPPModule(decoder_dim, decoder_dim, rates=[3, 6, 12, 18])
        self.pixel_shuffle_up = PixelShuffleUpsample(decoder_dim, decoder_dim)
        
        self.deep_sup_heads = nn.ModuleList([
            nn.Sequential(
                nn.Conv2d(decoder_dim, decoder_dim // 2, 3, padding=1),
                nn.BatchNorm2d(decoder_dim // 2),
                nn.ReLU(inplace=True),
                nn.Conv2d(decoder_dim // 2, num_classes, 1)
            ) for _ in range(len(encoder_dims) - 1)
        ])
        
        # IMPORTANT: this is the exact original head from training
        self.seg_head = nn.Sequential(
            nn.Conv2d(decoder_dim, decoder_dim, 3, padding=1, bias=False),
            nn.BatchNorm2d(decoder_dim),
            nn.ReLU(inplace=True),

            nn.Conv2d(decoder_dim, decoder_dim // 2, 3, padding=1, bias=False),
            nn.BatchNorm2d(decoder_dim // 2),
            nn.ReLU(inplace=True),

            nn.Conv2d(decoder_dim // 2, decoder_dim // 4, 3, padding=1, bias=False),
            nn.BatchNorm2d(decoder_dim // 4),
            nn.ReLU(inplace=True),

            nn.Conv2d(decoder_dim // 4, decoder_dim // 8, 3, padding=1, bias=False),
            nn.BatchNorm2d(decoder_dim // 8),
            nn.ReLU(inplace=True),

            nn.Conv2d(decoder_dim // 8, decoder_dim // 16, 3, padding=1, bias=False),
            nn.BatchNorm2d(decoder_dim // 16),
            nn.ReLU(inplace=True),

            nn.Conv2d(decoder_dim // 16, num_classes, 1)
        )
        
    def forward(self, encoder_features, return_deep_sup=False):
        lateral_features = []
        for i, feat in enumerate(encoder_features):
            lateral_feat = self.lateral_convs[i](feat)
            lateral_feat = self.cbam_modules[i](lateral_feat)
            lateral_features.append(lateral_feat)

        fpn_features = []
        for i in range(len(lateral_features) - 1, -1, -1):
            if i == len(lateral_features) - 1:
                fpn_feat = lateral_features[i]
            else:
                upsampled = F.interpolate(
                    fpn_features[-1], 
                    size=lateral_features[i].shape[-2:],
                    mode='bilinear', 
                    align_corners=False
                )
                fpn_feat = lateral_features[i] + upsampled
            
            refined = self.fpn_convs[i](fpn_feat)
            fpn_feat = F.relu(refined + fpn_feat)
            fpn_features.append(fpn_feat)
        
        fpn_features = fpn_features[::-1]

        current_feat = fpn_features[-1]
        deep_sup_outputs = []
        edge_idx = 0
        
        for i in range(len(fpn_features) - 2, -1, -1):
            upsampled = F.interpolate(
                current_feat,
                size=fpn_features[i].shape[-2:],
                mode='bilinear',
                align_corners=False
            )
            
            fused = torch.cat([upsampled, fpn_features[i]], dim=1)
            refined = self.refinement_blocks[len(fpn_features) - 2 - i](fused)
            current_feat = F.relu(refined + upsampled)
            
            if edge_idx < len(self.edge_modules):
                edge_feat = self.edge_modules[edge_idx](current_feat)
                current_feat = current_feat + 0.5 * edge_feat
                edge_idx += 1
            
            if return_deep_sup and i < len(self.deep_sup_heads):
                deep_sup_outputs.append(self.deep_sup_heads[i](current_feat))
        
        current_feat = self.aspp(current_feat)
        
        if current_feat.shape[-1] < 56:
            current_feat = self.pixel_shuffle_up(current_feat)
        
        seg_logits = self.seg_head(current_feat)
        
        if return_deep_sup:
            return seg_logits, deep_sup_outputs
        return seg_logits


class UNISegmentationModel(nn.Module):
    def __init__(self, uni_model_path=None, decoder_dim=256, num_classes=1, frozen_stages=-1):
        super().__init__()
        
        self.encoder = UNIEncoder(
            model_name="vit_large_patch16_224",
            pretrained=False,
            frozen_stages=frozen_stages
        )
        
        if uni_model_path and os.path.exists(uni_model_path):
            print(f"Loading UNI weights from {uni_model_path}")
            uni_weights = torch.load(uni_model_path, map_location='cpu')
            self.encoder.backbone.load_state_dict(uni_weights, strict=False)
        
        self.decoder = UltraSharpDecoder(
            encoder_dims=self.encoder.feature_dims,
            decoder_dim=decoder_dim,
            num_classes=num_classes
        )
        
        self.input_size = 224
        
    def forward(self, x, return_deep_sup=False):
        original_size = x.shape[-2:]
        
        if x.shape[-2:] != (self.input_size, self.input_size):
            x_resized = F.interpolate(x, size=(self.input_size, self.input_size), 
                                      mode='bilinear', align_corners=False)
        else:
            x_resized = x
        
        encoder_features = self.encoder(x_resized)
        
        if return_deep_sup:
            seg_logits, deep_sup_outputs = self.decoder(encoder_features, return_deep_sup=True)
        else:
            seg_logits = self.decoder(encoder_features)
        
        if seg_logits.shape[-2:] != original_size:
            seg_logits = F.interpolate(seg_logits, size=original_size, 
                                       mode='bilinear', align_corners=False)
        
        if return_deep_sup:
            deep_sup_resized = []
            for ds_out in deep_sup_outputs:
                ds_out_resized = F.interpolate(ds_out, size=original_size, 
                                               mode='bilinear', align_corners=False)
                deep_sup_resized.append(ds_out_resized)
            return seg_logits, deep_sup_resized
        
        return seg_logits


def load_model_for_inference(model_path, device, uni_model_path=None):
    # Construct on meta to avoid allocating random weights before loading the
    # large trained checkpoint. The legacy checkpoint format is not mmap-able,
    # so assign its tensors directly into the meta model to avoid a second copy.
    original_linspace = torch.linspace

    def cpu_linspace(*args, **kwargs):
        kwargs["device"] = "cpu"
        return original_linspace(*args, **kwargs)

    torch.linspace = cpu_linspace
    try:
        with torch.device("meta"):
            model = UNISegmentationModel(
                uni_model_path=uni_model_path, decoder_dim=256, num_classes=1
            )
    finally:
        torch.linspace = original_linspace

    checkpoint = torch.load(model_path, map_location="cpu", weights_only=False)

    if isinstance(checkpoint, dict) and "model_state_dict" in checkpoint:
        state_dict = checkpoint["model_state_dict"]
    else:
        state_dict = checkpoint

    model.load_state_dict(state_dict, strict=True, assign=True)
    del state_dict, checkpoint
    model = model.to(device)
    model.eval()
    print(f"Loaded checkpoint: {model_path}")
    return model

