# Export a standalone plugin

> For catalog-managed exports, keep portable inputs in [agentic-plugins](../../../agentic-plugins/README.md).
> Use the catalog updater to build or check them together. The standalone
> exporter below still accepts any explicit config and output directory.

Run the exporter from this checkout. Keep consumer configuration and router text in the consumer repo.

```sh
python3 framework/operations/scripts/export_plugin.py --config /path/to/consumer.json --out /path/to/plugin
```

The default reads first-party content at `HEAD`; pass a full commit SHA to reproduce a release. Use `--ads-ref WORKTREE` when preparing new standalone markers. It includes tracked and nonignored files and records the current commit with a `+worktree` suffix. The input ref is also recorded, so use the same option to regenerate and check. Use `--check` to detect any managed payload drift, or `--report` to print blocking findings and warnings without updating the output or persistent cache. Use `--cache` to override `~/.cache/ads-plugin-export`.

To update pin candidates, run the same command with `--bump-upstreams`. It resolves default-branch HEADs and updates only the config. Review the new commits, skill paths, licensing and diagnostics before regenerating. The exporter does not run scripts from pinned repos.

## Consumer JSON

See [example.export.json](example.export.json) and [example-router.md](example-router.md). Entries are explicit so a newly added skill does not silently expand a consumer's package.

| Key | Shape |
| --- | --- |
| `manifest` | Required Agent Plugins 1.0.0 manifest. Namespace objects belong under `extensions`. |
| `ads_skills` | Array of `{source, name?, exclude_files?, derived_from?}`. `source` is the local directory, `name` overrides the output directory, and `exclude_files` lists exact skill-relative paths. |
| `ads_agents` | Array of `{source, description}`. The output is named `role-<source>`. |
| `upstreams` | Array of `{repo, sha, path, name, license, license_file or license_source, exclude_globs?, rename_frontmatter?}`. Use HTTPS Git URLs, or local `file://` URLs for fixtures. The SHA must be a 40-hex commit ID and `path` is the upstream skill directory. Globs match skill-relative paths with Python `fnmatchcase` semantics, including across slashes. |
| `derived_from` | `{repo, sha, license, license_file or license_source, path?}` within a first-party entry. Include the upstream skill directory in `path` when using frontmatter as the license source. |
| `allowed_licenses` | Array of permitted SPDX identifiers. Use `license_file` for exact bytes from the pin, or `license_source: "frontmatter"` for an exact SPDX declaration in the pinned header. |
| `router`, `groups` | `{name, template}` and an array of `{area, hint, skills}`. The template is relative to the config and has one index placeholder in its body. Groups are rendered in config order. |
| `forbidden_patterns` | Array of Python regular expressions matched per line. First-party and router matches block. Upstream matches warn. |
| `allow_cross_skill_links` | Boolean, default false. When enabled, relative links can target a file in another exported skill. Missing files and paths outside the exported skill tree still block. |
| `external_skills` | Optional object mapping a skill name to the manifest name of another plugin. A role uses its exported `role-<source>` name as the key. |
| `preserve` | Array of existing consumer-owned root names to leave untouched. Unexpected root entries block instead of being deleted. |
| `budgets` | Optional positive integer limits `router_bytes`, `per_file_bytes`, `total_bytes`, and `per_skill_bytes`. The latter can also be a map keyed by skill name with an optional `default`. Total and per-file limits include preserved files. |

## Opting in a source

Add `standalone: true` to a skill's existing YAML header. For personas, add the leading `<!-- ads:standalone -->` line. The comment keeps persona files heading-first when rendered, and the exporter can generate their complete skill header from the consumer's role description.

Use the paired `<!-- ads:team-only -->` and `<!-- /ads:team-only -->` lines to hide toolkit-only content. They cannot nest or share a line with other text. The exporter rewrites explicit toolkit-root pointers to included skills and roles, and checks Markdown links against files in the export. It does not infer or rewrite other references. The standard-library header reader supports scalars, folded and literal strings, and flat string metadata maps. It does not interpret YAML aliases, tags or complex structures.

Set `external_skills` to project explicit first-party toolkit-root pointers to skills that ship in separate plugins. A configured external pointer becomes “the `<skill>` skill in the `<plugin>` plugin”, even if the source points at a supporting file. Local first-party selections take precedence, and undeclared toolkit-root targets still block export. This mapping neither loads nor validates the other plugin's payload. Use the actual shipped skill and plugin names. Relative Markdown links are still local to the export, and pinned upstream files are not rewritten.

With a nonempty map, the projection also recognizes standalone backticked `skills/<name>/…` and `agents/<name>/skills.md` paths for declared external targets, and bare entrypoint paths for selected local targets. Other bare paths, such as examples, are not interpreted as toolkit-root pointers.

Only `skills/`, `plugin.json`, `sources.json` and `THIRD_PARTY_NOTICES.md` are replaced after validation. First-party text is normalized to LF, and upstream directories and legal text retain their pinned bytes except for explicitly approved upstream name-line changes. Review upstream frontmatter warnings with each pin update. The source index records origin, changes made during projection and the SHA-256 of each exported skill file.


## Optional host overlay

`--overlay-dir DIR` reads `DIR/<manifest-name>.json` if present. It accepts
`extensions` and `host_skills` only. The values in `extensions` are namespace
objects. A supplied namespace replaces that namespace as a unit, and unrelated
extensions stay intact. An overlay cannot change the manifest name, version or
portable fields.

With `"host_skills": ["site-guide"]`, pass `--host-skills-dir DIR` and put the
source in `DIR/<manifest-name>/site-guide/`. The list and directory inventory
must match. The export copies files without projection, retaining their bytes
and executable bits. Symlinks and non-regular files are rejected. A host skill
must have valid Agent Skills frontmatter, match its directory name, and not
collide with a recipe skill. These files get `origin: "host"` and file digests in
`sources.json`. The recipe needs a router, which gains a generated list of host
skills and their descriptions. Host files and the router section count toward
the same package and router limits. Use the same overlays and host skill inputs
for build and check. The catalog updater validates the combined inventory and
cross-plugin references and excludes only the known host content from its
host-name check. Both commands still scan host skill files for workstation
paths and recognized secret-like tokens.

External skill references end in “(when that plugin is enabled)”. Recipes can
use explicit toolkit-root pointers in router bodies, too. To confirm that
external targets exist, use the catalog updater. Its guarded pin-review mode is
separate from the standalone exporter’s original config-only pin operation.

The source index also records `license_sha256` (exact license bytes, or the
declared SPDX identifier encoded as UTF-8 when there is no license file) and
`notice_sha256` for any pinned upstream notices. The catalog updater
verifies these hashes and the rendered notices against the pinned sources.
