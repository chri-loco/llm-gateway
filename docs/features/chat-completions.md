# Chat completions (pass-through)

`POST /v1/chat/completions` accepts the OpenAI request format and forwards it to one
OpenAI-compatible provider (default: Groq). Apps change only `base_url`; the client picks the model
per request. Recommended on the Groq free tier: `openai/gpt-oss-120b` — free-tier limits are per
model and identical for `gpt-oss-20b` and `gpt-oss-120b` (30 RPM, 1K requests/day, 8K TPM,
200K tokens/day, checked 2026-12-10), so the larger model costs no extra quota.

## Request flow

```mermaid
sequenceDiagram
    participant C as Client
    participant A as api/chat.py
    participant S as services/chat.py
    participant P as infra/providers/openai_compatible.py
    participant U as services/usage.py
    C->>A: POST /v1/chat/completions (+ X-LLMGW-* headers)
    A->>A: validate body (400 OpenAI error if invalid), reject stream=true
    A->>S: complete(request, RequestContext)
    S->>P: complete(request)
    P-->>S: ProviderReply (status, body, usage) — never raises
    S-->>A: ChatOutcome (status, body, UsageRecord with tokens, cost, latency)
    A-->>C: provider status + body, X-Request-ID header
    A-)U: background: record_usage(sinks, record), queued, written in batches every 0.5 s
```

## Modules

| Module | Logic |
|---|---|
| `app/api/chat.py` | Route handler. Depends on `authorize` (`app/api/deps.py`): with auth on, the virtual key is checked before anything else (refusals: 401/429/503, see [governance.md](governance.md)), the tenant and key id come from the key and the rate-limit headers are added to the response. Reads attribution headers `X-LLMGW-Tenant` (default `anonymous`, ignored with auth on), `X-LLMGW-Feature` (default `unknown`), `X-LLMGW-Prompt-Version` (optional), each length-limited. Generates a `request_id` (UUID4 hex) returned as `X-Request-ID`. Rejects `stream=true` with 400 `stream_unsupported` before calling the provider. Adds tenant, model, tokens and cost as span attributes (never prompts). Schedules the usage record **after** the response, so the ledger never adds latency. |
| `app/api/errors.py` | On `/v1/*` paths, FastAPI's 422 validation errors become OpenAI-style 400 `invalid_request_error` with a `field: problem` message, so OpenAI SDKs raise their normal `BadRequestError`. Other paths keep FastAPI's 422. `AccessDenied` (governance refusals) becomes the matching OpenAI error with its status and headers (`Retry-After`, `x-ratelimit-*`). |
| `app/api/deps.py` | Dependencies that return the `ChatService` and usage sinks created in the app lifespan (`app.state`); tests override them with fakes. `authorize` reads `Authorization: Bearer` and calls `AccessService.authorize` (or returns None when auth is off). |
| `app/domain/chat.py` | `ChatCompletionRequest` types only what the gateway reads (`model`, `messages`, `temperature`, `max_tokens`, `stream`) and keeps every other OpenAI field as an extra, forwarded untouched (tools, `top_p`, `response_format`...). `TokenUsage.from_response` reads `usage` defensively (missing or invalid counters become 0). `ProviderReply` is the uniform result of a provider call; `openai_error` builds OpenAI error bodies. |
| `app/domain/ports.py` | `ChatProvider` and `UsageSink` protocols: services depend on these, `infra/` implements them. |
| `app/services/chat.py` | `ChatService.complete` timestamps the request (injected clock), measures provider latency (injected monotonic timer), prices the tokens and builds the `UsageRecord`, for successes **and** failures. No cache or retry yet (M2, M3). |
| `app/infra/providers/openai_compatible.py` | POSTs to `{base_url}/chat/completions` with `Authorization: Bearer <key>` (omitted if no key), dropping `None` fields. Maps failures to OpenAI-format replies: timeout → 504 `timeout`; connection error → 502 `upstream_error`; non-JSON or non-object body → 502 (or the provider's own error status). Provider error statuses (429, 5xx, 4xx) and bodies pass through unchanged. Error messages never contain the API key. |

## Failure modes

| Situation | Client sees | Recorded |
|---|---|---|
| Invalid body | 400 `invalid_request_error` | no (provider not called) |
| `stream=true` | 400 `stream_unsupported` | no |
| Provider 429 / 5xx / 4xx | provider's status and body | yes, with that status, 0 tokens |
| Provider timeout (`LLMGW_PROVIDER_TIMEOUT_S`) | 504 `timeout` | yes |
| Provider unreachable | 502 `upstream_error` | yes |
| Ledger or collector down | normal response | warning logged, see [usage-ledger.md](usage-ledger.md) |

## Limits (current milestone)

- No streaming, no `/v1/models`, no auth (bound to `127.0.0.1`; virtual keys arrive in M4).
- One provider; retry, fallback and circuit breaker arrive in M3.
