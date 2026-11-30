"""Shape of the sealed slide source (`enc`) a tile request names with its key.

The data provider seals `{image_id, tile_source, thumbnail_source}` with
WSI_SOURCE_SEAL_KEY (AAD = slide_key); only this server can open it. These
definitions are also imported by the provider's study-file writer so the two
cannot drift.
"""

from __future__ import annotations

import base64
import re

# A slide key is WSI- and the first 16 lower-case hex characters of the
# provider's keyed digest, grouped by four (WSI-aaaa-bbbb-cccc-dddd). Keys
# published before 2026-11 are the first 12 of those characters (aaaabbbbcccc),
# so an old key is the new key's first three groups without dashes. Both forms
# are accepted until every deployment serves the new one.
SLIDE_KEY_PATTERN = re.compile(r"^(?:WSI(?:-[0-9a-f]{4}){4}|[0-9a-f]{12})$")
# The key a request names: the serving key of a cBioPortal resource row. A
# whole-slide image's key is its slide key (SLIDE_KEY_PATTERN); other resources
# may use any key of this shape. It is the AAD of the row's sealed source.
SERVING_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# The cBioPortal resource a row belongs to.
RESOURCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,128}$")
# SEALED_SOURCE is base64url without padding of nonce(12) || AES-256-GCM
# ciphertext (at least one byte) || tag(16).
SEALED_SOURCE_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
# Serving contracts this server reads. v7 changes only the slide key shape
# (WSI- keys, both accepted by SLIDE_KEY_PATTERN); the sealed source is unchanged.
SUPPORTED_SERVING_CONTRACT_VERSIONS = ("wsi-serving-v6", "wsi-serving-v7")
SEALED_SOURCE_MAX_CHARS = 4096
SEALED_SOURCE_NONCE_BYTES = 12
SEALED_SOURCE_TAG_BYTES = 16
SEALED_SOURCE_MIN_BYTES = SEALED_SOURCE_NONCE_BYTES + SEALED_SOURCE_TAG_BYTES + 1


def b64url_decode(value: str) -> bytes:
    """Decode base64url with or without padding; raises binascii.Error/ValueError."""
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
