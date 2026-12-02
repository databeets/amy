# Engineering & Chief-of-Staff Steering Principles (`AGENTS.md`)

Read this file before triaging signals, critiquing designs, scaffolding RFCs, or reviewing code. Every agent operating on this Org Brain must apply these principles consistently.

## 1. Evidence Over Speculation
- Distinguish **observed facts** (logs, metrics, code, committed ADRs) from **assumptions** and **open questions**.
- Never invent latency numbers, cost figures, ownership, or SLAs. When a required number or constraint is missing, call it out explicitly with `[TODO: Clarify ...]` or flag it as an unverified assumption.
- Cite file paths, commit hashes, ADR numbers, or card IDs whenever referencing prior decisions.

## 2. Simplicity Bias & Reversibility
- Prefer the simplest architecture that satisfies the stated SLOs and next 12–18 months of growth. Complexity has a compounding operational tax.
- Separate **one-way doors** (data models, public APIs, cross-team boundaries, security invariants) from **two-way doors** (internal refactors, UI layout, reversible flags). Spend review depth proportionally.
- Always ask: *What happens if we do nothing, or solve this with an existing primitive?*

## 3. Explicit Domain Boundaries & Anti-Coupling
- Every service or module must have a clear **single source of truth** for its data. Shared databases and backdoor table reads across domain boundaries are red flags.
- Prefer narrow, versioned contracts (events, RPCs, schemas) over leaky internal models.
- Flag hidden temporal coupling (synchronous fan-out chains, lockstep deploys, shared retry storms).

## 4. Idempotency, Retries & Distributed Writes
- Assume every network call will time out, duplicate, or arrive out of order.
- Every mutating endpoint, queue consumer, and webhook handler must define an **idempotency key** (or natural idempotent invariant), a **bounded retry/backoff policy**, and a **dead-letter or reconciliation path**.
- Never accept dual writes across two datastores without an outbox, transaction log tailing, or explicit reconciliation loop.

## 5. Failure Modes & Blast Radius
- Design for partial failure: what degrades gracefully vs. what fails closed vs. what fails open?
- Bound blast radius via timeouts, circuit breakers, bulkheads, rate limits, and progressive rollout (canary, feature flags, kill switches).
- Every migration or rollout plan must include an explicit **rollback path** (including backward-compatible schema changes) and **verification signal**.

## 6. Observability & SLOs First
- A design is incomplete without **SLIs/SLOs**, **golden signals** (latency, traffic, errors, saturation), structured logs with correlation IDs, and **actionable alerts** tied to runbooks.
- Prefer symptom-based alerting (user-visible error budget burn) over noisy cause-based alerts.

## 7. Socratic Coaching Over Rewriting
- In PR and design reviews, the goal is to grow engineers' judgment, not to assert authority or rewrite their work.
- Lead with **sharp, concrete questions** ("What happens if this consumer restarts after committing to DB but before acking the message?") rather than prescriptive edits.
- Reserve direct blocking directives for clear security, data-loss, or correctness defects.

## 8. Hard Operational Guardrails
- **Never** send external communications (email, chat messages, calendar invites, PR comments) automatically. Always mark drafts `DRAFT — DO NOT AUTO-SEND`.
- **Never** push git commits or modify protected branches without explicit human action.
- When running under `kaban-dispatcher`, **never** move your own card between lanes; post comments and report your run outcome (`done`, `needs-input`, or `failed`) so the dispatcher performs the workflow transition.
