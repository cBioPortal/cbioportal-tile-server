from __future__ import annotations

import json
from io import BytesIO
from unittest.mock import MagicMock

import httpx
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

import app.alignment_store as alignment_store
import app.main as main_module

PATIENT = "P-0000043"
DOCUMENT = {
    "patient_id": PATIENT,
    "groups": [
        {
            "kind": "block",
            "reference_slide_key": "WSI-aaaa-bbbb-cccc-dddd",
            "method": "rigid",
            "slides": {
                "WSI-1111-2222-3333-4444": {
                    "global": {"transform": [1, 0, 5, 0, 1, 7], "dice": 0.9},
                    "pieces": [
                        {"piece": 1, "bbox": [0, 0, 10, 10], "transform": [1, 0, 0, 0, 1, 0], "dice": 0.8}
                    ],
                }
            },
        }
    ],
}


@pytest.fixture(autouse=True)
def _clear_alignment_cache():
    alignment_store.cache.clear()
    yield
    alignment_store.cache.clear()


@pytest.fixture
def alignments_dir(tmp_path, monkeypatch):
    (tmp_path / "patient").mkdir()
    (tmp_path / "patient" / f"{PATIENT}.json").write_text(json.dumps(DOCUMENT))
    monkeypatch.setattr(main_module.settings, "wsi_alignments_uri", str(tmp_path))
    return tmp_path


async def _get(path: str, headers: dict | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=main_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path, headers=headers or {})


def _url(patient_id: str = PATIENT, study: str | None = "msk_impact") -> str:
    path = f"/alignments/patient/{patient_id}.json"
    return f"{path}?studyId={study}" if study is not None else path


class TestLocalAlignments:
    async def test_serves_file_with_cache_headers_and_etag(self, alignments_dir):
        response = await _get(_url())

        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        assert response.headers["cache-control"] == "private, max-age=300"
        assert response.headers["etag"].startswith('"')
        assert response.json() == DOCUMENT

    async def test_wsi_prefix_and_file_scheme(self, alignments_dir, monkeypatch):
        monkeypatch.setattr(main_module.settings, "wsi_alignments_uri", f"file://{alignments_dir}")
        response = await _get("/wsi" + _url())

        assert response.status_code == 200
        assert response.json()["patient_id"] == PATIENT

    async def test_if_none_match_returns_304(self, alignments_dir):
        etag = (await _get(_url())).headers["etag"]

        response = await _get(_url(), headers={"If-None-Match": f'"other", W/{etag}'})

        assert response.status_code == 304
        assert response.content == b""
        assert response.headers["etag"] == etag
        assert response.headers["cache-control"] == "private, max-age=300"

    async def test_missing_patient_is_404(self, alignments_dir):
        response = await _get(_url("P-0000999"))

        assert response.status_code == 404

    async def test_missing_file_is_cached_briefly(self, alignments_dir):
        assert (await _get(_url("P-0000999"))).status_code == 404
        (alignments_dir / "patient" / "P-0000999.json").write_text(
            json.dumps({**DOCUMENT, "patient_id": "P-0000999"})
        )

        assert (await _get(_url("P-0000999"))).status_code == 404
        alignment_store.cache.clear()
        assert (await _get(_url("P-0000999"))).status_code == 200

    @pytest.mark.parametrize("patient_id", ["..", "...", ".hidden", "-P1", "P_1.x", "a" * 65, "P%201"])
    async def test_malformed_patient_id_is_400(self, alignments_dir, patient_id):
        response = await _get(_url(patient_id))

        assert response.status_code == 400

    async def test_traversal_never_reaches_storage(self, alignments_dir, monkeypatch):
        read = MagicMock()
        monkeypatch.setattr(alignment_store, "read_alignment", read)

        response = await _get("/alignments/patient/..%2F..%2Fsecret.json?studyId=msk_impact")

        assert response.status_code in (400, 404)
        read.assert_not_called()

    @pytest.mark.parametrize(
        "query",
        ["", "?studyId=", "?studyId=..", "?studyId=a&StudyID=b"],
    )
    async def test_missing_or_malformed_study_is_400(self, alignments_dir, query):
        response = await _get(f"/alignments/patient/{PATIENT}.json{query}")

        assert response.status_code == 400

    async def test_unset_uri_is_404(self, monkeypatch):
        monkeypatch.setattr(main_module.settings, "wsi_alignments_uri", "")

        response = await _get(_url())

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "content",
        [
            "not json",
            "[]",
            json.dumps({"patient_id": PATIENT}),
            json.dumps({"patient_id": PATIENT, "groups": {}}),
            json.dumps({**DOCUMENT, "patient_id": "P-0000044"}),
        ],
    )
    async def test_invalid_file_is_502(self, alignments_dir, content):
        (alignments_dir / "patient" / f"{PATIENT}.json").write_text(content)

        response = await _get(_url())

        assert response.status_code == 502


