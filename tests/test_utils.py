import pytest


def test_normalize_model_name():
    from src.utils import normalize_model_name

    cases = {
        " Space-Bunny-Free ": "stealth/space-bunny-alpha",
        "STEALTH/SPACE-BUNNY-ALPHA": "stealth/space-bunny-alpha",
        "ling-3.1-flash-free": "inclusionai/ling-3.1-flash",
        " Ling-3.1-Flash-Free ": "inclusionai/ling-3.1-flash",
        " MiniMax-M2.7 ": "minimax-m2.7",
        "deepseek-v4.1-flash-free": "deepseek-v4.1-flash-free",
        "vendor/model:free": "vendor/model:free",
        "vendor/model:batch": "vendor/model:batch",
        "claude-sonnet-4-5-20250929": "claude-sonnet-4-5-20250929",
        "openrouter/vendor/custom-model": "openrouter/vendor/custom-model",
        "gpt-5.6-sol__max__dev": "gpt-5.6-sol",
        " DeepSeek-V4.1-Flash__MAX ": "deepseek-v4.1-flash",
        "some_model_name": "some_model_name",
        "__MAX": "__max",
        " Space-Bunny-Free__Max ": "stealth/space-bunny-alpha",
        "": "",
        " \t\n": "",
    }
    for name, expected in cases.items():
        assert normalize_model_name(name) == expected
        assert normalize_model_name(expected) == expected


def test_normalize_provider_name():
    from src.utils import normalize_provider_name

    assert normalize_provider_name("OpenAI") == "openai"
    assert normalize_provider_name("MiniMax") == "minimax"
    assert normalize_provider_name("minimaxi") == "minimax"
    assert normalize_provider_name("MiniMax-CN") == "minimax"
    assert normalize_provider_name("api.minimaxi.com") == "minimax"
    assert normalize_provider_name("notminimax") == "notminimax"
    assert normalize_provider_name("minimaxgateway") == "minimaxgateway"
    assert normalize_provider_name("My-Custom-Provider") == "my-custom-provider"
    assert normalize_provider_name("custom") == "custom"  # A privacy bucket.
    assert normalize_provider_name(" OpenAI ") == "openai"
    assert normalize_provider_name("") == ""


def test_secs_to_micros_integer(utils_module):
    assert utils_module.secs_to_micros(1776384000) == 1776384000000000


def test_secs_to_micros_float(utils_module):
    assert utils_module.secs_to_micros(1776384000.5) == 1776384000500000


def test_secs_to_micros_zero(utils_module):
    assert utils_module.secs_to_micros(0) == 0


def test_micros_to_secs(utils_module):
    assert utils_module.micros_to_secs(1776384000000000) == 1776384000.0


def test_micros_to_secs_zero(utils_module):
    assert utils_module.micros_to_secs(0) == 0.0


def test_secs_to_micros_roundtrip(utils_module):
    original = 1776384000
    assert utils_module.micros_to_secs(utils_module.secs_to_micros(original)) == float(
        original
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None),
        (12, None),
        ("١.٢.٣", None),
        ("1.2.3\n", None),
        ("1.2", None),
        ("01.002.3", "01.002.3"),
        ("1.2.3", "1.2.3"),
    ],
)
def test_version_boundary(value, expected):
    from src.utils import client_version

    assert client_version(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None),
        (12, None),
        ("A" * 40, "a" * 40),
        ("g" * 40, None),
        ("a" * 39, None),
        ("a" * 40 + "\n", None),
    ],
)
def test_commit_boundary(value, expected):
    from src.utils import client_commit

    assert client_commit(value) == expected
