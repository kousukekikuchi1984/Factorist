# Factorist

**Modular infrastructure for AI-driven software factories.**

Factorist is an integration and development workspace for building vendor-neutral software factories using independent, composable components.

Its objective is to enable AI agents to collaborate, delegate execution, allocate computational resources, and preserve operational context without being tied to a specific AI provider, model, or agent runtime.

## Motivation

As AI-driven software development scales, the bottleneck shifts from code generation to orchestration, resource allocation, context management, and verification.

Existing agent platforms often combine these responsibilities within a single vendor-specific environment. This creates dependencies on particular models, subscription plans, execution environments, and proprietary context management mechanisms.

Factorist aims to separate these responsibilities into independent components while providing a unified environment for their development and integration.

## Components

| Project | Responsibility |
| --- | --- |
| [Delegist](https://github.com/kousukekikuchi1984/Delegist) | Deterministic execution delegation to coding agents, with bounded execution receipts. |
| [Allocist](https://github.com/kousukekikuchi1984/Allocist) | Policy-driven allocation of AI compute resources across models, providers, and billing accounts. |
| [Contextist](https://github.com/kousukekikuchi1984/Contextist) | Durable operational context, preserving objectives, constraints, decisions, and evidence across agent sessions. |

Each component is independently developed, usable, and replaceable.

Factorist provides a shared environment in which these components can be understood, developed, and verified as parts of a larger system.

## Development workspace

Start with [AGENTS.md](AGENTS.md), the common entry point for developers and agents. The [task index](docs/task-index.md) maps each step (F01–F12) to its issue and entry points, and the design rationale is in [docs/architecture.ja.md](docs/architecture.ja.md). Before considering any live trial, read the [limited-trial runbook](docs/limited-trial-runbook.md): it separates simulated offline evidence from open questions and lists the ownership, budget, destination, and recovery decisions an operator must make first. The runbook authorizes nothing by itself.

The pinned component revisions live in [workspace/README.md](workspace/README.md) (`workspace/manifest.json`, currently an unverified candidate combination). Fetch them into an isolated task workspace with:

```sh
python3 scripts/fetch_workspace.py /path/to/empty-task-workspace
./scripts/check.sh
```

## Architecture

Factorist separates the responsibilities of an AI-driven software factory into distinct domains.

- **Reasoning:** Planning, decision-making, and problem-solving.
- **Context:** Knowledge, objectives, constraints, and operational continuity.
- **Allocation:** Resource selection, scheduling, and policy enforcement.
- **Delegation:** Execution handoff and result reporting.
- **Verification:** Independent evaluation of correctness and safety.

Factorist does not aim to replace existing agent runtimes or introduce another monolithic agent framework.

## Design Principles

- **Vendor neutrality:** Avoid dependencies on specific AI providers, models, and agent runtimes.
- **Composition over integration:** Build independent components with explicit contracts.
- **Deterministic management:** Use LLMs for reasoning and deterministic software for execution control and resource management.
- **Durable context:** Operational knowledge belongs to the work, not to an individual agent or session.
- **Explicit boundaries:** Separate reasoning, allocation, delegation, execution, and verification.
- **Independent verification:** Execution completion must not be confused with task correctness.
- **Security by design:** Security and data governance constraints must not be relaxed for cost or performance.
- **Observability:** Make operational state, resource consumption, decisions, and execution evidence inspectable.
- **Replaceability:** Every component, including the orchestrator, should be replaceable without redesigning the entire system.

## Development Philosophy

**Develop together. Verify together. Release independently.**

Factorist provides a unified development context for both human engineers and AI agents while preserving the independence of its components.

Shared architecture, interface contracts, design decisions, formal specifications, and integration tests are maintained at the system level where appropriate.

Component-specific implementations and tests remain within their respective projects.

## Objectives

- Provide a unified development workspace for independent software factory components.
- Maintain consistency across component boundaries.
- Reduce unnecessary context consumption and LLM inference.
- Enable interchangeable AI providers and agent runtimes.
- Preserve operational continuity across agent sessions and replacements.
- Maximize the effective utilization of available AI compute resources.
- Establish reproducible and independently verifiable execution workflows.
- Support the continuous improvement of software factories themselves.

## Status

**Early-stage development.**

The initial development of Delegist, Allocist, and Contextist is approaching its first milestone.

Factorist focuses on their coordinated development, integration, interoperability, and system-level verification.

Architecture, shared contracts, integration mechanisms, and release policies will evolve through practical experimentation.

---

*Agents are replaceable. Context is durable. Execution is deterministic. Verification is independent.*
