"""Aligned-slide DAB comparison: stain separation and patch concordance."""
import asyncio
import io

import httpx
import numpy as np
from PIL import Image

from app.aligned_compare import SlideSource, compare_aligned, is_he, stain_metrics

BROWN = (120, 75, 40)     # DAB
BLUE = (110, 110, 170)    # hematoxylin counterstain
WHITE = (250, 250, 250)


def patch(colour, size=256):
    return np.full((size, size, 3), colour, np.uint8)


def test_stain_metrics_separates_dab_from_counterstain():
    assert stain_metrics(patch(WHITE)) is None                     # no tissue
    blue = stain_metrics(patch(BLUE))
    brown = stain_metrics(patch(BROWN))
    assert blue["positive_fraction"] < 0.05
    assert brown["positive_fraction"] > 0.95 and brown["h_score"] > 100


def test_is_he():
    assert is_he("H&E") and is_he("H & E") and not is_he("ER") and not is_he(None)


def _slide(slide_id, stain):
    # 4 x 2 tiles of 256 px at level max_zoom - 2 (mpp 0.5 -> 2 µm/px).
    return SlideSource(slide_id, "key-" + slide_id, "enc", 4 * 256 * 4, 2 * 256 * 4, 0.5, 4, 256, stain)


def _transport(colours):
    """Tiles by slide key: colours[key](z, x, y) -> RGB."""
    def handler(request: httpx.Request) -> httpx.Response:
        _, _, z, x, y = request.url.path.strip("/").split("/")
        image = Image.fromarray(patch(colours[request.url.params["key"]](int(z), int(x), int(y))))
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=95)
        return httpx.Response(200, content=buf.getvalue())
    return httpx.MockTransport(handler)


def test_compare_reports_concordance_and_discordant_patches():
    left, right = _slide("WSI-0000-0000-0000-000a", "ER"), _slide("WSI-0000-0000-0000-000b", "PR")
    # ER is positive on the left half of the tissue, PR everywhere.
    colours = {
        "key-" + left.slide_id: lambda z, x, y: BROWN if x < 2 * 2 ** (z - 2) else BLUE,
        "key-" + right.slide_id: lambda z, x, y: BROWN,
    }
    out = asyncio.run(compare_aligned(
        base_url="http://tile", study_id="s", left=left, right=right,
        transform=[1, 0, 0, 0, 1, 0], region=None, transport=_transport(colours),
    ))
    c = out["concordance"]
    assert c["patches"] > 0
    assert c["both_positive_percent"] > 0 and c["right_only_percent"] > 0
    assert c["left_only_percent"] == 0
    assert out["right"]["positive_percent"] > out["left"]["positive_percent"]
    worst = out["discordant_patches"][0]
    assert worst["higher_on"] == "right" and len(worst["points"]) == 2


def test_compare_does_not_score_he():
    left, right = _slide("WSI-0000-0000-0000-000a", "ER"), _slide("WSI-0000-0000-0000-000b", "H&E")
    colours = {"key-" + left.slide_id: lambda z, x, y: BROWN, "key-" + right.slide_id: lambda z, x, y: BLUE}
    out = asyncio.run(compare_aligned(
        base_url="http://tile", study_id="s", left=left, right=right,
        transform=[1, 0, 0, 0, 1, 0], region=None, transport=_transport(colours),
    ))
    assert "note" in out["right"] and "note" in out["concordance"]
    assert out["discordant_patches"] == []


def test_compare_follows_each_tissue_piece():
    left, right = _slide("WSI-0000-0000-0000-000a", "ER"), _slide("WSI-0000-0000-0000-000b", "PR")
    # The two halves swapped places on the right slide: ER-positive tissue on
    # the left slide's left half is the right half of the right slide.
    colours = {
        "key-" + left.slide_id: lambda z, x, y: BROWN if x < 2 * 2 ** (z - 2) else BLUE,
        "key-" + right.slide_id: lambda z, x, y: BLUE if x < 2 * 2 ** (z - 2) else BROWN,
    }

    def run(pieces):
        return asyncio.run(compare_aligned(
            base_url="http://tile", study_id="s", left=left, right=right,
            transform=[1, 0, 0, 0, 1, 0], region=None, pieces=pieces,
            transport=_transport(colours),
        ))

    whole = run(None)["concordance"]
    assert whole["left_only_percent"] > 0 and whole["right_only_percent"] > 0
    assert "patches_on_piece_fits" not in run(None)

    out = run([
        ((0.0, 0.0, 2048.0, 2048.0), [1, 0, 2048, 0, 1, 0]),
        ((2048.0, 0.0, 4096.0, 2048.0), [1, 0, -2048, 0, 1, 0]),
    ])
    c = out["concordance"]
    assert c["left_only_percent"] == 0 and c["right_only_percent"] == 0
    assert c["both_positive_percent"] > 0 and c["both_negative_percent"] > 0
    assert out["patches_on_piece_fits"] == c["patches"]

