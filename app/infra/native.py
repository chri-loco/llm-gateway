"""Optional native (Rust) PII engine: the ``llmgw-native`` package, built from ``native/``.

``native_vault_factory`` compiles the detectors of ``app/domain/pii.py`` (the reference
implementation) into the Rust engine once, and returns a factory of per-request vaults that
satisfy the ``PiiMasker`` port. When the package is not installed it returns None and the gateway
keeps the Python ``PiiVault``: same behaviour, slower on long prompts.

Why: Python's ``re`` backtracks at every position of the text, so masking a 100 KB prompt took
~25 ms of event-loop time. The native engine runs patterns without lookarounds on the linear-time
``regex`` crate and the others only on the stretches of text they could match.
"""

import importlib
import logging
from collections.abc import Callable, Sequence
from types import ModuleType
from typing import Any, cast

from app.domain.pii import DETECTORS, Detector, iban_valid, luhn_valid, phone_digits_ok
from app.domain.ports import PiiMasker

logger = logging.getLogger(__name__)

MODULE = "llmgw_native"
VALIDATORS: dict[Any, str | None] = {
    None: None,
    luhn_valid: "luhn",
    iban_valid: "iban",
    phone_digits_ok: "phone_digits",
}


def engine_spec(
    detectors: Sequence[Detector],
) -> list[tuple[str, str, str | None, str | None, int]]:
    """Describe the detectors for the native engine.

    Args:
        detectors: Detectors, in the order they are applied.

    Returns:
        ``(kind, pattern, validator name, charset, min_len)`` per detector.

    Raises:
        ValueError: A detector uses a validator the native engine does not implement.
    """
    spec = []
    for d in detectors:
        if d.validate not in VALIDATORS:
            raise ValueError(f"no native validator for detector {d.kind}")
        spec.append((d.kind, d.pattern.pattern, VALIDATORS[d.validate], d.charset, d.min_len))
    return spec


def native_vault_factory(
    detectors: Sequence[Detector] = DETECTORS,
    importer: Callable[[str], ModuleType] = importlib.import_module,
) -> Callable[[], PiiMasker] | None:
    """Build the native engine, if the extension is installed.

    Args:
        detectors: Detectors to compile.
        importer: ``importlib.import_module`` (injected in tests).

    Returns:
        A factory of per-request vaults, or None when ``llmgw-native`` is not installed.
    """
    try:
        module = importer(MODULE)
    except ImportError:
        logger.info("llmgw-native not installed: PII masking runs in Python")
        return None
    engine = module.PiiEngine(engine_spec(detectors))
    return cast(Callable[[], PiiMasker], engine.vault)
