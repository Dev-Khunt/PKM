# Architecture Decision Records (ADRs)

Records approved architectural decisions and deviations from [PROJECT_SPEC.md](../PROJECT_SPEC.md) per [AGENT.md](../AGENT.md).

---

## ADR-001: Free-Tier OpenRouter Fallback Provider (`z-ai/glm-5.3:free`)

- **Date:** 2026-12-21
- **Status:** Accepted
- **Context:**
  - `PROJECT_SPEC.md` originally planned a single primary AI provider (`GroqProvider` with `openai/gpt-oss-120b`) in v1, deferring jobs whenever Groq hits 429 rate limits, upstream outages, or daily quota exhaustion.
  - Because long conversations can span multiple chunks (e.g., 9 chunks for a single long chat), hitting Groq's TPM/daily quota or an upstream error mid-run interrupts extraction until the next window.
- **Decision:**
  - Add a shared synchronous `OpenAICompatibleProvider` base class in `src/pkm/ai/providers/` serving both `GroqProvider` (primary) and `OpenRouterProvider` (automatic fallback).
  - Configure **Z.ai GLM 5.3 free tier (`z-ai/glm-5.3:free`)** via OpenRouter as the default fallback model.
  - Enforce a strict **free-only OpenRouter guard** in both `Settings` and `OpenRouterProvider` requiring OpenRouter model IDs to carry the `:free` suffix so paid models cannot be accidentally invoked.
  - On primary failure (`429` after retries, daily quota exhaustion, auth error, timeout/5xx, or unrepairable structured output), `AIService` records the failed primary attempt in `ai_usage` and immediately executes the same request on the OpenRouter fallback so processing continues smoothly from where it left off.
  - Apply sticky failover for the rest of the run on primary quota/auth exhaustion and bounded cooldown on transient/429 failures.
- **Consequences:**
  - Zero database schema changes needed (`ai_usage` already tracks `provider` and `model`; `knowledge_items` tracks `model_used`).
  - Both providers maintain separate proactive TPM/daily token limiters and separate daily usage queries in `AIUsageRepository`.
  - Automated tests remain 100% offline using `httpx.MockTransport` and `MockAIProvider`.
