---
name: web-performance
standalone: true
description: Diagnose and verify browser performance using Core Web Vitals, asset budgets, caching, route splitting and React rendering guidance.
---

# Web performance

## Before a problem exists

When a change adds a screen, a language, a dependency, or a read to a browser app:

- Load screens, languages, and large libraries on first use.
- Serve content-hashed files with a long-lived immutable cache header, and pages and API replies without one.
- Reuse one shared answer per read, and state how fresh it must be.
- Keep a size limit for the startup download in CI that fails when it is passed. Lower the limit after each reduction; raise it only with a written reason.

## When something is slow

Start with the symptom and the affected route. Use field data if available,
then reproduce with a representative device, network, and production build.
Distinguish loading, interaction latency, layout shifts, and backend delays.
Do not optimize rendering before demonstrating that rendering is the bottleneck.

Use the [web performance reference](references/web-performance-targets.md)
for budgets, image delivery, React rendering and route-level splitting.
Measure before and after under equivalent conditions. Keep a concrete budget
or regression check for the metric the change was meant to improve.
