# Governance: virtual keys, rate limits, budgets, PII masking

The gateway holds the provider keys. Clients get **virtual keys** instead: one per app or team,
revocable on their own, each tied to a tenant that pays for its traffic. Before a request reaches the
cache or a provider, the gateway checks the key, the key's rate limit and the tenant's monthly budget.
With PII masking on, emails, IBANs, card numbers, phone numbers and IP addresses are replaced by
placeholders before anything leaves the gateway.

## Request flow

```text
Authorization: Bearer llmgw_...                                   (app/api/deps.py: authorize)
  → key unknown, revoked or missing    → 401 invalid_api_key
  → key store unreachable, not cached  → 503 auth_unavailable
  → token bucket of the key empty      → 429 rate_limit_exceeded  + Retry-After
  → tenant spend ≥ monthly budget      → 429 insufficient_quota
  → allowed: tenant and key id come from the key; x-ratelimit-* headers on the response
mask PII (optional) → cache → router → provider → unmask the answer → usage record (key_id, pii_entities)
```

Refusals use the OpenAI error format and status codes, so the OpenAI SDKs raise their usual
`AuthenticationError` / `RateLimitError` and honour `Retry-After`. No refused request reaches a
provider, and none is written to the ledger (a client spraying bad keys must not be able to fill the
database). They are counted in `llmgw_access_denied_total{code, tenant}` instead.

With auth on, **the tenant comes from the key**: `X-LLMGW-Tenant` is ignored, so a client cannot bill
(or read the cache of) another tenant. `X-LLMGW-Feature` and `X-LLMGW-Prompt-Version` still come from
headers. With `LLMGW_AUTH_ENABLED=false` the M1 behaviour applies (tenant from the header, no rate
limits, no budgets).

## Keys (`app/domain/access.py`, `app/infra/key_repository.py`)

| Piece | Logic |
|---|---|
| `new_api_key` | `llmgw_` + `secrets.token_urlsafe(32)` (256 bits). The prefix makes leaked keys easy to recognise by secret scanners. |
| `hash_key` | SHA-256 hex. Only the hash is stored (`api_keys.key_hash`, unique). A fast unsalted hash is enough here: the key is 256 random bits, so it cannot be brute-forced, and a lookup stays one index hit. Password hashing (bcrypt/argon2) would add ~100 ms per request for no gain. |
| `display_prefix` | First 12 characters (`llmgw_` + 6), shown in listings to recognise a key; not enough to use it. |
| `bearer_token` | Parses `Authorization: Bearer <token>` (case-insensitive scheme); anything else counts as no key. |
| `ApiKey`, `Tenant`, `Principal` | Stored key (never the plaintext), tenant with optional `monthly_budget_usd`, and the verified caller with its effective rpm limit. |
| `AccessDenied` and subclasses | `InvalidKey` (401), `AuthUnavailable` (503), `RateLimited` (429, carries the rate-limit headers), `BudgetExceeded` (429 `insufficient_quota`). Messages never contain the key. |
| `month_period`, `month_bounds` | Budget periods are calendar months in UTC (`YYYY-MM`) and their `[start, end)` range. |
| `SqlKeyStore` | `KeyStore` on the `tenants` and `api_keys` tables (`app/infra/db.py`). `find_key` is one indexed join (key + tenant budget). `create_key` creates the tenant on the fly (`INSERT ... ON CONFLICT DO NOTHING`) in the same transaction; `set_budget` is an upsert; `revoke_key` keeps the first revocation time. |

Tables (migration `0004`): `tenants(name PK, monthly_budget_usd NUMERIC(18,6), created_at)` and
`api_keys(id, tenant FK, name, prefix, key_hash UNIQUE, rpm_limit, created_at, revoked_at)`.
`usage_records` gains `key_id` and `pii_entities`, plus an index on `(tenant, created_at)` for budget
rebuilds.

## Authorization service (`app/services/access.py`)

`AccessService.authorize(raw_key)` runs the checks in order: key, rate limit, budget. Rate limiting
comes first so a flood is stopped before it costs a spend lookup.

**Key cache.** Lookups are cached in process for `LLMGW_KEY_CACHE_TTL_S` (30 s), unknown keys
included, so repeated bad keys do not hit Postgres. The cache is capped (10 000 entries, cleared
when full). A revocation or budget change made through this instance's admin API evicts the entries
at once; other instances see it within the TTL.

