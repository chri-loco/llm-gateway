# UAT — Extra: Rust hot path (native PII engine)

## 1. What changed
PII masking can run in an optional Rust extension (`llmgw-native`). It is used automatically when
installed, gives exactly the same output as the Python engine and is 17–21× faster. With a 100 KB
prompt the gateway's overhead drops from 35.8 ms to 8.4 ms. Without the extension nothing changes.

## 2. Prerequisites
- A Rust toolchain (Windows: GNU toolchain plus the `-Cdlltool` setting described in
  [native-pii.md](../features/native-pii.md#build-and-run)); `make env` (adds `LLMGW_NATIVE_PII_ENABLED`).
- Build: `uv sync --group native` (or `make native`).
- Gateway with PII masking on (`LLMGW_PII_MASKING_ENABLED=true`, as in `.env.example`), `make infra`.
- Long-prompt benchmark: `make mock`, gateway with `LLMGW_PROVIDER_BASE_URL=http://127.0.0.1:9100/v1`
  and `LLMGW_CHAOS_ENABLED=false`.

## 3. Scenarios
| # | Type | Action (exact) | Expected result (verifiable) | ✅/❌ |
|---|---|---|---|---|
| 1 | Happy path | `uv run python scripts/bench_pii.py --sizes 1000 10000 20000 100000 500000` | Every size reported (no "engines disagree" error); `evals/results/pii_engines.json` | ✅ 17.1×–21.3×; 100 KB 24.5 → 1.15 ms |
| 2 | Happy path | `uv run python scripts/bench_overhead.py --n 200 --warmup 20 --prompt-chars 100000`, gateway with default settings, then again with `LLMGW_NATIVE_PII_ENABLED=false` | `overhead.bypass.p50_ms` < 10 with the native engine, much higher with Python | ✅ 8.41 ms vs 35.83 ms (20,000 chars: 6.47 vs 12.64; short prompts: 6.14 vs 6.10) |
| 3 | Parity | `uv run --group native pytest tests/infra/test_native.py tests/domain/test_pii.py` | All pass, none skipped (1,500 generated texts, known PII, 3,000-line document, Unicode digit table) | ✅ 73 passed |
| 4 | Live | Gateway on Groq, a ~22,000-character prompt containing `giulia.bianchi@example.org` and `+39 347 555 0123`, asking for a sentence that quotes both | 200; the answer contains the real values; ledger `pii_entities = 2`; `_pii_vault_factory(Settings())` returns `NativeVault`s | ✅ values restored (2/2 natural prompts), `pii_entities=2`, engine `NativeVault` |
| 5 | Edge case | Same request asking for a fixed template `Contact <email> at <phone>` | Known limit: if the model rewrites `[EMAIL_1]` without brackets, the client gets the placeholder (same in Python) | ❌ as documented: answer `Contact EMAIL_1 at PHONE_1` |
| 6 | Fallback | `uv sync` (without `--group native`) in a fresh clone, or `LLMGW_NATIVE_PII_ENABLED=false`; same request as 4 | Same masking and unmasking, Python engine; startup does not fail | ✅ covered by `test_pii_engine_choice`, scenario 2 run with the flag |
| 7 | Error / config | Detector with a validator the engine does not implement; `PiiEngine([("X", "(", None, None, 1)])` | `ValueError` (refused, never run unvalidated) | ✅ unit tests |
| 8 | Regression | `make test`, `uv run --group native pytest --cov`, `cargo fmt --check`, `cargo clippy -D warnings` | Green, 100% coverage | ✅ 569 tests |

## 4. Not covered / known limits
- The extension is not published as a wheel: it is built from source (`native/`) where it is used.
- Masking still runs on the event loop: ~1 ms per 100 KB natively.
- Unicode digits added after Unicode 15.0 may differ between Python 3.12 and the Rust `regex` crate.
