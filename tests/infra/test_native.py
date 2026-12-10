import importlib.util
import logging
import re
import types
import unicodedata

import pytest
from hypothesis import given, settings

from app.domain.pii import DETECTORS, Detector, PiiVault
from app.domain.ports import PiiMasker
from app.infra import native
from tests.pii_texts import FRAGMENTS, pii_text

HAS_NATIVE = importlib.util.find_spec("llmgw_native") is not None
needs_native = pytest.mark.skipif(not HAS_NATIVE, reason="llmgw-native not installed")


def test_engine_spec_names_validators_and_hints():
    spec = native.engine_spec(DETECTORS)

    assert [s[0] for s in spec] == ["EMAIL", "IBAN", "CARD", "PHONE", "IP"]
    assert spec[0] == ("EMAIL", DETECTORS[0].pattern.pattern, None, None, 1)
    assert spec[2][2:] == ("luhn", r"[\d -]", 13)
    assert [s[2] for s in spec] == [None, "iban", "luhn", "phone_digits", None]


def test_engine_spec_rejects_validators_it_cannot_run():
    custom = Detector("X", re.compile("x"), validate=lambda value: True)

    with pytest.raises(ValueError, match="no native validator for detector X"):
        native.engine_spec([custom])


def test_factory_is_none_without_the_extension(caplog):
    def missing(name):
        raise ModuleNotFoundError(name)

    with caplog.at_level(logging.INFO):
        assert native.native_vault_factory(importer=missing) is None
    assert "PII masking runs in Python" in caplog.text


def test_factory_builds_the_engine_once_and_returns_its_vault_maker():
    built = []

    class Engine:
        def __init__(self, spec):
            built.append(spec)

        def vault(self):
            return "vault"

    module = types.SimpleNamespace(PiiEngine=Engine)
    factory = native.native_vault_factory(importer=lambda name: module)

    assert factory() == "vault"
    assert built == [native.engine_spec(DETECTORS)]


# --- parity with the reference implementation (only with llmgw-native installed) ---------


@pytest.fixture(scope="module")
def native_vault():
    return native.native_vault_factory()


def _same(native_vault, text):
    reference, fast = PiiVault(), native_vault()
    masked = reference.mask(text)

    assert fast.mask(text) == masked
    assert fast.entities == reference.entities
    assert fast.counts == dict(reference.counts)
    assert fast.unmask(masked) == reference.unmask(masked)
    if "[" not in text:  # literal placeholders in the input cannot round-trip, in either engine
        assert fast.unmask(masked) == text
    return fast


@needs_native
def test_native_vault_satisfies_the_port(native_vault):
    assert isinstance(native_vault(), PiiMasker)


@needs_native
@pytest.mark.parametrize("fragment", FRAGMENTS)
def test_native_matches_python_on_known_pii(native_vault, fragment):
    _same(native_vault, f"before {fragment} after")


@needs_native
def test_native_keeps_placeholders_across_texts_of_one_request(native_vault):
    vault = native_vault()

    assert vault.mask("a@b.io and 10.0.0.1") == "[EMAIL_1] and [IP_1]"
    assert vault.mask("again a@b.io, new c@d.io") == "again [EMAIL_1], new [EMAIL_2]"
    assert vault.unmask("[EMAIL_2] -> [IP_1] [EMAIL_9]") == "c@d.io -> 10.0.0.1 [EMAIL_9]"
    assert native_vault().unmask("[EMAIL_1]") == "[EMAIL_1]"


@needs_native
@settings(max_examples=1500, deadline=None)
@given(pii_text)
def test_native_matches_python_on_generated_text(native_vault, text):
    _same(native_vault, text)


@needs_native
def test_native_matches_python_on_a_long_document(native_vault):
    text = " ".join(
        f"line {i}: {FRAGMENTS[i % len(FRAGMENTS)]} total {i * 7919}" for i in range(3000)
    )

    assert _same(native_vault, text).entities > 10


@needs_native
def test_digit_table_matches_python_unicode_data():
    import llmgw_native

    for cp in [*range(0xD800), *range(0xE000, 0x30000)]:  # surrogates are not characters
        expected = unicodedata.decimal(chr(cp), None)
        assert llmgw_native.digit_value_of(chr(cp)) == expected, hex(cp)


@needs_native
def test_engine_rejects_bad_patterns_and_validators():
    import llmgw_native

    with pytest.raises(ValueError, match="X:"):
        llmgw_native.PiiEngine([("X", "(", None, None, 1)])
    with pytest.raises(ValueError, match="unknown validator"):
        llmgw_native.PiiEngine([("X", "x", "nope", None, 1)])