**Failure policy.**

| Dependency down | Behaviour | Why |
|---|---|---|
| Key store (Postgres) | Serve the cached entry even if expired; a never-seen key gets 503 | Authentication must fail closed, but known clients keep working through a short DB outage |
| Rate limiter (Redis) | Allow, log a warning | Losing a limit for a few seconds is better than refusing every client |
| Spend store (Redis/ledger) | Allow, log a warning | Same: budgets are a cost control, not a security boundary |

**Key management.** The service also creates keys (the plaintext is returned once and never
stored), lists, revokes, sets budgets and reports a tenant's spend (`tenant_status`). `AccessEvents`
(`OtelAccessMetrics` in `app/infra/telemetry.py`) receives every refusal for metrics.

## Rate limiting (`app/domain/ratelimit.py`, `app/infra/redis_ratelimit.py`)

A **token bucket** per key: capacity = the key's requests per minute (`rpm_limit`, default
`LLMGW_DEFAULT_RPM_LIMIT`), refilled continuously at `rpm / 60` tokens per second. A request takes one
token or is refused with the time until one is available (`Retry-After`, rounded up). Compared with a
fixed one-minute window, there is no double burst at the window edge, and the state is two numbers.

`take_token` is the reference algorithm, unit-tested in pure Python. `RedisRateLimiter` runs the same
arithmetic as a Lua script (`TAKE_TOKEN_LUA`), so read-refill-take-write is atomic across gateway
instances. It uses the **Redis server clock** (`TIME`), so instances with skewed clocks share one
consistent bucket. The hash `llmgw:rl:<key id>` expires after 120 s idle (a bucket is full again
after 60 s, so an expired bucket and a full one behave the same). Responses carry OpenAI's
`x-ratelimit-limit-requests` and `x-ratelimit-remaining-requests`.

## Budgets (`app/infra/spend.py`, `app/infra/usage_repository.py`)

A tenant's budget is a list-price cap per calendar month (UTC). The spend that counts is
`cost_usd + verifier_cost_usd` of every request, cache hits included (only their verifier cost).

Checking `SUM(cost)` in SQL on every request would be too slow, so `RedisSpendStore` keeps a counter
`llmgw:spend:<tenant>:<YYYY-MM>`:

- **Read** (`spent`): one `GET`. If the counter is missing (first use, Redis restart or eviction), it
  is rebuilt from the ledger (`SqlUsageRepository.tenant_spend`, a range scan on
  `(tenant, created_at)`) and set with `SET NX` and a 40-day TTL. The ledger stays the source of
  truth.
- **Write** (`record`, a `UsageSink`): after each request, `INCRBYFLOAT` the cost, **only if the
  counter exists** (Lua `INCR_IF_EXISTS_LUA`). A missing counter is not created from one request: the
  next read rebuilds it from the ledger, which already has that request because the ledger sink runs
  first (sink order is set in `app/main.py`).

Trade-offs:

- The check runs **before** the request, so the request that crosses the budget is served. Overshoot is
  at most one request per concurrent caller. A pre-request estimate would need the answer's length.
- A request recorded between the ledger sum and the `SET NX` can be missed once; the drift is one
  request and disappears when the counter is rebuilt.
- Without the ledger (`LLMGW_USAGE_LEDGER_ENABLED=false`), missing counters start at zero.

## PII masking (`app/domain/pii.py`, `app/services/chat.py`)

With `LLMGW_PII_MASKING_ENABLED=true`, `ChatService` masks the request **first**, so the cache, the
semantic verifier and the provider only ever see placeholders, and unmasks the answer just before it
goes back to the client:

```text
client:   "Write to mario.rossi@example.com from 10.0.0.1"
provider: "Write to [EMAIL_1] from [IP_1]"       → "Dear [EMAIL_1], ..."
client:   "Dear mario.rossi@example.com, ..."
```

| Detector | Pattern | Validation |
|---|---|---|
| `EMAIL` | `local@domain.tld` | none |
| `IBAN` | 2 letters + 2 digits + 11-30 alphanumerics, spaces allowed | ISO 13616 mod-97 |
| `CARD` | 13-19 digits, spaces or dashes allowed | Luhn |
| `PHONE` | `+` international prefix, `(415) 555-2671`, or `415-555-2671` | 8-15 digits (E.164) |
| `IP` | IPv4, each octet 0-255 | none |

