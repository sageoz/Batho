---
sidebar_position: 1
title: "Whitepaper Overview"
description: "Batho v2.1.0 Technical Whitepaper — Bidirectional AST Traversal & Hypergraph Orchestrator"
---

# Batho v2.1.0 Technical Whitepaper

## Bidirectional AST Traversal & Hypergraph Orchestrator

**Document Version:** 2.1.0  
**Date:** December 2026  
**Classification:** Public — Enterprise Technical Reference  
**Author:** Batho Core Team  
**Status:** Production-Ready

---

## Executive Summary

Batho (Bidirectional AST Traversal & Hypergraph Orchestrator) is a deterministic, production-grade code intelligence engine that transforms raw codebases into queryable, time-aware structured hypergraphs. Version 2.1.0 delivers a unified configuration schema (`batho.yaml`), a high-performance Arrow IPC Bundle storage format, lossless bidirectional traversal support, a streamlined CLI interface, and an Arrow-backed columnar graph backend with auto-selection for memory-efficient large-codebase indexing. Building on 2.0.0's graph-accuracy overhaul, 2.1.0 adds the persistent agent layer (`.batho/agent/` with append-only refinement journal and automatic replay across rebuilds), ownership-atom community detection (classes cluster as indivisible units), the `.batho/report/overview.md` + `.batho/review/review.md` report pair, 13 merged read-only MCP tools with durable sessions (SQLite-backed, restart-surviving, auto-resumed), a supervised refinement-trial CLI (`batho refine`), config vNext with a clean-upgrade shim for removed keys, and a CI benchmark-gate harness. Batho is designed for polyglot enterprises managing millions of lines of code across hundreds of repositories.

**Key Value Propositions**

| Metric | Value |
|--------|-------|
| Supported Languages | 34 (27 tree-sitter grammars + 7 native parsers) |
| Context Compression | Up to 10x for LLM injection |
| Incremental Patch Speed | 10–100x faster than full re-index |
| Test Coverage | 4,133 automated tests |
| Cold Build Budget | ≤60 s gate (≈50 s on the reference repo) |
| Cache Hit Rate | >95% on typical PR-sized changes |
| Snapshot Retention | 90 days default, configurable |
| Max Indexed Files | 200,000 per repository |

---

## System Architecture at a Glance

```mermaid
%%{init: {'theme': 'base', 'themeVariables': { 'primaryColor': '#e3f2fd', 'primaryTextColor': '#1565c0', 'primaryBorderColor': '#1976d2', 'lineColor': '#42a5f5', 'secondaryColor': '#f3e5f5', 'tertiaryColor': '#e8f5e9'}}}%%
flowchart TB
    subgraph Input["Source Inputs"]
        REPO["Git Repository<br/>(34 Languages & Formats)"]
        CFG["batho.yaml Configuration"]
    end

    subgraph Engine["Batho Core Engine"]
        EX["AST Extractor<br/>(tree-sitter)"]
        CG["Code Graph<br/>(InMemoryGraph / ArrowGraph + SymbolIndex)"]
        BSG["BSG Engine<br/>(Compression + Plugin Rules)"]
        TM["Time Machine<br/>(Snapshots and Patches)"]
    end

    subgraph Output["Output Artifacts"]
        CLI["batho CLI<br/>(Commands and Queries)"]
        BUNDLE["Arrow IPC Bundle<br/>(.batho/artifact/)"]
    end

    REPO -->|"Parse"| EX
    CFG -->|"Configure"| BSG
    EX -->|"Entities"| CG
    CG -->|"Graph"| BSG
    BSG -->|"Compressed BSG"| TM
    TM -->|"Query"| CLI
    TM -->|"Serialize"| BUNDLE
    BUNDLE -->|"Query/Load"| CLI

    style Input fill:#e3f2fd,stroke:#1976d2,stroke-width:2px
    style Engine fill:#e8f5e9,stroke:#388e3c,stroke-width:2px
    style Output fill:#fff3e0,stroke:#f57c00,stroke-width:2px
```

**Figure 1: Batho v2.0.0 System Architecture Overview** - High-level data flow from source inputs through the core engine to consumption interfaces.

---

## List of Figures

| Figure | Title | Section |
|--------|-------|---------|
| Figure 1 | Batho v2.0.0 System Architecture Overview | Overview |
| Figure 2 | High-Level System Architecture | Architecture Overview |
| Figure 3 | Data Flow Pipeline | Architecture Overview |
| Figure 4 | Subsystem Interactions | Core Subsystems |
| Figure 5 | Graph Consistency Model | Code Graph Engine |
| Figure 6 | Cross-File Resolution Process | Code Graph Engine |
| Figure 7 | Token Budget Algorithm | BSG Compression |
| Figure 8 | Incremental Patch Lifecycle | Time Machine |
| Figure 9 | Security Architecture Overview | Security & Governance |
| Figure 10 | Zero-Code-Execution Guarantee | Security & Governance |
| Figure 11 | BSG Interceptor Pipeline | Security & Governance |
| Figure 12 | Interceptor Sequence | Security & Governance |
| Figure 13 | Audit Logging Pipeline | Security & Governance |
| Figure 14 | Integrity Chain | Security & Governance |
| Figure 15 | Chain of Custody Flow | Security & Governance |
| Figure 16 | Threat Model | Security & Governance |
| Figure 17 | Cache Strategy | Performance & Scalability |
| Figure 18 | Deployment Architecture | Deployment & Operations |
| Figure 19 | Configuration Loading Flow | Deployment & Operations |
| Figure 20 | CI/CD Pipeline Flow | Deployment & Operations |
| Figure 21 | Command Taxonomy | Deployment & Operations |
| Figure 22 | Monitoring Stack | Deployment & Operations |
| Figure 23 | Backup Flow | Deployment & Operations |
| Figure 24 | Schema Dependency Graph | Appendix |
| Figure 25 | Arrow Bundle Architecture | Storage & Persistence Layer |
| Figure 26 | MVCC Generation Lifecycle | Storage & Persistence Layer |
| Figure 27 | Arrow Store Compaction Pipeline | Storage & Persistence Layer |
| Figure 28 | Unified Cache Architecture | Storage & Persistence Layer |
| Figure 29 | Dependency Indexing Pipeline | Dependency Intelligence |
| Figure 30 | Integrity Check & Repair Pipeline | Integrity & Repair System |
| Figure 31 | Orchestrator → Module Delegation Flow | Infrastructure & Shared Services |
| Figure 32 | Plugin Dependency Graph | BSG Compression |

