"""Offline plugin-export regressions. Git fixtures use plumbing and file URLs."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "framework/operations/scripts"))
sys.path.insert(0, str(ROOT / "harness-engineering/validators"))
import export_plugin as exp
import validate_standalone_markers as validator


class RewriteTests(unittest.TestCase):
    def test_markdown_link_wrappers(self):
        mapping = {("skills", "a"): "renamed", ("agents", "r"): "role-r"}
        root = "<AI_DEV_SHOP_ROOT>"
        text = (f"Read [WRAPPER_ALPHA]({root}/skills/a/references/r.md) and "
                f"[`WRAPPER_BETA`](<{root}/agents/r/skills.md>), then "
                f"``{root}/skills/a/SKILL.md``.")
        self.assertEqual(exp.rewrite_refs(text, mapping),
                         ("Read WRAPPER_ALPHA (the `renamed` skill) and "
                          "`WRAPPER_BETA` (the `role-r` skill), then the `renamed` skill.", 3))

    def test_multiline_markdown_link_is_checked(self):
        diag = exp.Diagnostics()
        exp.check_links("[OPEN_LINK_SENTINEL](\n  MULTILINE_TARGET_SENTINEL.md\n)\n",
                        "multiline.md", "sample", "SKILL.md", {"sample/SKILL.md"}, False, diag)
        self.assertEqual(diag.errors, [
            "multiline.md:1:Markdown link does not resolve to an exported file: MULTILINE_TARGET_SENTINEL.md",
        ])

    def test_marker_absence_blocks_first_party_projection(self):
        for origin, content, message in (
            ("ads-skill", front(body="MISSING_SKILL_FLAG_SENTINEL"), "missing standalone"),
            ("ads-agent", "# MISSING_AGENT_FLAG_SENTINEL\n", "missing leading standalone"),
        ):
            with self.subTest(origin=origin):
                with self.assertRaisesRegex(exp.ExportError, message):
                    exp.begin_skill(content, origin)

    def test_unselected_reference_is_not_rewritten(self):
        text = "`<AI_DEV_SHOP_ROOT>/skills/unselected-ref-sentinel/SKILL.md`"
        self.assertEqual(exp.rewrite_refs(text, {}), (text, 0))


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return path


def git(path, *args, data=None):
    return subprocess.run(["git", "-C", str(path), *args], input=data, capture_output=True,
                          check=True).stdout.decode().strip()


def snapshot(path):
    git(path, "add", "-A")
    tree = git(path, "write-tree")
    sha = git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
              "commit-tree", tree, "-m", "Fixture tree")
    git(path, "update-ref", "HEAD", sha)
    return sha


def front(name="alpha", description="Portable fixture.", extra="", body="PORTABLE_BODY_SENTINEL\n"):
    return f"---\nname: {name}\ndescription: {description}\n{extra}---\n\n{body}"


class ExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="plugin-export-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ads = self.root / "ads"
        self.up = self.root / "owner/upstream"
        for path in (self.ads, self.up):
            path.mkdir(parents=True)
            git(path, "init", "-q")
        self.src = self.ads / "skills/alpha/SKILL.md"
        self.role = self.ads / "agents/reviewer/skills.md"
        put(self.src, front(extra="standalone: true\nlast_updated: 2026-12-05\nversion: 1\n",
                            body=(
                                "PORTABLE_BODY_SENTINEL\n"
                                "<!-- ads:team-only -->\nTEAM_REMOVAL_SENTINEL ADS-memory\n<!-- /ads:team-only -->\n"
                                "See `<AI_DEV_SHOP_ROOT>/agents/reviewer/skills.md`.\n"
                                "[Local document](references/a%20b.md)\n"
                            )))
        put(self.src.parent / "references/a b.md", b"# Ref\r\n\r\nREF_LF_SENTINEL\r\n")
        put(self.src.parent / "ORIGINAL.md", "FIRST_PARTY_DROP_SENTINEL")
        put(self.role, "<!-- ads:standalone -->\n# Reviewer\n\nROLE_BODY_SENTINEL\n")
        self.head = snapshot(self.ads)
        put(self.up / "skills/zeta/SKILL.md", front("zeta", extra="license: Apache-2.0\nhost-extra: OPAQUE_SENTINEL\n",
                                                  body="UPSTREAM_PATTERN_SENTINEL\n").replace("\n", "\r\n"))
        put(self.up / "skills/zeta/agents/extra.md", "# Sub-agent\n")
        put(self.up / "skills/zeta/assets/demo.bin", b"\xff\0UPSTREAM_DROP_SENTINEL")
        put(self.up / "skills/zeta/scripts/kept.sh", "#!/bin/sh\nexit 0\n").chmod(0o755)
        put(self.up / "LICENSE", b"LICENSE_VERBATIM_SENTINEL\r\n")
        put(self.up / "NOTICE", b"NOTICE_VERBATIM_SENTINEL\r\n")
        self.pin = snapshot(self.up)
        self.cfg = {
            "manifest": {"$schema": exp.SCHEMA, "name": "fixture.package", "version": "1", "extensions": {}},
            "ads_skills": [{"source": "alpha", "name": "beta", "exclude_files": ["ORIGINAL.md"]}],
            "ads_agents": [{"source": "reviewer", "description": "Review the changes."}],
            "upstreams": [{"repo": self.up.as_uri(), "sha": self.pin, "path": "skills/zeta",
                           "name": "custom-zeta", "rename_frontmatter": True,
                           "license": "Apache-2.0", "license_file": "LICENSE", "exclude_globs": ["assets/*"]}],
            "forbidden_patterns": ["UPSTREAM_PATTERN_SENTINEL", "CONSUMER_FORBIDDEN_SENTINEL"],
            "allowed_licenses": ["Apache-2.0", "MIT"],
            "preserve": ["LICENSE", "__tests__"],
            "router": {"name": "router-skill", "template": "router.md"},
            "groups": [{"area": "Area", "hint": "Choose one", "skills": ["beta", "role-reviewer"]}],
            "budgets": {"router_bytes": 400, "total_bytes": 10000},
        }
        self.config = self.root / "consumer.json"
        self.router = put(self.root / "router.md", front("router-skill", body="{{skills_index}}\n"))
        self.out = self.root / "output"
        self.cache = self.root / "cache"
        put(self.out / "LICENSE", "PRESERVE_LICENSE_SENTINEL")
        put(self.out / "__tests__/kept.txt", "PRESERVE_TEST_SENTINEL")

    def invoke(self, *args):
        self.config.write_bytes(exp.encoded_json(self.cfg))
        stderr, stdout = io.StringIO(), io.StringIO()
        with patch.object(exp, "ROOT", self.ads), contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            result = exp.run(["--config", str(self.config), "--out", str(self.out), "--cache", str(self.cache), *args])
        return result, stdout.getvalue(), stderr.getvalue()

    def ok(self, *args):
        code, out, err = self.invoke(*args)
        self.assertEqual(code, 0, err)
        return out, err

    def blocks(self, pattern, *args):
        before = {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()}
        code, _, err = self.invoke(*args)
        self.assertEqual(code, 1, err)
        self.assertIn(pattern, err)
        self.assertEqual(before, {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()})
        self.assertFalse(self.cache.exists())

    def test_verbatim_executable_upstream_script(self):
        self.ok()
        result = self.out / "skills/custom-zeta/scripts/kept.sh"
        self.assertEqual(result.read_bytes(), b"#!/bin/sh\nexit 0\n")
        self.assertTrue(result.stat().st_mode & 0o111, "EXECUTABLE_MODE_SENTINEL")

    def test_export_provenance_and_drift(self):
        put(self.src, self.src.read_text() + "\nUNCOMMITTED_SOURCE_SENTINEL\n")
        put(self.out / "skills/stale/obsolete.txt", "STALE_OUTPUT_SENTINEL")
        _, warnings = self.ok()
        self.assertIn("UPSTREAM_PATTERN_SENTINEL", warnings)
        self.assertIn("non-spec frontmatter key: host-extra", warnings)
        self.assertFalse((self.out / "skills/stale").exists())
        self.assertEqual((self.out / "LICENSE").read_text(), "PRESERVE_LICENSE_SENTINEL")
        self.assertEqual((self.out / "__tests__/kept.txt").read_text(), "PRESERVE_TEST_SENTINEL")
        index = json.loads((self.out / "sources.json").read_bytes())
        self.assertEqual(index["ads"], {"ref": "HEAD", "commit": self.head})
        self.assertEqual(index["skills"]["beta"]["renamed_from"], "alpha")
        self.assertEqual(index["skills"]["beta"]["rewrites"], 1)
        self.assertEqual(index["skills"]["beta"]["stripped_blocks"], 1)
        self.assertEqual(index["skills"]["beta"]["dropped_files"], ["ORIGINAL.md"])
        self.assertEqual(index["skills"]["custom-zeta"].get("dropped_files"), ["assets/demo.bin"])
        self.assertEqual(index["skills"]["custom-zeta"]["renamed_from"], "zeta")
        for name, entry in index["skills"].items():
            for rel, digest in entry["files"].items():
                self.assertEqual(digest, hashlib.sha256((self.out / "skills" / name / rel).read_bytes()).hexdigest())
        body = (self.out / "skills/beta/SKILL.md").read_text()
        self.assertIn('  "version": "1"', body)
        self.assertIn('  "last_updated": "2026-12-05"', body)
        self.assertIn("the `role-reviewer` skill", body)
        for sentinel in ("standalone", "TEAM_REMOVAL_SENTINEL", "UNCOMMITTED_SOURCE_SENTINEL"):
            self.assertNotIn(sentinel, body)
        self.assertIn(b"REF_LF_SENTINEL\n", (self.out / "skills/beta/references/a b.md").read_bytes())
        self.assertNotIn(b"\r", (self.out / "skills/beta/references/a b.md").read_bytes())
        old = (self.up / "skills/zeta/SKILL.md").read_bytes()
        self.assertEqual((self.out / "skills/custom-zeta/SKILL.md").read_bytes(),
                         old.replace(b"name: zeta\r\n", b"name: custom-zeta\r\n"))
        self.assertTrue((self.out / "skills/custom-zeta/agents/extra.md").is_file())
        for filename in ("LICENSE", "NOTICE"):
            self.assertIn((self.up / filename).read_bytes(), (self.out / "THIRD_PARTY_NOTICES.md").read_bytes())
        self.assertIn("- Area: Choose one — `beta`, `role-reviewer`", (self.out / "skills/router-skill/SKILL.md").read_text())
        self.ok("--check")
        put(self.out / "skills/beta/extra.txt", "DRIFT_EXTRA_SENTINEL")
        code, stdout, _ = self.invoke("--check")
        self.assertEqual(code, 1)
        self.assertIn("DRIFT extra", stdout)
        self.ok("--ads-ref", "WORKTREE")
        self.assertIn("UNCOMMITTED_SOURCE_SENTINEL", (self.out / "skills/beta/SKILL.md").read_text())
        index = json.loads((self.out / "sources.json").read_bytes())
        self.assertEqual(index["ads"], {"ref": "WORKTREE", "commit": self.head + "+worktree"})

    def test_report_prints_all_blocking_hits_without_writes(self):
        put(self.src, self.src.read_text()+"\nCONSUMER_FORBIDDEN_SENTINEL\n<AI_DEV_SHOP_ROOT>/skills/never-exported/SKILL.md\n")
        put(self.role, self.role.read_text()+"\nADS_MEMORY_ROOT\n")
        code, _, err = self.invoke("--ads-ref", "WORKTREE", "--report")
        self.assertEqual(code, 1)
        self.assertIn("skills/alpha/SKILL.md:16:CONSUMER_FORBIDDEN_SENTINEL", err)
        self.assertIn("skills/alpha/SKILL.md:17:<AI_DEV_SHOP_ROOT>", err)
        self.assertIn("agents/reviewer/skills.md:6:ADS_MEMORY_ROOT", err)
        self.assertFalse(self.cache.exists())
        self.assertFalse((self.out / "plugin.json").exists())

    def test_report_continues_after_invalid_source_utf8(self):
        put(self.src, b"INVALID_UTF8_SENTINEL\xff\n")
        put(self.role, self.role.read_text() + "CONSUMER_FORBIDDEN_SENTINEL\n")
        status, _, stderr = self.invoke("--ads-ref", "WORKTREE", "--report")
        self.assertEqual(status, 1)
        self.assertIn("skills/alpha/SKILL.md:1:", stderr)
        self.assertIn("agents/reviewer/skills.md:5:CONSUMER_FORBIDDEN_SENTINEL", stderr)
        self.assertFalse(self.cache.exists())

    def test_report_success_does_not_write(self):
        self.ok("--report")
        self.assertFalse(self.cache.exists(), "REPORT_CACHE_SENTINEL")
        self.assertFalse((self.out / "sources.json").exists(), "REPORT_OUTPUT_SENTINEL")

    def test_external_skills_rewrite_toolkit_skill_and_role_references(self):
        self.cfg["external_skills"] = {"external-sentinel": "peer.ui", "role-peer": "peer-review"}
        put(self.src, self.src.read_text() +
            "Read [External topic](<AI_DEV_SHOP_ROOT>/skills/external-sentinel/references/topic.md) "
            "and `<AI_DEV_SHOP_ROOT>/agents/peer/skills.md`.\n")
        self.ok("--ads-ref", "WORKTREE")
        body = (self.out / "skills/beta/SKILL.md").read_text()
        self.assertIn("the `role-reviewer` skill.", body)
        self.assertIn("External topic (the `external-sentinel` skill in the `peer.ui` plugin (when that plugin is enabled)) "
                      "and the `role-peer` skill in the `peer-review` plugin (when that plugin is enabled).", body)
        self.assertNotIn("<AI_DEV_SHOP_ROOT>", body)
        self.assertEqual(json.loads((self.out / "sources.json").read_bytes())["skills"]["beta"]["rewrites"], 3)
        self.ok("--ads-ref", "WORKTREE", "--check")

    def test_external_skills_reject_malformed_or_self_mappings(self):
        for mapping, diagnostic in (
            ([], "external_skills must be an object"),
            ({"../bad": "peer"}, "invalid external skill name"),
            ({"external": "peer/with-path"}, "invalid external plugin name"),
            ({"external": "fixture.package"}, "external skill must name another plugin"),
        ):
            with self.subTest(mapping=mapping):
                self.cfg["external_skills"] = mapping
                self.blocks(diagnostic, "--report")

    def test_external_skills_rewrite_bare_backticked_cross_plugin_paths(self):
        self.cfg["external_skills"] = {"external-sentinel": "peer.ui"}
        put(self.src, self.src.read_text() +
            "Load `skills/external-sentinel/SKILL.md` and `skills/external-sentinel/references/topic.md`.\n"
            "Load `skills/alpha/SKILL.md` but leave `skills/alpha/references/a b.md` and "
            "`skills/not-a-declared-reference/SKILL.md` unchanged.\n")
        self.ok("--ads-ref", "WORKTREE")
        body = (self.out / "skills/beta/SKILL.md").read_text()
        self.assertIn("Load the `external-sentinel` skill in the `peer.ui` plugin (when that plugin is enabled) and "
                      "the `external-sentinel` skill in the `peer.ui` plugin (when that plugin is enabled).", body)
        self.assertIn("Load the `beta` skill but leave `skills/alpha/references/a b.md` and "
                      "`skills/not-a-declared-reference/SKILL.md` unchanged.", body)

    def test_external_skills_keep_local_precedence_and_unknown_references_block(self):
        original = self.src.read_text()
        self.cfg["external_skills"] = {"alpha": "peer", "declared-sentinel": "peer"}
        put(self.src, original + "Read `<AI_DEV_SHOP_ROOT>/skills/alpha/SKILL.md`.\n"
            "Read `<AI_DEV_SHOP_ROOT>/skills/unknown-sentinel/SKILL.md`.\n")
        self.blocks(f"skills/alpha/SKILL.md:{len(original.splitlines()) + 2}:<AI_DEV_SHOP_ROOT>",
                    "--ads-ref", "WORKTREE", "--report")
        put(self.src, original + "Read `<AI_DEV_SHOP_ROOT>/skills/alpha/SKILL.md`.\n")
        self.ok("--ads-ref", "WORKTREE")
        self.assertIn("Read the `beta` skill.", (self.out / "skills/beta/SKILL.md").read_text())

    def test_unflagged_skill_and_agent(self):
        put(self.src, front(body="UNFLAGGED_SKILL_SENTINEL\n"))
        put(self.role, "# UNFLAGGED_ROLE_SENTINEL\n")
        code, _, err = self.invoke("--ads-ref", "WORKTREE")
        self.assertEqual(code, 1)
        self.assertIn("skill missing standalone: true", err)
        self.assertIn("agent missing leading standalone flag", err)
        self.assertFalse(self.cache.exists())

    def test_each_marker_syntax_guard(self):
        cases = [
            ("NESTED_MARKER_SENTINEL", "<!-- ads:team-only -->\n<!-- ads:team-only -->\n{}\n<!-- /ads:team-only -->\n<!-- /ads:team-only -->", "nested team-only marker"),
            ("UNCLOSED_MARKER_SENTINEL", "<!-- ads:team-only -->\n{}", "unclosed team-only block"),
            ("UNMATCHED_MARKER_SENTINEL", "{}\n<!-- /ads:team-only -->", "unmatched team-only end marker"),
            ("INLINE_MARKER_SENTINEL", "{} <!-- ads:team-only -->", "team-only marker must be alone"),
        ]
        for sentinel, body, diagnostic in cases:
            with self.subTest(sentinel=sentinel):
                put(self.src, front(extra="standalone: true\n", body=body.format(sentinel)))
                self.blocks(diagnostic, "--ads-ref", "WORKTREE")

    def test_unsafe_paths_and_symlinks(self):
        self.cfg["router"]["template"] = "../TRAVERSAL_SENTINEL"
        self.blocks("unsafe relative path")
        self.cfg["router"]["template"] = "router.md"
        (self.src.parent / "SYMLINK_SENTINEL").symlink_to(self.router)
        self.blocks("symlink not allowed", "--ads-ref", "WORKTREE")
        (self.src.parent / "SYMLINK_SENTINEL").unlink()
        (self.out / "UNMANAGED_SENTINEL").mkdir()
        self.blocks("unmanaged output path not in preserve")

    def test_links_missing_escaping_cross_skill_and_reference(self):
        for target, expected in [
            ("MISSING_LINK_SENTINEL.md", "does not resolve"),
            ("../../../../ESCAPING_LINK_SENTINEL.md", "escapes exported skills"),
            ("../role-reviewer/SKILL.md#CROSS_LINK_SENTINEL", "cross-skill Markdown link"),
            ("/ABSOLUTE_LINK_SENTINEL.md", "escapes exported skills"),
        ]:
            with self.subTest(target=target):
                put(self.src, front(extra="standalone: true\n", body=f"[label][ref]\n\n[ref]: {target}\n"))
                self.blocks(expected, "--ads-ref", "WORKTREE")
        self.cfg["allow_cross_skill_links"] = True
        put(self.src, front(extra="standalone: true\n",
                            body="[link](../role-reviewer/SKILL.md#CROSS_ALLOWED_SENTINEL)\n"
                                 "```md\n[example](FENCED_LINK_SENTINEL.md)\n```\n"))
        self.ok("--ads-ref", "WORKTREE")

    def test_existing_cache_for_another_origin_is_not_reused(self):
        cached = self.cache / "owner__upstream"
        cached.mkdir(parents=True)
        git(cached, "init", "--bare", "-q")
        conflicting = (self.root / "CACHE_ORIGIN_COLLISION_SENTINEL").as_uri()
        git(cached, "remote", "add", "origin", conflicting)
        with patch.object(exp.shutil, "copytree", wraps=exp.shutil.copytree) as copy:
            for mode in (("--report",), ()):
                code, _, err = self.invoke(*mode)
                self.assertEqual(code, 1, err)
                self.assertIn("cache origin mismatch", err)
            copy.assert_not_called()
        self.assertEqual(git(cached, "remote", "get-url", "origin"), conflicting)
        self.assertFalse((self.out / "sources.json").exists())

    def test_upstream_pin_licensing_and_rename(self):
        entry = self.cfg["upstreams"][0]
        entry["sha"] = "SHORT_PIN_SENTINEL"
        self.blocks("40-hex SHA")
        entry["sha"] = self.pin
        entry["license"] = "SPDX_NOT_ALLOWED_SENTINEL"
        self.blocks("license is not allowed")
        entry["license"] = "Apache-2.0"
        entry["rename_frontmatter"] = False
        self.blocks("upstream name zeta does not match")
        entry["rename_frontmatter"] = True
        entry["license_file"] = "MISSING_LICENSE_SENTINEL"
        self.blocks("not a regular file in the pinned tree")
        entry.pop("license_file")
        entry["license_source"] = "frontmatter"
        entry["license"] = "MIT"
        self.blocks("frontmatter license does not match")
        entry["license"] = "Apache-2.0"
        (self.up / "LICENSE").unlink()
        entry["sha"] = snapshot(self.up)
        self.ok()
        self.assertIn("No license text is supplied", (self.out / "THIRD_PARTY_NOTICES.md").read_text())

    def test_frontmatter_license_must_not_hide_root_text(self):
        entry = self.cfg["upstreams"][0]
        entry.pop("license_file")
        entry["license_source"] = "frontmatter"
        self.blocks("license_source frontmatter cannot omit", "--report")

    def test_bump_updates_only_config_and_derived_pin(self):
        entry = self.cfg["upstreams"][0]
        self.cfg["ads_skills"][0]["derived_from"] = {
            k: entry[k] for k in ("repo", "sha", "license", "license_file")
        }
        put(self.up / "bump.txt", "BUMP_HEAD_SENTINEL")
        new_sha = snapshot(self.up)
        stdout, _ = self.ok("--bump-upstreams")
        self.assertIn(f"{self.pin} → {new_sha}", stdout)
        updated = json.loads(self.config.read_bytes())
        self.assertEqual(updated["upstreams"][0]["sha"], new_sha)
        self.assertEqual(updated["ads_skills"][0]["derived_from"]["sha"], new_sha)
        self.assertFalse((self.out / "plugin.json").exists())
        self.assertFalse(self.cache.exists())

    def test_budgets_including_map_and_preserved_files(self):
        old = self.cfg["budgets"]
        for key, value, sentinel in [
            ("router_bytes", 2, "ROUTER_BUDGET_SENTINEL"),
            ("total_bytes", 2, "TOTAL_BUDGET_SENTINEL"),
            ("per_file_bytes", 2, "FILE_BUDGET_SENTINEL"),
            ("per_skill_bytes", 2, "SKILL_BUDGET_SENTINEL"),
            ("per_skill_bytes", {"beta": 2}, "MAPPED_BUDGET_SENTINEL"),
            ("per_skill_bytes", {"default": 2}, "DEFAULT_BUDGET_SENTINEL"),
        ]:
            with self.subTest(sentinel=sentinel):
                self.cfg["budgets"] = {key: value}
                self.blocks(key)
        self.cfg["budgets"] = old

    def test_all_builtin_patterns_and_router_pattern(self):
        for index, pattern in enumerate(exp.PIPELINE_TEXT):
            with self.subTest(pattern=pattern):
                put(self.src, front(extra="standalone: true\n",
                                    body=f"BUILTIN_BRANCH_{index}_SENTINEL {pattern}\n"))
                self.blocks(pattern, "--ads-ref", "WORKTREE", "--report")
        put(self.router, front("router-skill", body="{{skills_index}}\nCONSUMER_FORBIDDEN_SENTINEL\n"))
        self.blocks("router.md:7:CONSUMER_FORBIDDEN_SENTINEL", "--report")

    def test_router_guards(self):
        for body, name, expected in [
            ("ROUTER_MISSING_INDEX_SENTINEL", "router-skill", "exactly one"),
            ("{{skills_index}}\nROUTER_DUPLICATE_INDEX_SENTINEL {{skills_index}}", "router-skill", "exactly one"),
            ("{{skills_index}}", "router-bad-name-sentinel", "router frontmatter name"),
        ]:
            with self.subTest(body=body):
                put(self.router, front(name, body=body))
                self.blocks(expected)

    def test_duplicate_skill_and_unknown_router_group(self):
        self.cfg["groups"][0]["skills"].append("unknown-group-sentinel")
        self.blocks("group refers to an unknown")
        self.cfg["groups"][0]["skills"].pop()
        self.cfg["upstreams"][0]["name"] = "beta"
        self.blocks("duplicate output skill name")

    def test_unapproved_ref_fails(self):
        self.blocks("invalid --ads-ref", "--ads-ref", "REF_FLAG_SENTINEL")

    def test_yaml_list_is_not_a_spec_string(self):
        put(self.src, front(extra='standalone: true\nallowed-tools:\n  - YAML_LIST_SENTINEL\n'))
        self.blocks("allowed-tools must be a string", "--ads-ref", "WORKTREE")

    def test_manifest_and_frontmatter_guards(self):
        manifest = self.cfg["manifest"]
        for key, value, expected in [
            ("unknown_manifest_sentinel", False, "unknown keys"),
            ("$schema", "WRONG_SCHEMA_SENTINEL", "Agent Plugins 1.0.0"),
            ("name", "-invalid-plugin", "invalid plugin name"),
            ("keywords", ["KEYWORD_TYPE_SENTINEL", 4], "keywords must be"),
            ("author", {"bogus_author_sentinel": "x"}, "unknown keys"),
            ("extensions", {"invalid_extension_sentinel": "x"}, "namespace objects"),
        ]:
            with self.subTest(key=key):
                self.cfg["manifest"] = dict(manifest, **{key: value})
                self.blocks(expected)
        self.cfg["manifest"] = manifest
        for description, extra, expected in [
            ("DESCRIPTION_LENGTH_SENTINEL" * 60, "", "1024-character"),
            ("OK", "compatibility: " + "COMPATIBILITY_LENGTH_SENTINEL" * 20 + "\n", "500-character"),
            ("OK", 'metadata: {"METADATA_TYPE_SENTINEL": 5}\n', "string-to-string"),
            ("OK", "version: 2\nmetadata:\n  version: METADATA_COLLISION_SENTINEL\n", "metadata collision"),
        ]:
            put(self.src, front(description=description, extra="standalone: true\n"+extra))
            self.blocks(expected, "--ads-ref", "WORKTREE")

    def test_validator_uses_example_set_for_other_flagged_sources(self):
        extra = self.ads / "skills/extra/SKILL.md"
        put(extra, front("extra", extra="standalone: true\n",
                         body="VALIDATOR_EXTRA_SENTINEL <AI_DEV_SHOP_ROOT>/skills/unknown/SKILL.md\n"))
        diag = exp.Diagnostics()
        validator.validate(self.ads, self.cfg, diag)
        self.assertEqual(diag.errors, ["skills/extra/SKILL.md:7:<AI_DEV_SHOP_ROOT>"])


if __name__ == "__main__":
    unittest.main()