The detectors favour **precision over recall**. Checksums reject order ids and wrong numbers, and
phone numbers need a recognisable layout. Dates, amounts, version strings and bare national numbers
are left alone, because a false positive changes the meaning of the prompt. Names and postal
addresses need entity recognition (NER) and are not detected.

Detectors are `Detector` records (kind, regex, validator, plus `charset`/`min_len` hints used only
by the native engine). `PiiVault` is the reference implementation of the `PiiMasker` port; with
the optional `llmgw-native` package installed, the same detectors run in Rust, 17–21× faster with
identical output ([native-pii.md](native-pii.md)).

`PiiVault` holds the mapping for one request, in memory only. The same value always gets the same
placeholder (`[EMAIL_1]` twice), so the model can still tell that two mentions are the same person.
Masking covers string contents and `text` parts of every message; unmasking covers
`choices[].message.content`.

Two requests that differ only in their PII values mask to the same text, so they **share a cache
entry**, and each client gets the answer unmasked with its own values. This is safe because the
provider never saw the values, so its answer cannot depend on them.

`UsageRecord.pii_entities` (ledger, span attribute `llmgw.pii.entities`, metric
`llmgw_pii_entities_total`) counts the distinct values masked. The values themselves are never
logged, traced or stored.

## Admin API (`app/api/admin.py`)

Same `X-LLMGW-Admin-Token` as the resilience endpoints. Every route returns 409 when auth is
disabled.

| Route | Effect |
|---|---|
| `POST /admin/keys` | Body `{"tenant", "name", "rpm_limit"?}` → 201 with the key, **including its plaintext `key`, shown only here** |
| `GET /admin/keys?tenant=` | Keys, newest first: id, tenant, name, prefix, rpm limit, created/revoked times (never the plaintext or hash) |
| `DELETE /admin/keys/{id}` | Revoke; 404 for an unknown id |
| `PUT /admin/tenants/{tenant}/budget` | Body `{"monthly_budget_usd": "10"}` (or `null` to remove the cap); creates the tenant if new |
| `GET /admin/tenants/{tenant}` | `{name, monthly_budget_usd, period, spent_usd}`; 404 for an unknown tenant |

```bash
curl -s -X POST localhost:8000/admin/keys -H "X-LLMGW-Admin-Token: $LLMGW_ADMIN_TOKEN" \
     -H "Content-Type: application/json" -d '{"tenant": "team-search", "name": "backend", "rpm_limit": 120}'
```

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `LLMGW_AUTH_ENABLED` | `true` | Require a virtual key on `/v1`; tenant from the key |
| `LLMGW_KEY_CACHE_TTL_S` | `30` | In-process key cache lifetime (and propagation delay of revocations to other instances) |
| `LLMGW_RATE_LIMIT_ENABLED` | `true` | Enforce per-key rpm limits (needs auth and Redis) |
| `LLMGW_DEFAULT_RPM_LIMIT` | `60` | Limit of keys created without their own |
| `LLMGW_BUDGET_ENABLED` | `true` | Enforce tenant monthly budgets (needs auth and Redis) |
| `LLMGW_PII_MASKING_ENABLED` | `false` (`.env.example`: `true`) | Mask PII before calling providers |

## Measured (2026-12-10, live UAT, Groq free tier)

- Rate limit: a key with `rpm_limit=3` served 3 requests and refused the 4th with 429 and
  `Retry-After: 19` (time to the next token at 1 token per 20 s); the request after the wait succeeded.
- Budget: with a $0.000001 budget, the next request was refused with `insufficient_quota`. Deleting the
  Redis counter and reading it again rebuilt the same value from the ledger (`0.00010324`).
- PII: an email and an Italian mobile number were masked (`pii_entities=2`) and restored in the answer.
  No Redis entry and none of the 46 traces of the run contained the values.
- Overhead: exact cache hits through key auth, rate limit and budget check: p50 13.4 ms, p95 22.5 ms
  end to end on the dev laptop (n=40, client and gateway on the same machine).
