# Team, Service & Domain Ownership Map

> **Last updated**: `YYYY-MM-DD`  
> **Used by**: `amy-triage` (delegation routing), `review-brief` (stakeholder discovery), `incident-timeline` & `incident-audit` (blast radius and escalation).

## Domains & Services

| Domain | Service / Component | Owning Team | Tech Lead / Contact | On-Call Rotation | Tier | Key Repos |
| --- | --- | --- | --- | --- | --- | --- |
| `<Core>` | `<api-gateway>` | `<Platform Edge>` | `<@lead-handle>` | `<edge-oncall>` | `Tier-0` | `<org/api-gateway>` |
| `<Identity>` | `<auth-service>` | `<Identity & Access>` | `<@lead-handle>` | `<iam-oncall>` | `Tier-0` | `<org/auth-service>` |
| `<Billing>` | `<ledger-service>` | `<Payments>` | `<@lead-handle>` | `<payments-oncall>` | `Tier-1` | `<org/ledger-service>` |
| `<Data>` | `<event-pipeline>` | `<Data Platform>` | `<@lead-handle>` | `<data-oncall>` | `Tier-1` | `<org/event-pipeline>` |

## Service Tier Definitions
- **Tier-0**: Critical path or shared foundation. Outage halts customer traffic or blocks recovery of other services. Requires 24/7 on-call, tested failover, and Staff/Principal sign-off on one-way-door changes.
- **Tier-1**: Core product capability. Outage degrades key workflows. Requires SLOs, runbooks, and automated rollback.
- **Tier-2**: Internal tooling, analytics, or asynchronous batch jobs. Best-effort recovery within business hours.

## Cross-Cutting Stakeholders & Approvers

| Area | Contact / Group | When to Loop In |
| --- | --- | --- |
| Security & Privacy | `<@security-team>` | AuthN/AuthZ changes, PII storage, new external integrations, crypto |
| SRE / Reliability | `<@sre-team>` | Tier-0 topology changes, new datastores, capacity jumps > 2x |
| FinOps / Infrastructure Cost | `<@finops-contact>` | Projected spend increase > $5k/mo, new GPU/storage tiers |
| Legal / Compliance | `<@compliance-contact>` | Data retention changes, cross-region data residency, audit logs |

## Delegation Rules (for `amy-triage`)
- Prefer routing implementation or team-local operational questions to the owning Tech Lead rather than absorbing them directly.
- Escalate directly to the owner only for cross-domain boundary disputes, Tier-0 architectural risks, or unresolved blockers older than 48 hours.
