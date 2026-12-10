"""Reversible PII masking: the provider sees placeholders, the client gets its data back.

Before a request leaves the gateway, emails, IBANs, payment card numbers, phone numbers and IPv4
addresses in the messages are replaced by placeholders such as ``[EMAIL_1]``. The same value always
gets the same placeholder within a request. The provider's answer is then unmasked with the same
mapping, so the client reads its original values. The mapping lives only in memory for the duration
of one request.

Detectors favour precision over recall: card numbers must pass the Luhn check, IBANs the mod-97
check, and phone numbers must look like phone numbers (international ``+`` prefix or a common
national layout), so dates, order ids and amounts are left alone. Names and postal addresses need
entity recognition and are not detected.

This module is the reference implementation. ``app/infra/native.py`` runs the same detectors in
Rust (optional ``llmgw-native`` package); ``charset`` and ``min_len`` exist for that engine, which
only scans the stretches of text a detector could match, and the test suite checks both engines
produce identical output.
"""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.domain.chat import ChatCompletionRequest
from app.domain.ports import PiiMasker

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b")
_CARD = re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])")
_PHONE = re.compile(
    r"(?<![\w+])(?:\+\d{1,3}[ .-]?(?:\(\d{1,4}\)[ .-]?)?\d{2,4}(?:[ .-]?\d{2,4}){1,4}"
    r"|\(\d{3}\)[ .-]?\d{3}[ .-]?\d{4}"
    r"|\d{3}[.-]\d{3}[.-]\d{4})(?!\w)"
)
_IPV4 = re.compile(
    r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])"
)


def luhn_valid(number: str) -> bool:
    """Luhn checksum used by payment cards.

    Args:
        number: Digits, possibly with spaces or dashes.

    Returns:
        True if the digits pass the check.
    """
    digits = [int(c) for c in number if c.isdigit()]
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return bool(digits) and total % 10 == 0


def iban_valid(iban: str) -> bool:
    """ISO 13616 mod-97 check.

    Args:
        iban: IBAN, possibly with spaces.

    Returns:
        True if the checksum is valid.
    """
    compact = iban.replace(" ", "").upper()
    if not 15 <= len(compact) <= 34:
        return False
    rearranged = compact[4:] + compact[:4]
    numeric = "".join(str(int(c, 36)) for c in rearranged)
    return int(numeric) % 97 == 1


def phone_digits_ok(value: str) -> bool:
    """Phone numbers have 8 to 15 digits (E.164).

    Args:
        value: Matched text.

    Returns:
        True if the digit count is plausible.
    """
    return 8 <= sum(c.isdigit() for c in value) <= 15


@dataclass(frozen=True)
class Detector:
    """One kind of PII: what to look for and how to confirm it.

    Attributes:
        kind: Placeholder prefix, e.g. ``EMAIL``.
        pattern: Candidate matcher.
        validate: Checksum or plausibility check a match must pass; None accepts every match.
        charset: Regex character class containing every character a match can contain, or None.
            Lets the native engine skip text that cannot match (patterns with lookarounds).
        min_len: Fewest characters of a match that passes ``validate`` (with ``charset``).
    """

    kind: str
    pattern: re.Pattern[str]
    validate: Callable[[str], bool] | None = None
    charset: str | None = None
    min_len: int = 1


DETECTORS: tuple[Detector, ...] = (
    Detector("EMAIL", _EMAIL),
    Detector("IBAN", _IBAN, iban_valid),
    Detector("CARD", _CARD, luhn_valid, charset=r"[\d -]", min_len=13),
    Detector("PHONE", _PHONE, phone_digits_ok, charset=r"[\d +.()-]", min_len=9),
    Detector("IP", _IPV4, None, charset=r"[\d.]", min_len=7),
)


class PiiVault:
    """Placeholder ↔ value mapping for one request."""

    def __init__(self) -> None:
        """Start empty."""
        self._by_value: dict[str, str] = {}
        self._by_placeholder: dict[str, str] = {}
        self.counts: Counter[str] = Counter()

    @property
    def entities(self) -> int:
        """Distinct values masked so far.

        Returns:
            The number of placeholders.
        """
        return len(self._by_placeholder)

    def _placeholder(self, kind: str, value: str) -> str:
        """Return the placeholder of a value, creating it on first sight.

        Args:
            kind: Detector name, e.g. ``EMAIL``.
            value: Original text.

        Returns:
            e.g. ``[EMAIL_1]``.
        """
        existing = self._by_value.get(value)
        if existing is not None:
            return existing
        self.counts[kind] += 1
        placeholder = f"[{kind}_{self.counts[kind]}]"
        self._by_value[value] = placeholder
        self._by_placeholder[placeholder] = value
        return placeholder

    def mask(self, text: str) -> str:
        """Replace every detected value with its placeholder.

        Args:
            text: Original text.

        Returns:
            The masked text.
        """
        for detector in DETECTORS:

            def _replace(
                match: re.Match[str], kind: str = detector.kind, validate: Any = detector.validate
            ) -> str:
                """Mask one match if it passes the detector's validation.

                Args:
                    match: Regex match.
                    kind: Detector name.
                    validate: Optional checksum or plausibility check.

                Returns:
                    The placeholder, or the original text when validation fails.
                """
                value = match.group(0)
                if validate is not None and not validate(value):
                    return value
                return self._placeholder(kind, value)

            text = detector.pattern.sub(_replace, text)
        return text

    def unmask(self, text: str) -> str:
        """Put the original values back.

        Args:
            text: Text containing placeholders (e.g. the provider's answer).

        Returns:
            The text with every known placeholder replaced by its value.
        """
        if not self._by_placeholder:
            return text
        pattern = re.compile("|".join(re.escape(p) for p in self._by_placeholder))
        return pattern.sub(lambda m: self._by_placeholder[m.group(0)], text)


def mask_request(request: ChatCompletionRequest, vault: PiiMasker) -> ChatCompletionRequest:
    """Mask the text of every message (string contents and ``text`` parts).

    Args:
        request: Client request.
        vault: Mapping for this request.

    Returns:
        A copy of the request with masked messages.
    """
    messages = []
    for message in request.messages:
        content = message.content
        if isinstance(content, str):
            content = vault.mask(content)
        elif isinstance(content, list):
            content = [
                part | {"text": vault.mask(part["text"])}
                if isinstance(part, dict) and isinstance(part.get("text"), str)
                else part
                for part in content
            ]
        messages.append(message.model_copy(update={"content": content}))
    return request.model_copy(update={"messages": messages})


def unmask_body(body: dict[str, Any], vault: PiiMasker) -> dict[str, Any]:
    """Unmask the assistant text of every choice of a chat completion.

    Args:
        body: Provider response.
        vault: Mapping used to mask the request.

    Returns:
        A copy of the body with original values restored; other fields unchanged.
    """
    if not vault.entities or not isinstance(body.get("choices"), list):
        return body
    choices = []
    for choice in body["choices"]:
        message = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            choice = choice | {"message": message | {"content": vault.unmask(message["content"])}}
        choices.append(choice)
    return body | {"choices": choices}
