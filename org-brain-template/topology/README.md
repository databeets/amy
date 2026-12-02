# System Topology

> **Last updated**: `YYYY-MM-DD`  
> **Purpose**: High-level map of services, datastores, async buses, and trust boundaries so agents (`review-brief`, `review-critique`, `incident-timeline`) understand blast radius and implicit dependencies.

## High-Level Component Map

```mermaid
flowchart LR
    Client["External Clients / Web / Mobile"] --> Edge["API Gateway (Tier-0)"]

    subgraph Core["Core Platform Boundary"]
        Edge --> Auth["Auth Service (Tier-0)"]
        Edge --> AppAPI["Core App API (Tier-1)"]
        AppAPI --> PrimaryDB[("Primary OLTP DB")]
        AppAPI --> Cache[("Shared Cache")]
        AppAPI --> Bus[["Event Bus / Queue"]]
    end

    subgraph Async["Async & Downstream Domains"]
        Bus --> Worker["Async Workers (Tier-1)"]
        Bus --> Billing["Billing / Ledger (Tier-1)"]
        Bus --> Analytics["Data Pipeline (Tier-2)"]
        Billing --> LedgerDB[("Ledger DB")]
        Analytics --> Warehouse[("Analytics Warehouse")]
    end

    Worker --> ExtAPI["Third-Party Providers"]
```

## Critical Dependencies & Known Coupling Hotspots
Document non-obvious coupling that reviewers and incident responders must watch for:

- **`API Gateway -> Auth Service`**: Synchronous call on every request; relies on local JWKS/token cache for graceful degradation if `Auth Service` spikes.
- **`Core App API -> Event Bus`**: Uses transactional outbox in `Primary OLTP DB` to avoid dual-write divergence.
- **`Async Workers -> Third-Party Providers`**: Rate-limited upstream; requires bounded concurrency and dead-letter queues.

## Adding Sub-Topology Maps
For complex domains, add focused files in this folder (e.g., `topology/payments.md`, `topology/data-pipeline.md`) and link them here.
