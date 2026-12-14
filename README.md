# Factorist

**Proposed product vision · awaiting product-owner review**

> Factorist is a vendor-neutral software factory where humans and AI agents collaboratively transform product intent into verified software.

A product manager should be able to ask for a change, see which existing rule it conflicts with, and approve a versioned alternative. An engineer should be able to trace the resulting artifact back to that decision, inspect the independent checks, and resume interrupted work with a different agent.

**Available today:** the F01–F12 workspace and offline verification suite. The product interaction and lifecycle described in the [design proposal](docs/product/README.md) are planned work. See the [bounded experiment](docs/product/trial.md) and [proposed task sequence](docs/product/tasks.md).

## Components

| Project | Responsibility |
| --- | --- |
| [Delegist](https://github.com/kousukekikuchi1984/Delegist) | Deterministic execution delegation to coding agents, with bounded execution receipts. |
| [Allocist](https://github.com/kousukekikuchi1984/Allocist) | Policy-driven recommendation of a compute resource for a fixed snapshot. |
| [Contextist](https://github.com/kousukekikuchi1984/Contextist) | Durable operational context, preserving objectives, constraints, decisions, and evidence across agent sessions. |

Each component is independently developed, usable, and replaceable.

Factorist provides a shared environment in which these components can be understood, developed, and verified as parts of a larger system.

## Development workspace

Start with [AGENTS.md](AGENTS.md), the common entry point for developers and agents. The [task index](docs/task-index.md) maps each step (F01–F12) to its issue and entry points, and the design rationale is in [docs/architecture.ja.md](docs/architecture.ja.md). Before considering any live trial, read the [limited-trial runbook](docs/limited-trial-runbook.md): it separates simulated offline evidence from open questions and lists the ownership, budget, destination, and recovery decisions an operator must make first. The runbook authorizes nothing by itself.

The pinned component revisions live in [workspace/README.md](workspace/README.md) (`workspace/manifest.json` tracks a candidate, while [the registry](workspace/compatibility.json) records compatibility evidence for specific probes). Fetch them into an isolated task workspace with:

```sh
python3 scripts/fetch_workspace.py /path/to/empty-task-workspace
./scripts/check.sh
```

## Architecture

Factorist separates the responsibilities of an AI-driven software factory into distinct domains.

- **Reasoning:** Planning, decision-making, and problem-solving.
- **Context:** Knowledge, objectives, constraints, and operational continuity.
- **Allocation:** Resource recommendation, followed by separate host admission and reservation.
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

## Product boundary under review

Factorist would own the request, approval, work and acceptance records behind both conversation and operations views. Existing agents could propose plans or coordinate work under explicit grants. The [F01–F12 architecture](docs/architecture.ja.md) remains the rationale for the verification workspace. Its external host responsibilities are reconsidered in the proposal.

No product rollout or live agent trial is authorized by this design.
