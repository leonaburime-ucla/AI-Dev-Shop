#!/usr/bin/env python3
"""Build, check, or review upstream updates for a catalog of agentic plugins."""

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import stat
import sys
import tempfile
from urllib.parse import unquote, urlsplit

sys.dont_write_bytecode = True
import export_plugin as exp


RECIPE_DIR = "agentic-plugins"
CONFIG = "plugin-export.json"
ROUTER_WARNING = 2048
REFERENCE = re.compile(r"`([^`\r\n]+)`\s+skill\s+in\s+the\s+`([^`\r\n]+)`\s+plugin\b")
ROOT_LEGAL = tuple(f"{base}{ext}" for base in ("LICENSE", "LICENCE", "COPYING", "NOTICE")
                   for ext in ("", ".md", ".txt"))


@dataclass
class Package:
    config: dict
    files: dict
    executable: set
    old: dict
    paths: set
    preserved: dict


def source_reader(ref):
    exp.require(ref in {"HEAD", "WORKTREE"} or exp.PIN.fullmatch(ref),
                "invalid --ads-ref (use HEAD, WORKTREE or a 40-hex commit)")
    worktree = ref == "WORKTREE"
    commit = exp.git(exp.ROOT, "rev-parse", "--verify", "HEAD" if worktree else ref).decode().strip()
    exp.require(exp.git(exp.ROOT, "cat-file", "-t", commit).strip() == b"commit", "--ads-ref must identify a commit")
    if worktree:
        return exp.Worktree(exp.ROOT), dict(ref=ref, commit=commit + "+worktree")
    return exp.GitTree(exp.ROOT, commit), dict(ref=ref, commit=commit)


def recipes(reader, temp, names):
    root = exp.ROOT / RECIPE_DIR
    if isinstance(reader, exp.Worktree):
        paths = [p for p in root.glob(f"*/{CONFIG}") if not p.parent.name.startswith(".")]
    else:
        paths = [exp.ROOT / rel for rel, _ in reader.entries(RECIPE_DIR)
                 if len(rel.split("/")) == 3 and rel.endswith("/" + CONFIG)]
    available = {p.parent.name: p for p in sorted(paths)}
    exp.require(available, "no plugin recipes at --ads-ref")
    exp.require(not names or names <= available.keys(), f"unknown recipe: {sorted(names - available.keys())}")
    for name in sorted(available):
        path = available[name]
        if not isinstance(reader, exp.Worktree):
            path = temp / name / CONFIG
            path.parent.mkdir(parents=True)
            path.write_bytes(reader.read(f"{RECIPE_DIR}/{name}/{CONFIG}"))
        else:
            exp.plain_local(root, f"{name}/{CONFIG}")
        cfg = exp.load_config(path)
        exp.require(cfg["manifest"]["name"] == name and exp.skill_name(name),
                    f"recipe name does not match manifest: {name}")
        exp.require(not cfg["manifest"].get("extensions"), f"recipe manifest must be host-agnostic: {name}")
        exp.require("router" in cfg, f"missing recipe router: {name}")
        if not isinstance(reader, exp.Worktree):
            router = exp.plain_local(path.parent, cfg["router"]["template"])
            router.parent.mkdir(parents=True, exist_ok=True)
            router.write_bytes(reader.read(f"{RECIPE_DIR}/{name}/{cfg['router']['template']}"))
        yield name, (path, cfg)


def host_pattern(names):
    return (re.compile(r"(?<![a-zA-Z0-9])(?:" + "|".join(re.escape(name) for name in names)
                       + r")(?![a-zA-Z0-9])", re.IGNORECASE) if names else None)


