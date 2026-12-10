import pytest

from app.domain.chat import ChatCompletionRequest
from app.domain.pii import PiiVault, iban_valid, luhn_valid, mask_request, unmask_body


@pytest.mark.parametrize(
    ("text", "masked"),
    [
        ("mail mario.rossi+x@example.co.uk now", "mail [EMAIL_1] now"),
        ("IBAN IT60 X054 2811 1010 0000 0123 456 ok", "IBAN [IBAN_1] ok"),
        ("iban GB82WEST12345698765432", "iban [IBAN_1]"),
        ("card 4111 1111 1111 1111.", "card [CARD_1]."),
        ("card 4111-1111-1111-1111", "card [CARD_1]"),
        ("call +39 333 123 4567 today", "call [PHONE_1] today"),
        ("call +1 (415) 555-2671", "call [PHONE_1]"),
        ("call (415) 555-2671", "call [PHONE_1]"),
        ("call 415-555-2671", "call [PHONE_1]"),
        ("server 192.168.1.20 down", "server [IP_1] down"),
    ],
)
def test_detects_pii(text, masked):
    assert PiiVault().mask(text) == masked


@pytest.mark.parametrize(
    "text",
    [
        "on 2026-12-10 at 10:30",
        "order 1234567890123 shipped",  # 13 digits, fails Luhn
        "card 4111 1111 1111 1112",  # fails Luhn
        "IT60X0542811101000000123457 bad checksum",
        "costs 1,234,567.89 USD",
        "version 1.2.3.4.5",
        "ip 999.1.1.1",
        "call 3331234567",  # bare national number: ambiguous, left alone
        "user@localhost",
    ],
)
def test_leaves_non_pii_alone(text):
    vault = PiiVault()

    assert vault.mask(text) == text
    assert vault.entities == 0


def test_same_value_same_placeholder_and_roundtrip():
    vault = PiiVault()
    text = "a@b.io wrote to c@d.io, then a@b.io again from 10.0.0.1"

    masked = vault.mask(text)

    assert masked == "[EMAIL_1] wrote to [EMAIL_2], then [EMAIL_1] again from [IP_1]"
    assert vault.entities == 3
    assert vault.counts == {"EMAIL": 2, "IP": 1}
    assert vault.unmask(masked) == text
    assert PiiVault().unmask("[EMAIL_1]") == "[EMAIL_1]"


def test_checksums():
    assert luhn_valid("4111 1111 1111 1111")
    assert not luhn_valid("")
    assert iban_valid("GB82 WEST 1234 5698 7654 32")
    assert not iban_valid("GB82")


def test_mask_request_covers_strings_and_text_parts():
    request = ChatCompletionRequest(
        model="m",
        messages=[
            {"role": "system", "content": "Reply to a@b.io"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "my ip is 10.0.0.1"},
                    {"type": "image_url", "image_url": {"url": "http://x"}},
                ],
            },
            {"role": "assistant", "content": None},
        ],
    )
    vault = PiiVault()

    masked = mask_request(request, vault)

    assert masked.messages[0].content == "Reply to [EMAIL_1]"
    assert masked.messages[1].content[0]["text"] == "my ip is [IP_1]"
    assert masked.messages[1].content[1]["type"] == "image_url"
    assert masked.messages[2].content is None
    assert request.messages[0].content == "Reply to a@b.io"  # original untouched


def test_unmask_body_restores_choices_only():
    vault = PiiVault()
    vault.mask("a@b.io")
    body = {
        "id": "[EMAIL_1]",
        "choices": [
            {"message": {"role": "assistant", "content": "Sent to [EMAIL_1]."}},
            {"message": {"role": "assistant", "content": None}},
            "weird",
        ],
    }

    out = unmask_body(body, vault)

    assert out["choices"][0]["message"]["content"] == "Sent to a@b.io."
    assert out["choices"][1]["message"]["content"] is None
    assert out["choices"][2] == "weird"
    assert out["id"] == "[EMAIL_1]"
    assert unmask_body({"choices": "x"}, vault) == {"choices": "x"}
    assert unmask_body(body, PiiVault()) is body
