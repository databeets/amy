# Staff Architecture Review Checklist

Compact multi-lens rubric used by `review-critique`, `writing-redteam`, and design reviews. Focus on material risks rather than style nits.

---

## 1. SRE / Reliability & Chaos Lens
- **Failure modes**: What happens when every downstream dependency is slow (10x latency), returning 5xx, or unreachable? Are timeouts explicit, bounded, and shorter than upstream deadlines?
- **Idempotency & retries**: Are all writes and event handlers idempotent? Are retries capped with exponential backoff + jitter? Can retries amplify a brownout into a retry storm?
- **State & dual writes**: Is there a single source of truth? If two stores are updated, is there a transactional outbox or reconciliation job?
- **Degradation & load shedding**: Are bulkheads, rate limits, and circuit breakers defined? What degrades gracefully vs. fails closed?
- **Rollout & rollback**: Can the change be rolled out progressively (canary / feature flag)? Is rollback safe after new data or schema versions are written?
- **Observability**: Are SLIs/SLOs, golden-signal dashboards, correlation IDs, and actionable runbook-linked alerts specified before launch?

## 2. Security & Compliance Lens
- **Trust boundaries & AuthN/AuthZ**: Where is identity verified, and where is authorization enforced (defense in depth, not edge-only)? Are tenant isolation invariants enforced at the data layer?
- **Least privilege**: Do services, jobs, and tokens have minimal scopes and short lifetimes? Are secrets stored outside code, logs, and config repos?
- **Input & injection surfaces**: Are untrusted inputs (including LLM prompts, webhooks, file uploads, and serialized payloads) validated, size-bounded, and isolated?
- **Data classification & retention**: Is PII/sensitive data classified, encrypted in transit and at rest, redacted from logs/traces, and bound to a retention/deletion policy?
- **Auditability**: Are privileged actions and state mutations logged with actor, timestamp, and target?

## 3. FinOps & Scale Lens
- **Unit economics**: What is the cost driver per request, per tenant, or per GB? What happens to monthly spend at 5x and 10x current volume?
- **Cardinality & storage growth**: Are metric labels, log volume, indexes, and queue retention bounded? Could an unbounded cardinality explosion spike observability bills?
- **Hot keys & skew**: How does the partitioning/sharding strategy behave under a 100x hot tenant or bursty traffic spike?
- **Egress & cross-AZ traffic**: Are chattiness, large payload fan-out, and cross-region/cross-AZ data transfers minimized?
- **Idle & lifecycle costs**: Are TTLs, compaction, archival tiers, and autoscaling floor/ceiling limits defined?

## 4. API, Schema & Organizational Evolution Lens
- **Backward compatibility**: Are API and schema changes additive (expand-contract)? Can old and new versions coexist during rolling deploys?
- **Contract ownership**: Are error codes, pagination, rate-limit headers, and deprecation windows explicit?
- **Operational ownership**: Who gets paged at 3 AM for this component? Is the on-call load sustainable for the owning team?
- **Simpler alternative**: Could 80% of the value be delivered with an existing service or half the moving parts?
