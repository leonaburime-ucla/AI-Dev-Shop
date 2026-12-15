# Agentic plugin recipes

These are portable recipes, not built packages. Each folder has a
`plugin-export.json` with explicit first-party selections, upstream pins,
routing groups and budgets, and a `router.md` template with one
`{{skills_index}}` placeholder. Every published skill has exactly one owner.

| Plugin | When to load it |
| --- | --- |
| software-engineering | General engineering work, with platform-neutral guidance and roles |
| react | Browser-based React apps, web frontend architecture, theming and search visibility |
| expo-rn | Standalone Expo/React Native phone apps, with iOS-first device guidance |
| design-taste | Only when the user explicitly asks for a style or taste direction |
| database | Relational data, PostgreSQL and Supabase application engineering |
| operations | Delivery, infrastructure, telemetry, incidents and recovery |
| ai-engineering | Retrieval, agent context and tools, evaluation, and production model controls |
| kuinetic | Web animation with the kUInetic `data-kui` library, plus the house motion defaults |
| motion | Animation craft: timing, choreography, gestures, interruption, performance and motion review |

## Build, check or review pins

From the toolkit root:

```sh
python3 framework/operations/scripts/update_agentic_plugins.py --ads-ref WORKTREE \
  --catalog-root /path/to/host/plugin/catalog
```

The default destination is the ignored `agentic-plugins/.build/` directory.
The complete catalog references separately shipped `ui-ux-design` and
`shadcn-ui` skills. When building locally, pass `--catalog-root DIR` pointing
at a host catalog that contains those real packages. The updater reads their
skill inventories without copying them. It also checks all existing plugin
directories in the output root, including native packages, for duplicate skills
and references that do not resolve. Use plugin names in references, never
cross-plugin filesystem paths.

- **Build.** Use `--out-root DIR` for the host package root and `--ads-ref SHA`
  to read both recipes and first-party inputs at a committed revision. The
  default revision is `HEAD`. `WORKTREE` reads current edits and records the
  base commit with a worktree marker. Staging precedes publication and a
  failure does not replace any packages. `--cache DIR` reuses pinned bare
  repositories via temporary copies and never runs upstream code.
- **Drift check.** Add `--check` to compare managed files, paths and executable
  bits without modifying the output, recipes or persistent cache. Use the same
  ref and overlays as for the build. `--only NAME[,NAME]` scopes the packages
  regenerated or compared, while validation still sees their neighbors.
- **Pin review.** `--bump-upstreams --review-file FILE` resolves default-branch
  heads and writes commit IDs, changed files, a unified diff and changes to
  upstream legal material. No pins change unless `--accept --ads-ref WORKTREE`
  is supplied. License text, declarations or notice changes block even with
  `--accept` unless `--accept-license-change` is also supplied. This mode
  never builds; run the build and check after reviewing changes.

## Add or change a recipe

Keep the router concise and put detailed guidance in skills. Routers are
capped at 4,096 bytes and warn above 2,048. Set the total budget to about
1.25 times a measured package and retain the existing per-file ceiling.
Decide ownership from the skill's actual use case. Update references and
the host's catalog when moving a skill. Preserve upstream bytes except
for explicitly configured exceptions, such as an approved name-line
change. Keep team-only content behind the standalone projection markers.

See the [exporter reference](../framework/operations/plugin-export/README.md)
for recipe fields, standalone markers and license provenance. A recipe's
`external_skills` map enables explicit references to a skill in another
plugin. The updater verifies both declared targets and rendered references
against the complete catalog.

## Host consumption

A host can keep a toolkit SHA, an output root and a directory of
`<plugin>.json` overlays. Pass `--overlay-dir DIR` and
`--forbid-host-name NAME` for each downstream name that must not appear in
portable content. An overlay can contain `extensions`, which replaces each
supplied namespace as a unit, and `host_skills`, which lists host-owned skill
directories. Pass `--host-skills-dir DIR` for the latter and keep each source
under `DIR/<plugin>/<skill>/`. The updater rejects missing or undeclared inputs
and generates a Host skills section in the router from their descriptions.
Use the same host inputs for build and check. Host names are intentional in
overlays, preserved files, and declared host skill content (including the
generated index). Workstation paths and recognized secret-like tokens are
still blocked. Store host README, license, notice, changelog
and tests in preserved output paths. Publish/install each plugin directory
independently through the host's normal packaging flow.
