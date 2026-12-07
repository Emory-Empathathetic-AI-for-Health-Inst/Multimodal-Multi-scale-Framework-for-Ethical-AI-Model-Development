import torch
from torchstain.torch.utils import cov, percentile


class BatchedMacenkoNormalizer:
    """
    TorchStain-compatible Macenko normalization with batched CUDA operations.

    fit:
        [3,H,W]

    normalize:
        [B,3,H,W] -> [B,H,W,3]

    G1 vectorizes fixed-size GPU work while preserving TorchStain's
    per-image transparency filtering and percentile implementation.
    """

    def __init__(self, device="cuda"):
        self.device = torch.device(device)

        self.HERef = torch.tensor(
            [
                [0.5626, 0.2159],
                [0.7201, 0.8012],
                [0.4062, 0.5581],
            ],
            dtype=torch.float32,
            device=self.device,
        )

        self.maxCRef = torch.tensor(
            [1.9705, 1.0308],
            dtype=torch.float32,
            device=self.device,
        )

    @staticmethod
    def _single_compute_matrices(I, Io, alpha, beta):
        """
        Exact TorchStain-style calculation used for reference fitting.
        """
        I = I.permute(1, 2, 0)

        OD = -torch.log(
            (I.reshape(-1, I.shape[-1]).float() + 1) / Io
        )

        ODhat = OD[
            ~torch.any(OD < beta, dim=1)
        ]

        if ODhat.shape[0] < 2:
            raise RuntimeError(
                "Not enough non-transparent pixels for Macenko."
            )

        _, eigvecs = torch.linalg.eigh(
            cov(ODhat.T)
        )

        eigvecs = eigvecs[:, [1, 2]]

        That = torch.matmul(ODhat, eigvecs)

        phi = torch.atan2(
            That[:, 1],
            That[:, 0],
        )

        minPhi = percentile(phi, alpha)
        maxPhi = percentile(phi, 100 - alpha)

        vMin = torch.matmul(
            eigvecs,
            torch.stack(
                (
                    torch.cos(minPhi),
                    torch.sin(minPhi),
                )
            ),
        ).unsqueeze(1)

        vMax = torch.matmul(
            eigvecs,
            torch.stack(
                (
                    torch.cos(maxPhi),
                    torch.sin(maxPhi),
                )
            ),
        ).unsqueeze(1)

        HE = torch.where(
            vMin[0] > vMax[0],
            torch.cat((vMin, vMax), dim=1),
            torch.cat((vMax, vMin), dim=1),
        )

        Y = OD.T

        C = torch.linalg.lstsq(
            HE,
            Y,
        )[0]

        maxC = torch.stack(
            [
                percentile(C[0], 99),
                percentile(C[1], 99),
            ]
        )

        return HE, C, maxC

    def fit(self, I, Io=240, alpha=1, beta=0.15):
        I = I.to(
            self.device,
            non_blocking=True,
        )

        HE, _, maxC = self._single_compute_matrices(
            I,
            Io,
            alpha,
            beta,
        )

        self.HERef = HE
        self.maxCRef = maxC

    @staticmethod
    def _batched_od_and_covariance(I, Io, beta):
        """
        Vectorized:
            RGB -> OD
            transparency mask
            per-image covariance

        I:
            [B,3,H,W]

        OD:
            [B,N,3]

        valid:
            [B,N]

        covariance:
            [B,3,3]
        """
        B, C, H, W = I.shape

        pixels = (
            I.permute(0, 2, 3, 1)
            .reshape(B, H * W, C)
            .float()
        )

        OD = -torch.log(
            (pixels + 1) / Io
        )

        valid = ~torch.any(
            OD < beta,
            dim=2,
        )

        counts = valid.sum(dim=1)

        if torch.any(counts < 2):
            bad = torch.where(counts < 2)[0].tolist()
            raise RuntimeError(
                "Not enough non-transparent pixels for "
                f"Macenko in batch indices {bad}"
            )

        # Compute exactly the covariance of the valid OD pixels without
        # padding/duplicating them.
        weights = valid.to(OD.dtype)

        sums = (
            OD * weights.unsqueeze(-1)
        ).sum(dim=1)

        means = sums / counts.to(OD.dtype).unsqueeze(1)

        centered = OD - means.unsqueeze(1)

        centered = (
            centered
            * weights.unsqueeze(-1)
        )

        covariance = torch.bmm(
            centered.transpose(1, 2),
            centered,
        )

        covariance = covariance / (
            counts.to(OD.dtype) - 1
        ).view(B, 1, 1)

        return OD, valid, covariance

    def normalize(
        self,
        I,
        Io=240,
        alpha=1,
        beta=0.15,
    ):
        """
        Normalize a batch of images.

        Input:
            [B,3,H,W]

        Output:
            [B,H,W,3], uint8
        """
        if I.ndim != 4:
            raise ValueError(
                "Expected [B,3,H,W], "
                f"received {tuple(I.shape)}"
            )

        I = I.to(
            self.device,
            non_blocking=True,
        )

        B, C, H, W = I.shape

        OD, valid, covariance = (
            self._batched_od_and_covariance(
                I,
                Io,
                beta,
            )
        )

        # This is now one batched GPU eigendecomposition:
        # [B,3,3] -> [B,3,3]
        _, eigvecs = torch.linalg.eigh(
            covariance
        )

        eigvecs = eigvecs[:, :, [1, 2]]

        HE_list = []

        # The number of valid tissue pixels differs between images, so
        # preserve TorchStain's exact per-image kthvalue percentile
        # calculation for the stain-angle estimation.
        for i in range(B):
            ODhat_i = OD[i][valid[i]]
            eig_i = eigvecs[i]

            That = torch.matmul(
                ODhat_i,
                eig_i,
            )

            phi = torch.atan2(
                That[:, 1],
                That[:, 0],
            )

            minPhi = percentile(phi, alpha)
            maxPhi = percentile(phi, 100 - alpha)

            vMin = torch.matmul(
                eig_i,
                torch.stack(
                    (
                        torch.cos(minPhi),
                        torch.sin(minPhi),
                    )
                ),
            ).unsqueeze(1)

            vMax = torch.matmul(
                eig_i,
                torch.stack(
                    (
                        torch.cos(maxPhi),
                        torch.sin(maxPhi),
                    )
                ),
            ).unsqueeze(1)

            HE = torch.where(
                vMin[0] > vMax[0],
                torch.cat((vMin, vMax), dim=1),
                torch.cat((vMax, vMin), dim=1),
            )

            HE_list.append(HE)

        # ----------------------------------------------------------
        # G2: batched concentration solve
        # ----------------------------------------------------------
        #
        # HE_batch:
        #     [B,3,2]
        #
        # Y_batch:
        #     [B,3,N]
        #
        # concentrations:
        #     [B,2,N]
        #
        # This replaces B independent torch.linalg.lstsq() launches
        # with one batched CUDA operation.
        HE_batch = torch.stack(
            HE_list,
            dim=0,
        )

        Y_batch = OD.transpose(1, 2)

        concentrations = torch.linalg.lstsq(
            HE_batch,
            Y_batch,
        ).solution

        # TorchStain's 99th percentile is still calculated independently
        # for each image and each stain using its exact kthvalue helper.
        maxC_list = []

        for i in range(B):
            C_i = concentrations[i]

            maxC_i = torch.stack(
                [
                    percentile(C_i[0], 99),
                    percentile(C_i[1], 99),
                ]
            )

            maxC_list.append(maxC_i)

        # [B,2]
        maxC = torch.stack(
            maxC_list,
            dim=0,
        )

        # Per-image concentration scaling.
        scale = (
            self.maxCRef.unsqueeze(0)
            / maxC
        )

        concentrations = (
            concentrations
            * scale.unsqueeze(-1)
        )

        # Reference HE is shared across every image because this is
        # normalization to the same fitted target.
        #
        # [3,2] x [B,2,N] -> [B,3,N]
        normalized_od = torch.einsum(
            "ck,bkn->bcn",
            self.HERef,
            concentrations,
        )

        Inorm = Io * torch.exp(
            -normalized_od
        )

        Inorm = torch.clamp(
            Inorm,
            max=255,
        )

        return (
            Inorm
            .transpose(1, 2)
            .reshape(B, H, W, C)
            .to(torch.uint8)
        )
