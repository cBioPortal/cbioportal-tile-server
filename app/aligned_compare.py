"""Compare two aligned slides' IHC staining patch by patch.

The viewer sends both slides' serving sources and the alignment it follows
(a 2x3 affine map of left level-0 pixels to right level-0 pixels). A grid of
square patches, each one tile of the left slide, is laid over the left slide's
region (the current view or the whole slide); each patch's centre is mapped
to the right slide and the matching patch is read there, turned by the
alignment's rotation. Both are read from the tile service at about
VIEW_UM_PER_PX (view) or SLIDE_UM_PER_PX (whole slide).

Each patch is separated into hematoxylin and DAB by colour deconvolution
(Ruifrok and Johnston's H-DAB vectors). Tissue is where the optical density
is high enough; within it, DAB is binned into weak, moderate and strong
pixels. A patch's positive fraction is the share of its tissue pixels with
at least weak DAB, and its H-score-like intensity is
100 * (1 * weak + 2 * moderate + 3 * strong) / tissue (0-300). Both are pixel
measures, not nucleus counts.
"""
from __future__ import annotations

import asyncio
import io
import math
from dataclasses import dataclass
from typing import Any

import httpx
import numpy as np
from PIL import Image

# Resolution read: finer for the current view, coarser for the whole slide.
VIEW_UM_PER_PX = 2.0
SLIDE_UM_PER_PX = 4.0
MAX_PATCHES = 36
# Optical density thresholds (sum over RGB for tissue; DAB concentration bins).
TISSUE_OD = 0.3
# Calibrated on MSK slides: 99% of a negative control's tissue pixels stay
# below 0.23, so weak starts at 0.25; Vimentin's median is about 0.65.
DAB_WEAK, DAB_MODERATE, DAB_STRONG = 0.25, 0.5, 1.0
# A patch with less tissue than this is skipped.
MIN_TISSUE_FRACTION = 0.2
# A patch counts as positive at this positive fraction.
PATCH_POSITIVE_FRACTION = 0.05
# The tissue map patches are placed on is read at about this resolution.
TISSUE_MAP_UM_PER_PX = 32.0
# Tile requests in flight at once (the tile service rate-limits per client).
MAX_CONCURRENT_TILES = 8
# A patch this close to a tissue piece's box (left level-0 px) follows its fit,
# as the viewer does.
PIECE_PAD_PX = 2000.0

# Ruifrok & Johnston H-DAB stain vectors (rows: hematoxylin, DAB, residual).
_HDAB = np.array(
    [[0.650, 0.704, 0.286], [0.268, 0.570, 0.776], [0.0, 0.0, 0.0]], dtype=np.float64
)
_HDAB[2] = np.cross(_HDAB[0], _HDAB[1])
_HDAB = _HDAB / np.linalg.norm(_HDAB, axis=1, keepdims=True)
_UNMIX = np.linalg.inv(_HDAB)


@dataclass
class SlideSource:
    slide_id: str
    serving_key: str
    sealed_source: str
    width: int
    height: int
    mpp: float
    max_zoom: int
    tile_size: int
    stain_name: str | None = None


def is_he(stain: str | None) -> bool:
    """H&E has no DAB; its eosin reads as DAB in an H-DAB separation."""
    return bool(stain) and stain.strip().upper().replace(" ", "") in {"H&E", "HE", "H&ERECUT"}


def stain_metrics(rgb: np.ndarray) -> dict[str, float] | None:
    """Tissue fraction, DAB positive fraction and H-score-like intensity of a patch."""
    od = -np.log((rgb.astype(np.float64) + 1.0) / 256.0)
    tissue = od.sum(axis=2) > TISSUE_OD
    tissue_fraction = float(tissue.mean())
    if tissue_fraction < MIN_TISSUE_FRACTION:
        return None
    conc = od.reshape(-1, 3) @ _UNMIX
    dab = conc[:, 1].reshape(tissue.shape)[tissue]
    n = dab.size
    weak = float(((dab >= DAB_WEAK) & (dab < DAB_MODERATE)).sum()) / n
    moderate = float(((dab >= DAB_MODERATE) & (dab < DAB_STRONG)).sum()) / n
    strong = float((dab >= DAB_STRONG).sum()) / n
    return {
        "tissue_fraction": tissue_fraction,
        "positive_fraction": weak + moderate + strong,
        "h_score": 100.0 * (weak + 2 * moderate + 3 * strong),
    }


