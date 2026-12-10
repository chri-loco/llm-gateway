# Rust hot path: native PII engine (extra)

PII masking ([governance.md](governance.md#pii-masking-appdomainpiipy-appserviceschatpy)) scans
every message of every request before the cache and the provider see it. In Python its cost grows
with the prompt: ~0.25 ms per 1,000 characters, all of it on the event loop, so a 100 KB RAG
prompt blocked the gateway for ~25 ms and pushed the proxy overhead to 36 ms. The native engine is
the same detectors in Rust: **17–21× faster**, output byte-for-byte identical, and the gateway's
overhead stays under 10 ms with 100 KB prompts.

It is optional. Without the `llmgw-native` package the gateway runs the Python reference engine,
with the same behaviour.

## Why this part, and only this part

The M6 profile ([benchmarks.md](benchmarks.md)) is flat for short prompts: what is left is FastAPI,
httpx and OpenTelemetry, which a Rust module inside the process cannot remove. Only work that grows
with the input remained worth moving. The other candidate, the cache key (canonical JSON + SHA-256),
already runs in C (`json`, `hashlib`).

| Prompt | Python mask | Native mask | Gateway overhead p50, Python engine | Native engine |
|---|---|---|---|---|
| short (benchmark prompt; 1,000 chars for masking) | 0.22 ms | 0.013 ms | 6.1 ms | 6.1 ms |
| 20,000 chars | 4.9 ms | 0.24 ms | 12.6 ms | **6.5 ms** |
| 100,000 chars | 24.5 ms | 1.15 ms | 35.8 ms | **8.4 ms** |
| 500,000 chars | 124 ms | 6.6 ms | — | — |

Masking times come from `scripts/bench_pii.py` (`evals/results/pii_engines.json`). Overheads come from
`scripts/bench_overhead.py --prompt-chars N` against the mock provider, PII masking on
(`evals/results/long_prompts/{python,native}_<chars>.json`). Same laptop as M6.

## How it stays identical to Python

| Part | Logic |
|---|---|
| `app/domain/pii.py` | Remains the reference implementation and the single source of the detectors. Each `Detector` has a kind, a regex, an optional validator, and two hints for the native engine: `charset` (a character class that contains every character a match can contain) and `min_len` (the fewest characters of a match that passes the validator). |
| `app/domain/ports.py` | `PiiMasker`: `entities`, `mask(text)`, `unmask(text)`. `PiiVault` and the native vault both satisfy it; `mask_request`/`unmask_body` and `ChatService` only see the port. |
| `app/infra/native.py` | `engine_spec` turns the detectors into `(kind, pattern, validator name, charset, min_len)` tuples. Validators are referenced by name (`luhn`, `iban`, `phone_digits`). A detector with a validator the engine does not implement is refused (`ValueError`) rather than run unvalidated. `native_vault_factory` imports `llmgw_native`, compiles the engine once and returns its per-request vault maker, or None (logged) when the package is missing. |
| `app/main.py` | `_pii_vault_factory`: native engine when `LLMGW_NATIVE_PII_ENABLED` (default true), PII masking is on and the package is installed; otherwise `PiiVault`. Injected into `ChatService(pii_vault=...)`. |
| `native/` (crate `llmgw_native`, PyO3 + maturin) | Receives the patterns from Python, so they cannot drift. Applies detectors one after the other on the output of the previous one, as Python does, with the same placeholder numbering. Validators are ported exactly: Luhn, mod-97 without big integers, digit counts. `unmask` uses Aho-Corasick. |
| `native/src/digits.rs` | Python's `\d` and `int(c)` accept every Unicode decimal digit (Arabic-Indic, Devanagari, …). The first code point of each of the 68 digit runs is generated from Python's `unicodedata`; a test compares the native digit values with `unicodedata` for every code point up to U+2FFFF. |

**Engine.** Patterns without lookarounds (EMAIL, IBAN) run on the linear-time `regex` crate: 150×
and 13× faster than Python's backtracking `re`. Patterns with lookarounds (CARD, PHONE, IP) need
backtracking semantics; `fancy-regex` provides them but, scanning a whole document, was *slower*
than Python: CARD 5.0 vs 3.8 ms, PHONE 5.9 vs 3.6 ms, IP 16.5 vs 11.9 ms on 100 KB. The first native
version was therefore no faster than Python overall (29 vs 25 ms). So the linear engine first finds the maximal runs of
`charset` characters at least `min_len` long (`[\d -]{13,}` for cards). The backtracking matcher
then sees only those runs, plus one character of context on each side, because these lookarounds
look at a single character. Every Python match lies inside such a run, so the matches are the same,
and in ordinary text there are few such runs.

**Proof of parity**, in the test suite:
- `tests/domain/test_pii.py`: the hints hold for known PII and for 300 generated texts. Every match
  fits `charset`, and every match that passes validation is at least `min_len` long.
- `tests/infra/test_native.py`: both engines are compared on 1,500 generated texts, on every known
  PII fragment and on a 3,000-line document. The masked text, entity count, per-kind counts and
  unmask must match. It also covers placeholders kept across the messages of one request, the
  Unicode digit table, and errors for bad patterns or validators.
- CI builds the extension (`uv sync --group native`) and fails if it is missing, so these tests
  never silently skip there. It also runs `cargo fmt --check` and `cargo clippy -D warnings`.

## Build and run

```bash
uv sync --group native        # builds native/ with maturin (needs a Rust toolchain); `make native`
uv run python scripts/bench_pii.py
LLMGW_NATIVE_PII_ENABLED=false uv run dev   # force the Python engine
```

| Module | Logic |
|---|---|
| `scripts/bench_pii.py` | Builds deterministic documents of 1K to 500K characters: prose with numbers, dates, ids and some e-mails, phones, cards, IBANs and IPs. It refuses to time the engines if they disagree on any of them (`AssertionError`), then reports the median `mask` time with a fresh vault per run. Exits with a hint when `llmgw-native` is not installed. |
| `scripts/bench_overhead.py --prompt-chars N` | Appends an N-character `bench_pii.document` to every benchmark prompt ([benchmarks.md](benchmarks.md)). |

**Windows without Visual Studio.** The extension builds with Rust's GNU toolchain. PyO3 links
`python3.dll` through rustc's raw-dylib support, which needs `dlltool`. The GNU `dlltool` bundled
with the toolchain needs an assembler that is not shipped, so cargo is pointed at `llvm-dlltool`
(the `llvm-tools` component's `llvm-ar.exe` copied as `dlltool.exe`). This is done with
`-Cdlltool=...` in the user-level `CARGO_HOME/config.toml`. Linux and macOS need nothing special.

## Limits

- A model that rewrites a placeholder (`EMAIL_1` without brackets) defeats unmasking: the client
  gets the placeholder, never the value. Seen live once with a prompt that asked for a fixed
  template (`Contact <email> at <phone>`); natural requests kept `[EMAIL_1]`. It is a property of
  placeholder masking, the same with both engines.
- A placeholder-shaped string already present in the input (`[EMAIL_1]`) cannot round-trip: unmask
  replaces it too. This is the same in both engines and existed before; the parity test checks they
  agree on it.
- Python 3.12 uses Unicode 15.0 and the `regex` crate a newer version: digits added after Unicode
  15.0 could match `\d` natively and not in Python. No such character appears in real PII.
- Masking still runs on the event loop: 1.2 ms for 100 KB is small, but a multi-megabyte prompt
  would still block it for a few ms. Releasing the GIL and running it in a worker thread would
  remove that.