def scan_leaks(data, path, host, diag, portable=None):
    exp.scan_locations_and_secrets(data, path, diag)
    if host:
        text = (data if portable is None else portable).decode("utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            if host.search(line):
                diag.error(path, number, "host name")


def scan_package(name, pkg, host, diag, host_skills):
    router = f"skills/{pkg.config['router']['name']}/SKILL.md"
    section = exp.host_router_section(host_skills)
    host_paths = {f"skills/{skill}/{rel}" for skill, item in host_skills.items() for rel in item["files"]}
    for path, data in (pkg.files | pkg.preserved).items():
        label = f"{name}/{path}"
        host_match = host if path not in pkg.preserved and path not in host_paths else None
        scan_leaks(os.fsencode(path), label, host_match, diag)
        if path == "plugin.json":
            manifest = json.loads(data)
            extensions = manifest.pop("extensions", {})
            scan_leaks(exp.encoded_json(manifest), label, host, diag)
            scan_leaks(exp.encoded_json(extensions), f"{label} extensions", None, diag)
        elif path == router and section and data.endswith(section):
            scan_leaks(data, label, host, diag, portable=data[:-len(section)])
        elif path == "sources.json" and host_skills:
            index = json.loads(data)
            # Only exempt provenance reproduced from declared host inputs.
            for skill, item in host_skills.items():
                if index["skills"].get(skill) == exp.indexed_record(item):
                    del index["skills"][skill]
            scan_leaks(data, label, host, diag, portable=exp.encoded_json(index))
        else:
            scan_leaks(data, label, host_match, diag)
    size = len(pkg.files.get(router, b""))
    if size > exp.ROUTER_CAP:
        diag.error(f"{name}/{router}", 1, f"hard router cap: {size} > {exp.ROUTER_CAP}")
    elif size > ROUTER_WARNING:
        diag.warn(f"{name}/{router}", 1, f"router is {size} bytes (prefer <= {ROUTER_WARNING})")


def catalog_paths(root, exclude=()):
    if not root.exists():
        return {}
    exp.require(root.is_dir() and not root.is_symlink(), "catalog root must be a real directory")
    paths = {}
    for folder in sorted(root.iterdir()):
        if folder.name in exclude:
            continue
        manifest = folder / "plugin.json"
        if manifest.exists() or manifest.is_symlink():
            exp.require(not folder.is_symlink(), f"symlink in catalog: {folder.name}")
            name = exp.read_json(manifest).get("name")
            exp.require(name == folder.name, f"catalog folder does not match manifest: {folder.name}")
            paths[name] = folder
    return paths


def skill_docs(path):
    skills = path / "skills"
    if not skills.exists() and not skills.is_symlink():
        return []
    exp.require(skills.is_dir() and not skills.is_symlink(), f"invalid skills directory: {path.name}")
    return [(skill.name, skill) for skill in sorted(skills.iterdir())
            if skill.is_dir() and not skill.is_symlink() and (skill / "SKILL.md").is_file()]


def read_catalog(paths, recipes_by_name, upstreams, diag):
    owners = {}
    docs = {}
    for name, path in sorted(paths.items()):
        with diag.collect(name):
            docs[name] = skill_docs(path)
            for skill, folder in docs[name]:
                exp.read_local(folder / "SKILL.md")
                if skill in owners:
                    diag.error(name, 1, f"duplicate skill {skill}: {owners[skill]} and {name}")
                owners[skill] = name
            if name in recipes_by_name:
                cfg = recipes_by_name[name][1]
                for skill, target in cfg.get("external_skills", {}).items():
                    # Targets are validated after building the complete inventory.
                    if target not in paths:
                        diag.error(name, 1, f"unresolved external skill {skill} in {target}")
                verify_licenses(path, upstreams)
    for name, folders in docs.items():
        for skill, folder in folders:
            for file in sorted(folder.rglob("*")):
                if file.suffix.lower() not in exp.TEXT_FILES:
                    continue
                label = f"{name}/skills/{skill}/{file.relative_to(folder).as_posix()}"
                with diag.collect(label):
                    check_document(exp.decode(exp.read_local(file)), label, name, paths, owners, diag)
        if name in recipes_by_name:
            for skill, target in recipes_by_name[name][1].get("external_skills", {}).items():
                if owners.get(skill) != target:
                    diag.error(name, 1, f"unresolved external skill {skill} in {target}")


def check_document(text, label, name, paths, owners, diag):
    for match in REFERENCE.finditer(text):
        skill, plugin = match.groups()
        if owners.get(skill) != plugin:
            diag.error(label, text.count("\n", 0, match.start()) + 1,
                       f"unresolved external skill {skill} in {plugin}")
    links = list(exp.markdown_links(text))
    links.extend((text.count("\n", 0, m.start()) + 1, m[2].strip())
                 for m in exp.CODE.finditer(text) if re.fullmatch(r"[^\s`]+/[^\s`]+", m[2].strip()))
    for line, dest in links:
        target = urlsplit(dest.strip("<>"))
        if target.scheme or target.netloc or not target.path:
            continue
        raw_path = unquote(target.path)
        parts = posixpath.normpath(posixpath.join(posixpath.dirname(label), raw_path)).split("/")
        bare = raw_path.lstrip("/").split("/")
        named_plugin = any(bare[i - 1] in paths and bare[i - 1] != name
                           for i in range(1, len(bare)) if bare[i] == "skills")
        other_skill = len(bare) >= 3 and bare[0] == "skills" and owners.get(bare[1]) not in (None, name)
        escaped = parts[0] != name and (parts[0] in paths or "skills" in parts)
        if named_plugin or other_skill or escaped:
            diag.error(label, line, "cross-plugin path; refer to a skill by plugin name")


def verify_licenses(path, upstreams):
    records = exp.read_json(path / "sources.json")["upstreams"]
    notices = {}
    for record in records:
        source = record["license_source"]
        entry = {"repo": record["repo"], "sha": record["sha"], "license": record["license"]}
        if source == "frontmatter":
            entry["license_source"] = source
        else:
            entry["license_file"] = exp.safe_path(source)
        for skill in record["paths"] or [None]:
            if skill is not None:
                entry["path"] = exp.safe_path(skill)
            exp.register_license(upstreams, entry, notices)
    expected, notice = exp.render_notices(notices)
    exp.require(expected == records, "license digest mismatch in sources.json")
    exp.require(notice == exp.read_local(path / "THIRD_PARTY_NOTICES.md"), "license notice content mismatch")


def summary(name, pkg):
    def skills(data):
        return {p.split("/")[1] for p in data if p.startswith("skills/") and p.endswith("/SKILL.md")
                and p.count("/") == 2}

    old, new = skills(pkg.old), skills(pkg.files)
    before = sum(map(len, pkg.old.values()))
    after = sum(map(len, (pkg.files | pkg.preserved).values()))
    router = len(pkg.files[f"skills/{pkg.config['router']['name']}/SKILL.md"])
    print(f"{name}: +{len(new - old)}/-{len(old - new)} skills ({len(new)} total), "
          f"{before} → {after} bytes, router {router} bytes")


def delta(root, stage, packages):
    changed = False
    for name, package in packages.items():
        old, expected = package.old, package.files
        preserve = package.config.get("preserve", [])
        current_paths = {p for p in package.paths if p.split("/")[0] not in preserve}
        stage_paths = {p.relative_to(stage / name).as_posix() for p in (stage / name).rglob("*")
                       if p.relative_to(stage / name).parts[0] not in preserve}
        updates = (current_paths ^ stage_paths) | {
            p for p in old.keys() & expected.keys() if old[p] != expected[p] or
            bool((root / name / p).stat().st_mode & stat.S_IXUSR) != (p in package.executable)
        } | {p for p in current_paths & stage_paths if (p in old) != (p in expected)}
        for path in sorted(updates):
            status = "missing" if path not in current_paths else "extra" if path not in stage_paths else "changed"
            print(f"DRIFT {name}/{path}: {status}")
        changed |= bool(updates)
    return int(changed)


def publish(root, stage, names):
    created = not root.exists()
    root.mkdir(exist_ok=True)
    backup = stage.parent / "backup"
    backup.mkdir()
    moved, installed = [], []
    try:
        for name in names:
            target = root / name
            if target.exists():
                target.rename(backup / name)
                moved.append(name)
            (stage / name).rename(target)
            installed.append(name)
    except OSError:
        for name in reversed(installed):
            (root / name).rename(stage / name)
        for name in reversed(moved):
            (backup / name).rename(root / name)
        if created:
            root.rmdir()
        raise


def validate_paths(args, out, cache, host_root):
    toolkit = exp.ROOT.resolve()
    root = toolkit / RECIPE_DIR
    protected = (toolkit / "agents", toolkit / "skills", toolkit / ".git", toolkit / "framework",
                 cache, *([args.overlay_dir.resolve()] if args.overlay_dir else []),
                 *([host_root] if host_root is not None else []))
    exp.require(not toolkit.is_relative_to(out) and all(
        not (p.is_relative_to(out) or out.is_relative_to(p)) for p in protected)
        and (not out.is_relative_to(root) or out == root / ".build"),
        "output overlaps toolkit source, overlays, host skills or cache")


def build_catalog(args, configs, selected, reader, ads, upstreams, out, host_root):
    diag = exp.Diagnostics()
    host = host_pattern(args.forbid_host_name)
    for name, (path, cfg) in configs.items():
        for file in (path, exp.plain_local(path.parent, cfg["router"]["template"])):
            scan_leaks(exp.read_local(file), f"{name}/{file.name}", host, diag)
    if diag.errors:
        diag.emit()
        return 1
    if host_root is not None:
        for path in sorted(host_root.iterdir()):
            exp.require(path.name in configs, f"unknown host-skill plugin: {path.name}")
    if args.overlay_dir:
        configs = {name: (path, exp.merge_overlay(cfg, args.overlay_dir)) for name, (path, cfg) in configs.items()}
    host_skills = {}
    for name, (_, cfg) in configs.items():
        with diag.collect(name):
            host_skills[name] = exp.load_host_skills(cfg, host_root)
    if diag.errors:
        diag.emit()
        return 1
    # Check mode uses scratch only. Publish staging is on the output filesystem
    # so individual directory renames can be rolled back without copying.
    if not args.check:
        exp.require(out.parent.is_dir(), "parent of --out-root must exist")
    with tempfile.TemporaryDirectory(prefix=".agentic-plugins-", dir=None if args.check else out.parent) as scratch:
        stage = Path(scratch) / "stage"
        stage.mkdir()
        packages = {}
        for name in sorted(selected):
            path, cfg = configs[name]
            with diag.collect(name):
                old, paths = exp.output_snapshot(out / name, cfg.get("preserve", []))
                preserved = {p: data for p, data in old.items() if p.split("/")[0] in cfg.get("preserve", [])}
                files, executable = exp.build(cfg, path, reader, ads, upstreams, preserved, diag, host_skills[name])
                package = packages[name] = Package(cfg, files, executable, old, paths, preserved)
                scan_package(name, package, host, diag, host_skills[name])
                target = stage / name
                target.mkdir()
                exp.materialize(target, files, executable)
                for base in cfg.get("preserve", []):
                    source = out / name / base
                    if source.is_dir():
                        shutil.copytree(source, target / base)
                    elif source.is_file():
                        shutil.copy2(source, target / base)
        if not diag.errors:
            extra = (catalog_paths(args.catalog_root) if args.catalog_root else {})
            paths = {name: path for name, path in extra.items() if name not in configs}
            paths.update(catalog_paths(out, packages))
            paths.update({name: stage / name for name in packages})
            for name, path in paths.items():
                if name in configs and name not in packages:
                    _, cfg = configs[name]
                    old, entries = exp.output_snapshot(path, cfg.get("preserve", []))
                    kept = {p: b for p, b in old.items() if p.split("/")[0] in cfg.get("preserve", [])}
                    files = {p: b for p, b in old.items() if p not in kept}
                    exp.enforce_budgets(cfg, files, kept, diag)
                    scan_package(name, Package(cfg, files, set(), old, entries, kept), host, diag, host_skills[name])
            read_catalog(paths, configs, upstreams, diag)
        diag.emit()
        if diag.errors:
            return 1
        if args.check:
            return delta(out, stage, packages)
        publish(out, stage, packages)
        for name, package in packages.items():
            summary(name, package)
    return 0


def pinned_entries(config):
    for kind, entry in exp.config_entries(config):
        pin = entry if kind == "upstreams" else entry.get("derived_from")
        if pin:
            yield pin


def legal_snapshot(tree, pins):
    files = set(ROOT_LEGAL)
    declarations = set()
    for pin in pins:
        if "license_file" in pin:
            files.add(pin["license_file"])
        else:
            declarations.add(pin["path"] + "/SKILL.md")
    result = {file: tree.read(file) for file in files if list(tree.entries(file))}
    for file in declarations:
        fields, positions, _, _ = exp.read_frontmatter(exp.decode(tree.read(file)))
        result[file + " (license declaration)"] = (exp.decode(tree.read(file)).splitlines()[positions["license"]].encode()
                                                   if "license" in fields else b"")
    return result


def write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fd:
        temporary = Path(fd.name)
        try:
            fd.write(data)
            fd.close()
            temporary.chmod(stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def review_upstreams(args, configs, selected, upstreams):
    exp.require(not args.accept or args.ads_ref == "WORKTREE", "--accept requires --ads-ref WORKTREE")
    groups, heads = {}, {}
    for name in sorted(selected):
        for pin in pinned_entries(configs[name][1]):
            groups.setdefault((pin["repo"], pin["sha"]), []).append(pin)
    review = ["# Upstream pin review\n"]
    license_changed = False
    changed_recipes = []
    for (repo, old), pins in sorted(groups.items()):
        if repo not in heads:
            raw = exp.git(None, "ls-remote", "--", repo, "HEAD")
            match = re.fullmatch(rb"([0-9a-fA-F]{40})\tHEAD\n?", raw)
            exp.require(match, f"could not resolve default-branch HEAD: {repo}")
            heads[repo] = match[1].decode().lower()
        new = heads[repo]
        before, after = upstreams.tree(pins[0]), upstreams.tree({**pins[0], "sha": new})
        old_legal, new_legal = legal_snapshot(before, pins), legal_snapshot(after, pins)
        changed = [p for p in sorted(old_legal.keys() | new_legal.keys()) if old_legal.get(p) != new_legal.get(p)]
        license_changed |= bool(changed)
        files = exp.git(before.root, "diff", "--no-ext-diff", "--no-textconv", "--name-status", old, new, "--")
        diff = exp.git(before.root, "diff", "--no-ext-diff", "--no-textconv", old, new, "--")
        review.extend([f"\n## {repo}\n\nOld: `{old}`\n\nNew: `{new}`\n",
                       f"\nLicense / notice changes: {', '.join(changed) or 'none'}\n",
                       f"\nChanged files\n\n```text\n{files.decode(errors='replace')}```\n",
                       f"\nUnified diff\n\n````diff\n{diff.decode(errors='replace')}````\n"])
    output = args.review_file or Path.cwd() / "agentic-plugins-upstream-review.md"
    output = output.absolute()
    exp.require(not output.is_symlink() and not output.is_relative_to(exp.ROOT / RECIPE_DIR)
                and not output.is_relative_to(args.out_root.resolve()), "review file overlaps output or recipes")
    write_atomic(output, "".join(review).encode())
    print(f"Review: {output}")
    exp.require(not license_changed or (args.accept and args.accept_license_change),
                "license text changed; inspect the review and pass --accept --accept-license-change to proceed")
    if args.accept:
        for name in sorted(selected):
            path, config = configs[name]
            pins = list(pinned_entries(config))
            changes = [pin for pin in pins if pin["sha"] != heads[pin["repo"]]]
            if changes:
                for pin in changes:
                    pin["sha"] = heads[pin["repo"]]
                changed_recipes.append((path, exp.encoded_json(config)))
        for path, data in changed_recipes:
            write_atomic(path, data)
    return 0


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-root", type=Path, default=exp.ROOT / RECIPE_DIR / ".build")
    parser.add_argument("--overlay-dir", type=Path)
    parser.add_argument("--host-skills-dir", type=Path)
    parser.add_argument("--catalog-root", type=Path, help="read-only additional catalog for local builds")
    parser.add_argument("--forbid-host-name", action="append", default=[], metavar="NAME")
    parser.add_argument("--ads-ref", default="HEAD")
    parser.add_argument("--cache", type=Path, default=Path.home() / ".cache/ads-plugin-export")
    parser.add_argument("--only")
    parser.add_argument("--review-file", type=Path)
    parser.add_argument("--accept", action="store_true")
    parser.add_argument("--accept-license-change", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--bump-upstreams", action="store_true")
    args = parser.parse_args(argv)
    try:
        exp.require(args.bump_upstreams or not (args.accept or args.accept_license_change or args.review_file),
                    "review and acceptance flags require --bump-upstreams")
        exp.require(not args.accept_license_change or args.accept, "--accept-license-change requires --accept")
        exp.require(all(name.strip() for name in args.forbid_host_name), "host names must be nonempty")
        exp.require(not args.out_root.is_symlink(), "output root must be a real directory")
        if args.overlay_dir:
            exp.require(args.overlay_dir.is_dir() and not args.overlay_dir.is_symlink(), "overlay directory must be real")
        out, cache = args.out_root.resolve(), args.cache.expanduser().resolve()
        host_root = exp.host_input_root(args.host_skills_dir)
        validate_paths(args, out, cache, host_root)
        reader, ads = source_reader(args.ads_ref)
        only = set(args.only.split(",")) if args.only is not None else set()
        with tempfile.TemporaryDirectory(prefix="agentic-plugins-input-") as scratch:
            temp = Path(scratch)
            configs = dict(recipes(reader, temp / "recipes", only))
            selected = only or configs.keys()
            upstreams = exp.Upstreams(temp / "cache", cache)
            if args.bump_upstreams:
                return review_upstreams(args, configs, selected, upstreams)
            return build_catalog(args, configs, selected, reader, ads, upstreams, out, host_root)
    except (exp.ExportError, OSError, ValueError, TypeError, KeyError) as error:
        print(f"ERROR {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
