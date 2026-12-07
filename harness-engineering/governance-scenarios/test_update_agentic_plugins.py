"""Offline catalog updater regressions."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_plugin_export import exp, front, git, put, snapshot


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ads = self.root / "toolkit"
        self.ads.mkdir()
        git(self.ads, "init", "-q")
        self.out = self.root / "plugins"
        self.cache = self.root / "cache"
        self.overlays = self.root / "overlays"
        self.recipes = self.ads / "agentic-plugins"
        self.recipe("alpha", "Core fixture.")
        self.recipe("beta", "Another fixture.")
        self.commit = snapshot(self.ads)

    def recipe(self, name, body, **options):
        cfg = dict(manifest={"$schema": exp.SCHEMA, "name": name, "version": "1.0.0"},
                   router={"name": name, "template": "router.md"}, preserve=["NOTICE"],
                   budgets={"router_bytes": 4096, "per_file_bytes": 16000, "total_bytes": 20000})
        cfg.update(options)
        file = put(self.recipes / name / "plugin-export.json", exp.encoded_json(cfg))
        put(file.with_name("router.md"), front(name, body=body + "\n{{skills_index}}\n"))
        return file

    def native(self, name, skill, body="Native fixture."):
        put(self.out / name / "plugin.json", exp.encoded_json({"name": name}))
        put(self.out / name / "skills" / skill / "SKILL.md", front(skill, body=body))

    def invoke(self, *args):
        import update_agentic_plugins as update
        return self.call(update.run, ["--ads-ref", "WORKTREE", "--cache", str(self.cache),
                                      "--out-root", str(self.out), *args])

    def call(self, function, args):
        stderr, stdout = io.StringIO(), io.StringIO()
        with patch.object(exp, "ROOT", self.ads), contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            code = function(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def state(self):
        return {str(p.relative_to(self.out)): p.read_bytes() for p in self.out.rglob("*") if p.is_file()}

    def ok(self, *args):
        code, out, err = self.invoke(*args)
        self.assertEqual(code, 0, err + out)
        return out + err

    def blocks(self, error, *args):
        before = self.state()
        code, _, err = self.invoke(*args)
        self.assertEqual(code, 1, err)
        self.assertIn(error, err)
        self.assertEqual(before, self.state())

    def host_options(self):
        return ("--overlay-dir", str(self.overlays), "--host-skills-dir", str(self.root / "host-skills"),
                "--forbid-host-name", "LocalBrand")

    def host_overlay(self, names):
        put(self.overlays / "alpha.json", exp.encoded_json({"host_skills": names}))

    def host_skill(self, name="localbrand-guide", text=None):
        return put(self.root / "host-skills" / "alpha" / name / "SKILL.md",
                   text if text is not None else front(name, "Use LocalBrand guidance.", body="LocalBrand only.\n"))

    def test_host_bytes_provenance_router_and_partial_build(self):
        name = "site-guide"
        self.host_overlay([name])
        skill = self.host_skill(name, front(name, "Use LocalBrand guidance.", body="[Guide](refs/guide.md)\n")
                                .replace("\n", "\r\n").encode())
        ref = put(skill.parent / "refs/guide.md", b"LocalBrand guide\r\n")
        binary = put(skill.parent / "payload.bin", b"\x00\xff\r\n")
        binary.chmod(0o755)
        self.recipe("beta", f"Use the `{name}` skill in the `alpha` plugin.")
        args = self.host_options()
        self.ok(*args)
        self.ok(*args, "--only", "beta")
        self.ok(*args, "--check")
        state = self.state()
        files = {str(p.relative_to(skill.parent)): p.read_bytes() for p in (skill, ref, binary)}
        for path, data in files.items():
            self.assertEqual(state[f"alpha/skills/{name}/{path}"], data)
        self.assertTrue((self.out / "alpha/skills" / name / binary.name).stat().st_mode & 0o100)
        index = json.loads(state["alpha/sources.json"])["skills"][name]
        self.assertEqual(index["origin"], "host")
        self.assertEqual(index["files"], {p: hashlib.sha256(b).hexdigest() for p, b in files.items()})
        self.assertNotIn("host_skills", json.loads(state["alpha/plugin.json"]))
        router = state["alpha/skills/alpha/SKILL.md"]
        self.assertIn(b"<!-- ads:host-skills -->\n## Host skills\n\n"
                      b"- `site-guide` \xe2\x80\x94 Use LocalBrand guidance.\n<!-- /ads:host-skills -->", router)
        ref.write_bytes(b"Changed LocalBrand guide\n")
        code, out, err = self.invoke(*args, "--check")
        self.assertEqual(code, 1, err)
        self.assertIn("skills/site-guide/refs/guide.md", out)
        self.assertEqual(state, self.state())

    def test_host_missing_and_unlisted_are_distinct_errors(self):
        self.host_overlay(["localbrand-guide"])
        (self.root / "host-skills").mkdir()
        self.blocks("missing host skill: localbrand-guide", *self.host_options())
        self.blocks("requires --host-skills-dir", "--overlay-dir", str(self.overlays))
        self.host_skill()
        self.host_skill("unlisted-guide")
        self.blocks("unlisted host skill: unlisted-guide", *self.host_options(), "--only", "beta")
        self.host_overlay([])
        self.blocks("unlisted host skill: localbrand-guide", *self.host_options())

    def test_host_overlay_name_validation(self):
        self.host_skill()
        for bad in ("xyz", {"localbrand-guide": True}, ["../walkout"], ["double--dash"], ["x" * 65],
                    ["localbrand-guide", "localbrand-guide"]):
            with self.subTest(bad=bad):
                self.host_overlay(bad)
                self.blocks("host_skills must contain unique valid skill names", *self.host_options())

    def test_host_frontmatter_matches_directory_and_skill_spec(self):
        name = "localbrand-guide"
        self.host_overlay([name])
        for header, error in (
            (front("different"), "host skill frontmatter name must match its directory"),
            (f"---\nname: {name}\n---\n", "description must be a string"),
            (front(name, "a" * 1025), "1024-character limit"),
            (front(name, extra="compatibility: " + "x" * 501 + "\n"), "500-character limit"),
            (front(name, extra="standalone: true\n"), "host skill has non-spec frontmatter keys"),
        ):
            with self.subTest(error=error):
                self.host_skill(name, header)
                self.blocks(error, *self.host_options())

    def test_host_compatibility_if_present_cannot_be_empty(self):
        name = "localbrand-guide"
        self.host_overlay([name])
        self.host_skill(name, front(name, extra='compatibility: ""\n'))
        self.blocks("compatibility must be a nonempty string", *self.host_options())

    def test_host_rejects_unknown_plugins_non_directories_and_symlinks(self):
        self.host_overlay(["localbrand-guide"])
        skill = self.host_skill()
        stray = put(self.root / "host-skills/unknown/stray/SKILL.md", front("stray"))
        self.blocks("unknown host-skill plugin: unknown", *self.host_options())
        stray.unlink()
        stray.parent.rmdir()
        stray.parent.parent.rmdir()
        link = skill.parent / "link.md"
        link.symlink_to(skill)
        self.blocks("symlink in host skill", *self.host_options())
        link.unlink()
        skill.unlink()
        self.blocks("missing host SKILL.md", *self.host_options())
        skill.parent.rmdir()
        put(skill.parent, "Not a directory.")
        self.blocks("host skill must be a real directory", *self.host_options())

    def test_host_output_cannot_overlap_host_inputs(self):
        self.host_overlay(["localbrand-guide"])
        self.host_skill()
        self.blocks("output overlaps", *self.host_options(), "--out-root", str(self.root / "host-skills"))

    def test_host_root_must_be_a_real_directory(self):
        self.host_overlay([])
        self.blocks("host skills root must be a real directory", *self.host_options())
        self.host_skill()
        link = self.root / "host-link"
        link.symlink_to(self.root / "host-skills", target_is_directory=True)
        self.blocks("host skills root must be a real directory", *self.host_options(), "--host-skills-dir", str(link))

    def test_host_collision_with_recipe_files_and_catalog(self):
        self.host_overlay(["alpha"])
        self.host_skill("alpha")
        self.blocks("host skill conflicts with recipe skill: alpha", *self.host_options())
        self.host_overlay(["localbrand-guide"])
        self.host_skill("alpha").unlink()
        (self.root / "host-skills/alpha/alpha").rmdir()
        self.host_skill()
        self.native("native", "localbrand-guide")
        self.blocks("duplicate skill localbrand-guide", *self.host_options())

    def test_host_catalog_references_and_markdown_links_are_validated(self):
        name = "localbrand-guide"
        self.host_overlay([name])
        self.host_skill(name, front(name, body="Use the `not-there` skill in the `beta` plugin.\n"))
        self.blocks("unresolved external skill not-there in beta", *self.host_options())
        self.host_skill(name, front(name, body="[Missing](missing.md)\n"))
        self.blocks("Markdown link does not resolve", *self.host_options())

    def test_host_file_bytes_and_generated_router_count_toward_budgets(self):
        self.host_overlay(["localbrand-guide"])
        skill = self.host_skill(text=front("localbrand-guide", "a" * 1024))
        ref = put(skill.parent / "large.dat", b"Z" * 4000)
        for budget, limit in (("total_bytes", 4000), ("per_file_bytes", 3999),
                              ("per_skill_bytes", 4500), ("router_bytes", 1000)):
            with self.subTest(budget=budget):
                self.recipe("alpha", "Core fixture.", budgets={budget: limit})
                self.blocks(budget, *self.host_options())
        ref.unlink()
        self.recipe("alpha", "C" * 3200, budgets={})
        self.blocks("hard router cap", *self.host_options())

    def test_host_scope_still_scans_paths_secrets_and_portable_router(self):
        name = "localbrand-guide"
        self.host_overlay([name])
        for body, error in (("/Users/fixture/desktop", "workstation path"),
                            ("-----BEGIN " + "PRIVATE KEY-----", "secret-looking string")):
            with self.subTest(error=error):
                self.host_skill(name, front(name, body=body))
                self.blocks(error, *self.host_options())
                self.host_skill(name, front(name, description=body))
                self.blocks(error, *self.host_options())
        self.host_skill()
        self.ok(*self.host_options())
        router = self.out / "alpha/skills/alpha/SKILL.md"
        put(router, router.read_bytes().replace(b"## Host skills\n", b"## Host skills\nLocalBrand extra line\n"))
        self.blocks("host name", *self.host_options(), "--only", "beta")

    def test_host_provenance_exemption_does_not_trust_tampered_sources(self):
        self.host_overlay(["localbrand-guide"])
        self.host_skill()
        self.ok(*self.host_options())
        path = self.out / "alpha/sources.json"
        index = json.loads(path.read_bytes())
        index["skills"]["localbrand-guide"]["extra"] = "LocalBrand tampered"
        put(path, exp.encoded_json(index))
        self.blocks("host name", *self.host_options(), "--only", "beta")

    def test_host_standalone_export_uses_the_same_input_path_and_drift_rules(self):
        self.host_overlay(["localbrand-guide"])
        source = self.host_skill()
        args = ["--ads-ref", "WORKTREE", "--cache", str(self.cache), "--config",
                str(self.recipes / "alpha/plugin-export.json"), "--out", str(self.out / "alpha"),
                *self.host_options()[:-2]]
        code, _, err = self.call(exp.run, args)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.call(exp.run, [*args, "--check"])[0], 0)
        self.assertEqual(self.state()["alpha/skills/localbrand-guide/SKILL.md"], source.read_bytes())
        put(source, front("localbrand-guide", body="Revised host skill.\n"))
        self.assertEqual(self.call(exp.run, [*args, "--check"])[0], 1)

    def test_host_standalone_requires_router_and_keeps_hard_cap_and_leak_checks(self):
        name = "localbrand-guide"
        self.host_overlay([name])
        source = self.host_skill()
        config = self.recipe("alpha", "Core fixture.")
        args = ["--ads-ref", "WORKTREE", "--cache", str(self.cache), "--config", str(config),
                "--out", str(self.out / "alpha"), *self.host_options()[:-2]]
        def rejects(message):
            code, _, err = self.call(exp.run, args)
            self.assertEqual(code, 1, err)
            self.assertIn(message, err)
            self.assertFalse((self.out / "alpha").exists())
        cfg = json.loads(config.read_bytes())
        del cfg["router"]
        put(config, exp.encoded_json(cfg))
        rejects("host_skills requires a plugin router")
        self.recipe("alpha", "C" * 3950, budgets={})
        rejects("hard router cap")
        self.recipe("alpha", "Core fixture.")
        put(source, front(name, body="/workspace/fixture/documents"))
        rejects("workstation path")

    def test_overlay_extension_only_and_portable_recipe(self):
        overlay = self.overlays / "alpha.json"
        put(overlay, '{"extensions":{"fixture":{"id":"fixture/alpha"}}}')
        args = ("--overlay-dir", str(self.overlays), "--forbid-host-name", "fixture/alpha")
        self.ok(*args)
        self.assertEqual(json.loads((self.out / "alpha/plugin.json").read_text())["extensions"],
                         {"fixture": {"id": "fixture/alpha"}})
        put(overlay, '{"description":"override"}')
        self.blocks("unknown keys: ['description']", *args)
        put(overlay, '{"extensions":{"fixture":true}}')
        self.blocks("namespace objects", *args)

    def test_exporter_overlay_is_extension_only(self):
        overlay = put(self.overlays / "alpha.json", '{"name":"override"}')
        args = ["--ads-ref", "WORKTREE", "--cache", str(self.cache), "--config",
                str(self.recipes / "alpha/plugin-export.json"), "--out", str(self.out / "alpha"),
                "--overlay-dir", str(overlay.parent)]
        code, _, err = self.call(exp.run, args)
        self.assertEqual(code, 1)
        self.assertIn("unknown keys: ['name']", err)
        put(overlay, '{"extensions":{"fixture":{"id":"fixture/alpha"}}}')
        self.assertEqual(self.call(exp.run, args)[0], 0)

    def test_failure_in_last_recipe_leaves_whole_root_untouched(self):
        self.ok()
        put(self.out / "alpha/NOTICE", "Preserved notice.")
        self.recipe("alpha", "This update should not appear.")
        self.recipe("beta", "B" * 4200, budgets={})
        self.blocks("hard router cap",)
        self.assertEqual((self.out / "alpha/NOTICE").read_text(), "Preserved notice.")

    def test_publish_rolls_back_after_second_plugin_rename_error(self):
        self.ok()
        before = self.state()
        self.recipe("alpha", "An updated first fixture.")
        original = Path.rename
        def fail_second(path, target):
            if path.name == "beta" and path.parent.name == "stage":
                raise OSError("simulated staging rename failure")
            return original(path, target)
        with patch.object(Path, "rename", fail_second):
            self.blocks("simulated staging rename failure")
        self.assertEqual(before, self.state())

    def test_router_warning_and_plugin_budgets(self):
        self.recipe("alpha", "A" * 2100)
        self.assertIn("WARNING", self.ok())
        self.recipe("alpha", "A" * 800, budgets={"per_file_bytes": 650})
        self.blocks("per_file_bytes")
        self.recipe("alpha", "A" * 300, budgets={"total_bytes": 500})
        self.blocks("total_bytes")

    def test_drift_reports_bytes_modes_and_missing_without_writing(self):
        out = self.ok()
        self.assertIn("router", out)
        self.ok("--check")
        file = put(self.out / "beta/plugin.json", "{}")
        skill = self.out / "alpha/skills/alpha/SKILL.md"
        skill.chmod(0o755)
        (self.out / "beta/THIRD_PARTY_NOTICES.md").unlink()
        before = self.state()
        code, out, _ = self.invoke("--check")
        self.assertEqual(code, 1)
        for name in (file.name, skill.name, "THIRD_PARTY_NOTICES.md"):
            self.assertIn(name, out)
        self.assertEqual(before, self.state())
        self.assertTrue(skill.stat().st_mode & 0o100)

    def test_catalog_checks_native_duplicates_even_in_only_mode(self):
        self.native("native", "native-specialty")
        self.native("second-native", "native-specialty")
        self.blocks("duplicate skill native-specialty", "--only", "alpha")

    def test_catalog_reference_must_resolve_to_real_skill(self):
        self.recipe("alpha", "Use the `target` skill in the `native` plugin.")
        self.native("native", "not-target")
        self.blocks("unresolved external skill target in native")
        self.native("native", "target")
        self.ok()
        self.recipe("alpha", "Declared but not present.", external_skills={"other": "native"})
        self.blocks("unresolved external skill other in native")

    def test_native_catalog_also_rejects_cross_plugin_paths(self):
        self.native("native", "target", "[Unsafe](../../../beta/skills/beta/SKILL.md)")
        self.blocks("cross-plugin path")

    def test_rejects_bare_cross_plugin_paths_and_rewrites_router_pointers(self):
        self.native("native", "target")
        self.recipe("alpha", "Load `../../../native/skills/target/SKILL.md`.")
        self.blocks("cross-plugin path")
        self.recipe("alpha", "Load `<AI_DEV_SHOP_ROOT>/skills/target/SKILL.md`.",
                    external_skills={"target": "native"})
        self.ok()
        self.assertIn(b"the `target` skill in the `native` plugin (when that plugin is enabled)",
                      self.state()["alpha/skills/alpha/SKILL.md"])

    def test_license_notice_content_is_verified_on_partial_updates(self):
        self.upstream_fixture()
        self.ok()
        put(self.out / "alpha/THIRD_PARTY_NOTICES.md", "Tampered upstream notices.")
        self.blocks("license notice content mismatch", "--only", "beta")

    def test_leak_guards_on_recipe_and_generated_overlay(self):
        self.recipe("alpha", "ConsumerBrand should never be in a recipe.")
        self.blocks("host name", "--forbid-host-name", "ConsumerBrand")
        self.recipe("alpha", "A portable router.")
        put(self.overlays / "alpha.json", '{"extensions":{"fixture":{"path":"/' + 'Users/operator/local"}}}')
        self.blocks("workstation path", "--overlay-dir", str(self.overlays))
        put(self.overlays / "alpha.json", '{"extensions":{"fixture":{"value":"' + 'ghp_' + 'A' * 36 + '"}}}')
        self.blocks("secret-looking", "--overlay-dir", str(self.overlays))

    def test_bad_spelling_of_a_catalog_reference_is_not_ignored(self):
        self.native("native", "target")
        self.recipe("alpha", "Use the `target` skill in the `Native` plugin.")
        self.blocks("unresolved external skill target in Native")

    def test_json_escaped_windows_workstation_path_is_not_ignored(self):
        overlay = self.overlays / "alpha.json"
        windows = chr(92).join(("C:", "Users", "operator", "local"))
        put(overlay, exp.encoded_json({"extensions": {"fixture": {"path": windows}}}))
        self.blocks("workstation path", "--overlay-dir", str(self.overlays))

    def test_pinned_ref_uses_committed_recipes_and_worktree_can_differ(self):
        self.recipe("alpha", "New worktree text.")
        self.ok("--ads-ref", self.commit)
        self.assertIn(b"Core fixture.", self.state()["alpha/skills/alpha/SKILL.md"])
        self.ok()
        self.assertIn(b"New worktree text.", self.state()["alpha/skills/alpha/SKILL.md"])

    def test_explicit_ref_uses_checkout_catalog_for_local_build(self):
        self.recipe("alpha", "Use the `target` skill in the `native` plugin.")
        self.native("native", "target")
        local = self.root / "local"
        self.ok("--out-root", str(local), "--catalog-root", str(self.out))
        self.assertFalse((local / "native").exists())

    def test_reject_unknown_selection_and_overlapping_output(self):
        self.blocks("unknown recipe", "--only", "not-a-plugin")
        self.blocks("output overlaps", "--out-root", str(self.recipes / "alpha"))

    def upstream_fixture(self):
        up = self.root / "owner/upstream"
        up.mkdir(parents=True)
        git(up, "init", "-q")
        put(up / "skills/up/SKILL.md", front("up", body="Old content."))
        put(up / "LICENSE", "Original upstream license.\n")
        old = snapshot(up)
        cfg = self.recipe("alpha", "An upstream fixture.", allowed_licenses=["MIT"],
                          upstreams=[dict(repo=up.as_uri(), sha=old, path="skills/up",
                                          name="up", license="MIT", license_file="LICENSE")])
        return up, old, cfg

    def test_license_hash_is_recorded_and_checked_for_an_unselected_build(self):
        up, _, _ = self.upstream_fixture()
        self.ok()
        index = self.out / "alpha/sources.json"
        source = json.loads(index.read_text())
        record = source["upstreams"][0]
        self.assertEqual(record["license_sha256"], hashlib.sha256((up / "LICENSE").read_bytes()).hexdigest())
        record["license_sha256"] = "0" * 64
        put(index, exp.encoded_json(source))
        self.blocks("license digest mismatch", "--only", "beta")

    def test_bump_review_and_explicit_license_acceptance(self):
        up, old, cfg = self.upstream_fixture()
        put(up / "skills/up/SKILL.md", front("up", body="New content."))
        put(up / "LICENSE", "Changed upstream license.\n")
        new = snapshot(up)
        review = self.root / "review.md"
        args = ("--bump-upstreams", "--review-file", str(review))
        before = cfg.read_bytes()
        self.blocks("license text changed", *args)
        report = review.read_text()
        for item in (old, new, "skills/up/SKILL.md", "LICENSE", "+New content."):
            self.assertIn(item, report)
        self.assertEqual(before, cfg.read_bytes())
        self.blocks("license text changed", *args, "--accept")
        self.assertEqual(before, cfg.read_bytes())
        self.ok(*args, "--accept", "--accept-license-change")
        self.assertIn(new, cfg.read_text())
        self.assertFalse(self.out.exists())

    def test_bump_without_accept_does_not_edit_pins(self):
        up, old, cfg = self.upstream_fixture()
        put(up / "skills/up/SKILL.md", front("up", body="New content."))
        new = snapshot(up)
        review = self.root / "review.md"
        self.ok("--bump-upstreams", "--review-file", str(review))
        self.assertIn(old, cfg.read_text())
        self.assertIn(new, review.read_text())