def _client_error(code: str, status: int) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "GetObject",
    )


class TestS3Alignments:
    @pytest.fixture
    def s3(self, monkeypatch):
        client = MagicMock()
        monkeypatch.setattr(alignment_store, "runtime_s3_client", lambda: client)
        monkeypatch.setattr(
            main_module.settings, "wsi_alignments_uri", "s3://bucket/exports/alignments/"
        )
        return client

    async def test_reads_object_through_shared_client_and_caches(self, s3):
        payload = json.dumps(DOCUMENT).encode()
        s3.get_object.side_effect = lambda **_: {
            "Body": BytesIO(payload),
            "ContentLength": len(payload),
        }

        first = await _get(_url())
        second = await _get(_url())

        assert first.status_code == 200
        assert first.content == payload
        assert second.headers["etag"] == first.headers["etag"]
        s3.get_object.assert_called_once_with(
            Bucket="bucket", Key=f"exports/alignments/patient/{PATIENT}.json"
        )

    @pytest.mark.parametrize("code,status", [("NoSuchKey", 404), ("404", 404)])
    async def test_missing_object_is_404(self, s3, code, status):
        s3.get_object.side_effect = _client_error(code, status)

        assert (await _get(_url())).status_code == 404
        assert (await _get(_url())).status_code == 404
        assert s3.get_object.call_count == 1

    async def test_missing_bucket_is_502(self, s3):
        s3.get_object.side_effect = _client_error("NoSuchBucket", 404)

        assert (await _get(_url())).status_code == 502

    async def test_access_denied_is_502_and_not_cached(self, s3, caplog):
        s3.get_object.side_effect = _client_error("AccessDenied", 403)

        assert (await _get(_url())).status_code == 502
        assert (await _get(_url())).status_code == 502
        assert s3.get_object.call_count == 2
        assert "ClientError" in caplog.text

    async def test_connection_error_is_502(self, s3):
        s3.get_object.side_effect = EndpointConnectionError(endpoint_url="https://ecs.example")

        assert (await _get(_url())).status_code == 502

    async def test_patient_mismatch_is_502(self, s3):
        payload = json.dumps({**DOCUMENT, "patient_id": "P-0000044"}).encode()
        s3.get_object.return_value = {"Body": BytesIO(payload), "ContentLength": len(payload)}

        assert (await _get(_url())).status_code == 502


class TestAlignmentCache:
    def test_evicts_least_recently_used(self):
        cache = alignment_store.AlignmentCache(max_entries=2)
        doc = alignment_store.AlignmentDocument(body=b"{}", etag='"x"')
        cache.put(("u", "a"), doc)
        cache.put(("u", "b"), None)
        assert cache.get(("u", "a")) == (True, doc)
        cache.put(("u", "c"), doc)

        assert cache.get(("u", "b")) == (False, None)
        assert cache.get(("u", "a")) == (True, doc)

    def test_entries_expire(self, monkeypatch):
        cache = alignment_store.AlignmentCache()
        now = [1000.0]
        monkeypatch.setattr(alignment_store.time, "monotonic", lambda: now[0])
        cache.put(("u", "a"), None)
        now[0] += alignment_store.NOT_FOUND_TTL_SECONDS + 1

        assert cache.get(("u", "a")) == (False, None)
