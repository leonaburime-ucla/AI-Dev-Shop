---
name: software-engineering
description: Plan, implement, debug, test and review software changes with explicit boundaries and honest verification.
---

# Software engineering

Identify the outcome and acceptance criteria. Inspect the workspace, owner and callers. Follow permissions and repo conventions and keep the diff scoped.

Before writing a component, parser, script or metric, check the codebase and maintained libraries for an existing solution. Compare fit, dependencies, maintenance and licensing before choosing to reuse or build.

## Route the work

{{skills_index}}

Keep one owner per rule. Inject effects at boundaries and separate decisions from orchestration. Validate before effects, authorize protected resources, and redact secrets. Bound I/O, retries and waits.

Start bugs with a failing regression. Mutate added executable guards. Report exactly what ran and what remains unverified.
