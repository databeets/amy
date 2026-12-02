# Postmortems & Systemic Theme Rollups

> **Used by**: `incident-audit` (cross-incident pattern mining and runbook drift detection) and `review-critique` (grounding critiques in real past failures).

## File Naming Convention
- Individual incident digests: `YYYY-MM-DD-inc-XXXX-<short-slug>.md`
- Periodic systemic rollups: `rollup-YYYY-Q#.md`

## Digest Template
Keep each postmortem digest concise, blameless, and machine-readable so `incident-audit` can reliably extract recurring root causes and promised action items:

```markdown
# INC-XXXX: <Concise Title>

- **Date**: YYYY-MM-DD
- **Severity**: Sev-1 | Sev-2 | Sev-3
- **Duration**: <e.g., 42m>
- **Blast Radius**: <Affected services, regions, % of traffic/customers>
- **Owning Team**: <Team>
- **Contributing Factors**: <e.g., retry-storm, missing-timeout, schema-migration, config-drift>

## Summary
<3–5 sentences: what broke, why it escaped detection/mitigation, and how service was restored.>

## Trigger vs. Systemic Root Causes
- **Trigger**: <Immediate catalyst>
- **Systemic factors**: <Underlying design, coupling, or operational gaps>

## Action Items
- [ ] `[AI-1]` <Concrete safeguard> — **Owner**: `<team>` — **Target**: `YYYY-MM-DD` — **Runbook/Code ref**: `<path or link>`
- [x] `[AI-2]` <Completed safeguard> — **Verified**: `YYYY-MM-DD`
```

## Hygiene Rule
During weekly or monthly audits, run `incident-audit` to verify that checked-off or overdue `[AI-*]` items actually exist in current runbooks, alerts, and standards — not just in closed tickets.
