"""Hypothesis strategy for PII-like text, shared by the Python and native PII engine tests."""

from hypothesis import strategies as st

FRAGMENTS = [
    "mario.rossi+x@example.co.uk",
    "a@b.io",
    "IT60 X054 2811 1010 0000 0123 456",
    "GB82WEST12345698765432",
    "4111 1111 1111 1111",
    "4111-1111-1111-1111",
    "5500 0000 0000 0004",
    "+39 333 123 4567",
    "+1 (415) 555-2671",
    "(415) 555-2671",
    "415-555-2671",
    "192.168.1.20",
    "10.0.0.1",
    "2026-12-10",
    "1,234,567.89",
    "version 1.2.3.4.5",
    "[EMAIL_1]",
    "٤١١١ ١١١١ ١١١١ ١١١١",  # card number in Arabic-Indic digits
    "café",
]
ALPHABET = "0123456789 +-.()@_abcXYZé٣\n"

pii_text = st.lists(
    st.one_of(st.sampled_from(FRAGMENTS), st.text(alphabet=ALPHABET, max_size=14)),
    max_size=12,
).map("".join)