class TileReader:
    """Reads level images of one slide from the tile service, caching tiles."""

    def __init__(self, client: httpx.AsyncClient, base_url: str, study_id: str, source: SlideSource,
                 limit: asyncio.Semaphore, um_per_px: float):
        self.client, self.base, self.study, self.s = client, base_url.rstrip("/"), study_id, source
        self.limit = limit
        self.down = 2 ** max(0, min(source.max_zoom, round(math.log2(max(um_per_px / source.mpp, 1.0)))))
        self.z = source.max_zoom - int(round(math.log2(self.down)))
        self.cache: dict[tuple[int, int], np.ndarray | None] = {}

    @property
    def um_per_px(self) -> float:
        return self.s.mpp * self.down

    async def _tile(self, tx: int, ty: int) -> np.ndarray | None:
        key = (tx, ty)
        if key not in self.cache:
            params = {"studyId": self.study, "key": self.s.serving_key, "enc": self.s.sealed_source}
            try:
                async with self.limit:
                    response = await self.client.get(f"{self.base}/tiles/zxy/{self.z}/{tx}/{ty}", params=params)
                self.cache[key] = (
                    np.asarray(Image.open(io.BytesIO(response.content)).convert("RGB"))
                    if response.status_code == 200 else None
                )
            except (httpx.HTTPError, OSError):
                # A tile that cannot be read leaves its part of the patch blank.
                self.cache[key] = None
        return self.cache[key]

    async def region(self, x0: float, y0: float, size: int) -> np.ndarray:
        """A size x size crop at this reader's level, top-left (x0, y0) in level pixels."""
        ts = self.s.tile_size
        out = np.full((size, size, 3), 255, np.uint8)
        ix0, iy0 = int(math.floor(x0)), int(math.floor(y0))
        tiles = [(tx, ty) for ty in range(max(0, iy0 // ts), (iy0 + size) // ts + 1)
                 for tx in range(max(0, ix0 // ts), (ix0 + size) // ts + 1)]
        images = await asyncio.gather(*(self._tile(tx, ty) for tx, ty in tiles))
        for (tx, ty), image in zip(tiles, images):
            if image is None:
                continue
            ox, oy = tx * ts - ix0, ty * ts - iy0
            sx0, sy0 = max(0, -ox), max(0, -oy)
            dx0, dy0 = max(0, ox), max(0, oy)
            w = min(image.shape[1] - sx0, size - dx0)
            h = min(image.shape[0] - sy0, size - dy0)
            if w > 0 and h > 0:
                out[dy0:dy0 + h, dx0:dx0 + w] = image[sy0:sy0 + h, sx0:sx0 + w]
        return out


def _spearman(a: np.ndarray, b: np.ndarray) -> float | None:
    if len(a) < 4 or np.ptp(a) == 0 or np.ptp(b) == 0:
        return None
    ra = np.argsort(np.argsort(a)).astype(float)
    rb = np.argsort(np.argsort(b)).astype(float)
    return float(np.corrcoef(ra, rb)[0, 1])


async def compare_aligned(
    *,
    base_url: str,
    study_id: str,
    left: SlideSource,
    right: SlideSource,
    transform: list[float],
    region: tuple[float, float, float, float] | None,
    pieces: list[tuple[tuple[float, float, float, float], list[float]]] | None = None,
    top_k: int = 5,
    timeout: float = 60.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Patch-level DAB positivity on both slides and their concordance.

    `region` is the left slide's area (level-0 x0, y0, x1, y1); None is the
    whole slide. `pieces` are a precomputed alignment's tissue pieces (box
    on the left slide, left -> right map): a patch follows the piece it lies
    in, or the nearest within PIECE_PAD_PX, as pieces move independently on
    the glass; other patches follow `transform`. Returns per-slide
    summaries, concordance and the most discordant patches (rectangles
    normalized 0..1000 to the left slide).
    """
    fits = [(box, [float(v) for v in t]) for box, t in (pieces or [])]

    def fit_at(x: float, y: float) -> tuple[list[float], int | None]:
        best, best_d = None, PIECE_PAD_PX
        for i, ((x0, y0, x1, y1), _) in enumerate(fits):
            dist = math.hypot(max(x0 - x, 0.0, x - x1), max(y0 - y, 0.0, y - y1))
            if dist <= best_d:
                best, best_d = i, dist
        return ([float(v) for v in transform], None) if best is None else (fits[best][1], best)

    limit = asyncio.Semaphore(MAX_CONCURRENT_TILES)
    um_per_px = VIEW_UM_PER_PX if region else SLIDE_UM_PER_PX
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        lr = TileReader(client, base_url, study_id, left, limit, um_per_px)
        rr = TileReader(client, base_url, study_id, right, limit, um_per_px)
        x0, y0, x1, y1 = region or (0.0, 0.0, float(left.width), float(left.height))
        x0, y0 = max(0.0, x0), max(0.0, y0)
        x1, y1 = min(float(left.width), x1), min(float(left.height), y1)
        # Patches are the left slide's tiles at the reader's level (one read each).
        ts = left.tile_size
        step0 = ts * lr.down                             # patch size in left level-0 px
        tx0, ty0 = int(x0 // step0), int(y0 // step0)
        tx1, ty1 = max(tx0, int(math.ceil(x1 / step0)) - 1), max(ty0, int(math.ceil(y1 / step0)) - 1)
        cols, rows = tx1 - tx0 + 1, ty1 - ty0 + 1
        # Only tiles with tissue, from a coarse read of the left slide.
        tm = TileReader(client, base_url, study_id, left, limit, TISSUE_MAP_UM_PER_PX)
        f = tm.down / lr.down                            # coarse px per patch tile, inverted
        map_x0, map_y0 = tx0 * step0 / tm.down, ty0 * step0 / tm.down
        size = int(math.ceil(max(cols, rows) * step0 / tm.down)) + 1
        coarse = await tm.region(map_x0, map_y0, size)
        od = -np.log((coarse.astype(np.float64) + 1.0) / 256.0).sum(axis=2)
        cell = max(1, int(round(ts / f)))
        tissue_tiles = []
        for ty in range(ty0, ty1 + 1):
            for tx in range(tx0, tx1 + 1):
                cx0, cy0 = (tx - tx0) * cell, (ty - ty0) * cell
                block = od[cy0:cy0 + cell, cx0:cx0 + cell]
                if block.size and float((block > TISSUE_OD).mean()) >= 0.3:
                    tissue_tiles.append((tx, ty))
        if len(tissue_tiles) > MAX_PATCHES:
            pick = np.linspace(0, len(tissue_tiles) - 1, MAX_PATCHES).round().astype(int)
            tissue_tiles = [tissue_tiles[i] for i in pick]
        centres = [((tx + 0.5) * step0, (ty + 0.5) * step0) for tx, ty in tissue_tiles]

        patch_um = ts * lr.um_per_px
        right_size = int(round(patch_um / rr.um_per_px))
        crop = int(math.ceil(right_size * 1.5))

        async def one(cx: float, cy: float) -> dict[str, Any] | None:
            lp = await lr.region(cx / lr.down - ts / 2, cy / lr.down - ts / 2, ts)
            lm = stain_metrics(lp)
            if lm is None:
                return None
            (a, b, tx, c, d, ty), piece = fit_at(cx, cy)
            angle = math.degrees(math.atan2(c, a))
            rx, ry = a * cx + b * cy + tx, c * cx + d * cy + ty
            if not (0 <= rx < right.width and 0 <= ry < right.height):
                return None
            big = await rr.region(rx / rr.down - crop / 2, ry / rr.down - crop / 2, crop)
            # Turn the right crop back by the alignment's rotation, then take the middle.
            turned = np.asarray(Image.fromarray(big).rotate(angle, resample=Image.BILINEAR, fillcolor=(255, 255, 255)))
            o = (crop - right_size) // 2
            rp = turned[o:o + right_size, o:o + right_size]
            rm = stain_metrics(rp)
            if rm is None:
                return None
            return {"left_centre": (cx, cy), "right_centre": (rx, ry), "piece": piece, "left": lm, "right": rm}

        results = [r for r in await asyncio.gather(*(one(cx, cy) for cx, cy in centres)) if r]

    he = {"left": is_he(left.stain_name), "right": is_he(right.stain_name)}

    def summary(side: str) -> dict[str, Any]:
        if he[side]:
            return {"patches": len(results), "note": "H&E has no DAB stain; positivity is not measured"}
        if not results:
            return {"patches": 0}
        w = np.array([r[side]["tissue_fraction"] for r in results])
        pos = np.array([r[side]["positive_fraction"] for r in results])
        hs = np.array([r[side]["h_score"] for r in results])
        return {
            "patches": len(results),
            "positive_percent": round(float((w * pos).sum() / w.sum()) * 100, 1),
            "h_score_like": round(float((w * hs).sum() / w.sum()), 1),
            "positive_patch_percent": round(float((pos >= PATCH_POSITIVE_FRACTION).mean()) * 100, 1),
        }

    concordance: dict[str, Any] = {"patches": len(results)}
    discordant: list[dict[str, Any]] = []
    if he["left"] or he["right"]:
        concordance["note"] = (
            "Concordance needs two IHC slides; with H&E on one side, the IHC side's "
            "positivity is measured over the tissue matched on the H&E slide"
        )
    elif results:
        lp = np.array([r["left"]["positive_fraction"] for r in results])
        rp = np.array([r["right"]["positive_fraction"] for r in results])
        lpos, rpos = lp >= PATCH_POSITIVE_FRACTION, rp >= PATCH_POSITIVE_FRACTION
        n = len(results)
        concordance.update({
            "both_positive_percent": round(float((lpos & rpos).sum()) / n * 100, 1),
            "left_only_percent": round(float((lpos & ~rpos).sum()) / n * 100, 1),
            "right_only_percent": round(float((~lpos & rpos).sum()) / n * 100, 1),
            "both_negative_percent": round(float((~lpos & ~rpos).sum()) / n * 100, 1),
            "spearman_positive_fraction": None if (s := _spearman(lp, rp)) is None else round(s, 3),
            "patch_positive_threshold_percent": PATCH_POSITIVE_FRACTION * 100,
        })
        half = step0 / 2
        order = np.argsort(-np.abs(lp - rp))[:top_k]
        for rank, i in enumerate(order, start=1):
            r = results[int(i)]
            cx, cy = r["left_centre"]
            nx0, ny0 = (cx - half) / left.width * 1000, (cy - half) / left.height * 1000
            nx1, ny1 = (cx + half) / left.width * 1000, (cy + half) / left.height * 1000
            discordant.append({
                "rank": rank,
                "left_positive_percent": round(float(lp[i]) * 100, 1),
                "right_positive_percent": round(float(rp[i]) * 100, 1),
                "difference_percent": round(float(lp[i] - rp[i]) * 100, 1),
                "higher_on": "left" if lp[i] > rp[i] else "right",
                "points": [
                    {"x": round(max(0.0, nx0), 2), "y": round(max(0.0, ny0), 2)},
                    {"x": round(min(1000.0, nx1), 2), "y": round(min(1000.0, ny1), 2)},
                ],
                "right_centre_level0": [round(r["right_centre"][0]), round(r["right_centre"][1])],
            })
    return {
        "method": "patch DAB positivity by colour deconvolution (pixel-level, not nucleus counts)",
        "patch_um": round(patch_um),
        "left": {"slide_id": left.slide_id, "stain": left.stain_name, **summary("left")},
        "right": {"slide_id": right.slide_id, "stain": right.stain_name, **summary("right")},
        "concordance": concordance,
        "discordant_patches": discordant,
        "patches_sampled": len(centres),
        **({"patches_on_piece_fits": sum(r["piece"] is not None for r in results)} if fits else {}),
        "region": "view" if region else "whole slide",
    }
