# Project Plans & Milestone Timelines

> **Used by**: `project-plan` (scaffolds milestone breakdowns, dependency DAGs, risk registers, and Mermaid Gantt timelines) and `project-check` (audits critical-path progress, `depends_on` blockers, and stale `Waiting` dependencies against target dates).

## File Naming Convention
- One file per active initiative or multi-milestone project: `projects/<slug>.md` (e.g., `projects/v2-api-migration.md`).
- Every milestone bar in the Mermaid `gantt` chart should reference its corresponding Kaban card ID (`task-XXXX`) so the `projects` board stays the live system of record for execution state while `projects/<slug>.md` captures the narrative timeline and risk posture.

## Project Plan Template (`projects/<slug>.md`)

```markdown
# Project: <Project Title>

- **Slug**: `<project-slug>`
- **Initiative Card**: `task-XXXX` (`projects` board)
- **Goal Alignment**: `<G1–G5 from goals.md>`
- **Executive Sponsor / DRI**: `<Owner / Team from ownership.md>`
- **Target Launch / Deadline**: `YYYY-MM-DD`
- **Status**: `Green` | `Yellow` | `Red` *(Updated: `YYYY-MM-DD`)*

## Objective & Definition of Done
<2–4 sentences describing the concrete business/engineering outcome, measurable exit criteria, and explicit out-of-scope boundaries.>

## Milestone Timeline (Mermaid Gantt)

```mermaid
gantt
    title <Project Title> (Target: YYYY-MM-DD)
    dateFormat YYYY-MM-DD
    axisFormat %b %d

    section Phase 1: Design & Alignment
    M1 Architecture RFC & ADR sign-off [task-0101] :done, m1, 2026-04-01, 2026-04-10
    M2 Security & schema review [task-0102]        :active, m2, after m1, 7d

    section Phase 2: Build & Integration
    M3 Core service v2 implementation [task-0103]  :crit, m3, after m2, 14d
    M4 Partner API contract cutover [task-0104]    :m4, after m2, 10d

    section Phase 3: Rollout & Verification
    M5 Shadow traffic & load test [task-0105]      :crit, m5, after m3 m4, 7d
    M6 Progressive canary & GA [task-0106]         :crit, milestone, m6, after m5, 0d
```

## Milestone Matrix & Dependency DAG

| Milestone | Kaban Card | Owner / Team | Start | Target Due | `depends_on` | Status | Risk |
| --- | --- | --- | --- | --- | --- | --- | --- |
| M1: Architecture RFC & ADR sign-off | `task-0101` | `<Team>` | `YYYY-MM-DD` | `YYYY-MM-DD` | — | `Done` | `Low` |
| M2: Security & schema review | `task-0102` | `<Team>` | `YYYY-MM-DD` | `YYYY-MM-DD` | `task-0101` | `In progress` | `Medium` |
| M3: Core service v2 implementation | `task-0103` | `<Team>` | `YYYY-MM-DD` | `YYYY-MM-DD` | `task-0102` | `Planned` | `High` |
| M4: Partner API contract cutover | `task-0104` | `<Team>` | `YYYY-MM-DD` | `YYYY-MM-DD` | `task-0102` | `Waiting` | `Medium` |
| M5: Shadow traffic & load test | `task-0105` | `<Team>` | `YYYY-MM-DD` | `YYYY-MM-DD` | `task-0103`, `task-0104` | `Planned` | `Medium` |
| M6: Progressive canary & GA | `task-0106` | `<Team>` | `YYYY-MM-DD` | `YYYY-MM-DD` | `task-0105` | `Planned` | `High` |

## Risk Register

| ID | Risk | Likelihood / Impact | Trigger / Early Warning | Mitigation & Fallback | Owner |
| --- | --- | --- | --- | --- | --- |
| R1 | `<e.g., Downstream partner misses contract date>` | `Med / High` | `<No sandbox sign-off by YYYY-MM-DD>` | `<Ship adapter shim to decouple cutover>` | `<Team>` |
| R2 | `<e.g., Load test reveals write contention>` | `Low / High` | `<p99 > 250ms at 2x peak>` | `<Pre-shard hot partition before canary>` | `<Team>` |

## Decision & Check-in Log
- **`YYYY-MM-DD` (`Green`)**: Plan baselined; M1 complete, M2 underway on schedule.
```

## Hygiene Rules
- Keep Kaban cards on the `projects` board linked via `depends_on` so `kaban-dispatcher` and `project-check` can verify real critical-path blockers automatically.
- Mark critical-path bars with `:crit` in the Mermaid `gantt` chart and update target dates whenever a schedule adjustment is approved at the `Review` gate.
- Never include confidential customer PII, credentials, or internal URLs that violate your Org Brain security rules.
