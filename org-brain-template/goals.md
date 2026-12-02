# Quarterly Goals

> **Period**: `YYYY-Q#` *(e.g. `2026-Q4`)*  
> **Last updated**: `YYYY-MM-DD`  
> **Used by**: `amy-triage`, `amy-morning`, `amy-weekly` to score impact and protect focus.

Keep this list to **3–5 top goals**. If everything is P0, nothing is.

---

## G1: `<Goal Title — e.g., Cut p99 checkout latency and eliminate cascading retry incidents>`
- **Why it matters**: `<1–2 sentence business or reliability rationale>`
- **Success signals**:
  - `<Measurable outcome 1, e.g., p99 < 250ms sustained for 30 days>`
  - `<Measurable outcome 2, e.g., Zero Sev-1/Sev-2 incidents caused by unbounded retries>`
- **Key deliverables / ADRs**: `<Links to ADRs, RFCs, or Kaban cards>`
- **Owner / Partners**: `<Team or role names>`

## G2: `<Goal Title — e.g., Establish v2 platform API boundaries and deprecation path>`
- **Why it matters**: `<Rationale>`
- **Success signals**:
  - `<Measurable outcome 1>`
  - `<Measurable outcome 2>`
- **Key deliverables / ADRs**: `<Links>`
- **Owner / Partners**: `<Teams>`

## G3: `<Goal Title — e.g., Raise Staff-level design review throughput without bottlenecking teams>`
- **Why it matters**: `<Rationale>`
- **Success signals**:
  - `<Measurable outcome 1, e.g., 100% of Tier-1 RFCs receive initial critique within 48h>`
  - `<Measurable outcome 2, e.g., 2 senior engineers mentored into independent RFC reviewers>`
- **Key deliverables / ADRs**: `<Links>`
- **Owner / Partners**: `<Teams>`

---

## Explicit Non-Goals This Quarter
Items we are intentionally deferring or saying "no" to so G1–G3 succeed:
- `<Non-goal 1 — e.g., No multi-region active-active migration until single-region failover is proven>`
- `<Non-goal 2 — e.g., No net-new internal frameworks; consolidate on existing tooling>`

## Triage Scoring Rubric (for `amy-triage`)
- **Impact `3`**: Directly advances or unblocks G1–G3, prevents Sev-1/Sev-2 risk, or resolves a one-way-door architecture decision.
- **Impact `2`**: Useful engineering improvement, cross-team alignment, or mentoring outside top goals.
- **Impact `1`**: Informational, low-leverage, or aligns with an explicit Non-Goal (candidate to delegate or park).
- **Urgency `3`**: Needs action within 24 hours (active incident, hard deadline, blocking multiple engineers).
- **Urgency `2`**: Needs action this week.
- **Urgency `1`**: Flexible / async / backlog.
