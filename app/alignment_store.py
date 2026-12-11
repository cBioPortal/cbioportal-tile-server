"""Precomputed per-patient slide alignments, read from object storage.

An offline export writes one JSON file per patient to
``<WSI_ALIGNMENTS_URI>/patient/<patient_id>.json``; the file names slides
only by their opaque slide keys. This module reads, validates and caches
those files; it never writes them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from botocore.exceptions import ClientError

from .config import settings
from .thumbnail_store import runtime_s3_client

logger = logging.getLogger(__name__)

# A cBioPortal patient id: no dots or slashes, so it is always a single path
# segment and an object key suffix that cannot escape the prefix.
PATIENT_ID_PATTERN_SOURCE = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
# Files are ~100 KB; anything this large is not an alignment file.
MAX_ALIGNMENT_BYTES = 4 * 1024 * 1024
CACHE_TTL_SECONDS = 300.0
NOT_FOUND_TTL_SECONDS = 60.0
CACHE_MAX_ENTRIES = 2000

_S3_NOT_FOUND_CODES = {"NoSuchKey", "NotFound", "404"}


class AlignmentNotFound(Exception):
    """No alignment file exists for the patient (or none is configured)."""


class AlignmentUnavailable(Exception):
    """The file exists but cannot be read or is not a valid alignment file."""


@dataclass(frozen=True)
class AlignmentDocument:
    body: bytes
    etag: str


def _location(base_uri: str, patient_id: str) -> tuple[str, str]:
    """Return ("s3", "bucket/key") or ("file", path) for a patient's file."""
    name = f"patient/{patient_id}.json"
    if base_uri.startswith("s3://"):
        parsed = urlparse(base_uri)
        if not parsed.netloc:
            raise AlignmentUnavailable("malformed WSI_ALIGNMENTS_URI")
        prefix = parsed.path.strip("/")
        key = f"{prefix}/{name}" if prefix else name
        return "s3", f"{parsed.netloc}/{key}"
    if "://" in base_uri and not base_uri.startswith("file://"):
        raise AlignmentUnavailable("unsupported WSI_ALIGNMENTS_URI scheme")
    root = base_uri[len("file://"):] if base_uri.startswith("file://") else base_uri
    return "file", str(Path(root) / name)


def _read_s3(location: str) -> bytes:
    bucket, key = location.split("/", 1)
    try:
        response = runtime_s3_client().get_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        # A missing bucket is a misconfigured WSI_ALIGNMENTS_URI, not a patient
        # without alignments: let it surface as an error.
        if code != "NoSuchBucket" and (code in _S3_NOT_FOUND_CODES or status == 404):
            raise AlignmentNotFound() from None
        raise
    if int(response.get("ContentLength") or 0) > MAX_ALIGNMENT_BYTES:
        response["Body"].close()
        raise AlignmentUnavailable("alignment file is too large")
    body = response["Body"]
    try:
        return body.read(MAX_ALIGNMENT_BYTES + 1)
    finally:
        body.close()


def _read_file(location: str) -> bytes:
    try:
        with open(location, "rb") as handle:
            return handle.read(MAX_ALIGNMENT_BYTES + 1)
    except FileNotFoundError:
        raise AlignmentNotFound() from None


def _validated(payload: bytes, patient_id: str) -> AlignmentDocument:
    if len(payload) > MAX_ALIGNMENT_BYTES:
        raise AlignmentUnavailable("alignment file is too large")
    try:
        document = json.loads(payload)
    except (UnicodeDecodeError, ValueError):
        raise AlignmentUnavailable("alignment file is not JSON") from None
    if not isinstance(document, dict) or not isinstance(document.get("groups"), list):
        raise AlignmentUnavailable("alignment file has no groups list")
    if document.get("patient_id") != patient_id:
        raise AlignmentUnavailable("alignment file names another patient")
    etag = '"' + hashlib.sha256(payload).hexdigest()[:32] + '"'
    return AlignmentDocument(body=payload, etag=etag)


def read_alignment(base_uri: str, patient_id: str) -> AlignmentDocument:
    """Blocking read and validation of one patient's alignment file.

    Raises AlignmentNotFound when the file does not exist and
    AlignmentUnavailable when it is invalid; other storage errors propagate.
    """
    scheme, location = _location(base_uri, patient_id)
    payload = _read_s3(location) if scheme == "s3" else _read_file(location)
    return _validated(payload, patient_id)


class AlignmentCache:
    """A bounded per-process TTL cache of documents and of misses.

    Used only from the event loop thread, so it needs no lock.
    """

    def __init__(self, max_entries: int = CACHE_MAX_ENTRIES) -> None:
        self._max_entries = max_entries
        self._entries: OrderedDict[tuple[str, str], tuple[float, AlignmentDocument | None]] = OrderedDict()

    def get(self, key: tuple[str, str]) -> tuple[bool, AlignmentDocument | None]:
        entry = self._entries.get(key)
        if entry is None:
            return False, None
        expires, document = entry
        if expires <= time.monotonic():
            del self._entries[key]
            return False, None
        self._entries.move_to_end(key)
        return True, document

    def put(self, key: tuple[str, str], document: AlignmentDocument | None) -> None:
        ttl = CACHE_TTL_SECONDS if document is not None else NOT_FOUND_TTL_SECONDS
        self._entries[key] = (time.monotonic() + ttl, document)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def clear(self) -> None:
        self._entries.clear()


cache = AlignmentCache()


def configured_uri() -> str:
    return settings.wsi_alignments_uri.strip()
