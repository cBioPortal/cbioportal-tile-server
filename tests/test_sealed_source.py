import pytest

from app.sealed_source import SERVING_KEY_PATTERN, SLIDE_KEY_PATTERN


@pytest.mark.parametrize("key", ["WSI-0224-c7f9-4ba8-f4a6", "0224c7f94ba8"])
def test_slide_key_accepts_the_new_and_the_pre_2026_11_form(key):
    assert SLIDE_KEY_PATTERN.fullmatch(key)
    # A slide key is also a valid serving key (the AAD of its sealed source).
    assert SERVING_KEY_PATTERN.fullmatch(key)


@pytest.mark.parametrize(
    "key",
    [
        "WSI-0224-c7f9-4ba8",  # three groups
        "WSI-0224-c7f9-4ba8-f4a6-0000",  # five groups
        "WSI-0224-c7f9-4ba8-f4az",  # base-36, not hex
        "WSI-0224-C7F9-4BA8-F4A6",  # upper-case hex
        "wsi-0224-c7f9-4ba8-f4a6",  # lower-case prefix
        "WSI0224c7f94ba8f4a6",  # no dashes
        "0224c7f94ba",  # 11 hex
        "0224c7f94ba8f4a6",  # 16 hex without the prefix
        "0224C7F94BA8",
        "",
    ],
)
def test_slide_key_rejects_other_shapes(key):
    assert not SLIDE_KEY_PATTERN.fullmatch(key)


def test_old_key_is_the_new_keys_first_three_groups():
    new, old = "WSI-0224-c7f9-4ba8-f4a6", "0224c7f94ba8"
    assert new[4:].replace("-", "")[:12] == old