---

## Table of Contents

1. [Architecture Overview](/docs/whitepaper/architecture)
2. [Core Subsystems](/docs/whitepaper/core-subsystems)
3. [Storage & Persistence Layer](/docs/whitepaper/storage)
4. [Deterministic Code Graph Engine](/docs/whitepaper/code-graph)
5. [BSG Compression & LLM Injection](/docs/whitepaper/bsg-compression)
6. [Dependency Intelligence](/docs/whitepaper/dependency)
7. [Time Machine & Incremental Patching](/docs/whitepaper/time-machine)
8. [Integrity & Repair System](/docs/whitepaper/integrity)
9. [Security & Governance](/docs/whitepaper/security)
10. [Performance & Scalability](/docs/whitepaper/performance)
11. [Infrastructure & Shared Services](/docs/whitepaper/infrastructure)
12. [Deployment & Operations](/docs/whitepaper/deployment)
13. [Appendix: Schema Reference](/docs/whitepaper/appendix)

---

## Document Control

| Version | Date | Author | Changes |
|---------|------|--------|---------|
| 2.1.0 | 2026-12-21 | Batho Core Team | 267-finding architecture remediation (261 fixed: HCL extraction crash fixes, dead-code removal, monolith decomposition, canonical ordering, plugin contract hardening, versioned artifact tables, read-only enforcement, config vNext), 13 merged read-only MCP tools with profile gating, durable SQLite-backed MCP sessions with auto-resume, `batho refine` supervised trial CLI, benchmark gate harness in CI (cold ≤60 s, patch ≤4 s, stdlib resolution), clean-upgrade shim dropping removed config keys with warnings; folds the previously prepared 2.0.1 work: persistent agent layer (`.batho/agent/` decisions home, append-only journal, automatic refinement replay across rebuilds), ownership-atom community detection with seeded Leiden/Louvain, `.batho/report/overview.md` + `.batho/review/review.md` report pair replacing `score.md`, automatic community review bundle, machine-independent community cards, worker-side rule-fitness telemetry, agent-layer `plugins/` home as the default for repository-specific rule plugins, and removal of the machine community labeler (agent-authored decisions replace it) |
| 2.0.0 | 2026-10-08 | Batho Core Team | Receiver-type method resolution, unresolved-ref quarantine, labeled communities with hierarchy, kind-aware search ranking, package-root aliasing, trace_path whitelisting, rationale edges, `batho install`/`plugins`/`communities`/`doctor` CLI, watcher v2 git-sentinel, and the batho-plugin-sdk workspace migration |
| 1.4.2 | 2026-09-08 | Batho Core Team | MCP relationship filtering, entity categories, file_connectivity tool, and round-4 stub-ID hardening |
| 1.4.1 | 2026-08-26 | Batho Core Team | Review hardening, thread safety, path sanitization, atomic writes, and documentation updates |
| 1.4.0 | 2026-08-04 | Batho Core Team | Stdlib expansion to 27 languages, graph builder phases 4-5, BSG interceptors, and security/performance hardening |
| 1.3.2 | 2026-07-27 | Batho Core Team | H2 path traversal hardening, H5 Unicode identifier extraction support |
| 1.3.1 | 2026-07-22 | Batho Core Team | Entity ID UX gap fix, CLI root resolution bug fix, test isolation |
| 1.3.0 | 2026-07-22 | Batho Core Team | Arrow graph backend with auto-selection, build metrics accuracy, memory optimization, documentation cleanup |
| 1.2.1 | 2026-07-20 | Batho Core Team | Bug fixes (patch.py NameError, registry race, atomic cache writes), MCP tool improvements, docs version alignment |
| 1.2.0 | 2026-07-05 | Batho Core Team | Added MCP Server, multi-repo registry, community detection, prompts/resources, SKILL.md |
| 1.1.1 | 2026-06-29 | Batho Core Team | Added Storage, Dependency, Integrity, and Infrastructure sections; added BSG plugin catalog; renumbered sections |
| 1.1.0 | 2026-06-10 | Batho Core Team | Refactored to v1.1.0 (unified batho.yaml, 7 CLI commands, Arrow IPC format, removed legacy subsystems) |
| 1.0.0 | 2026-05-17 | Batho Core Team | Initial whitepaper for Batho v1 |

---

*For the latest documentation, visit:*
- CLI Reference: `batho --help`
