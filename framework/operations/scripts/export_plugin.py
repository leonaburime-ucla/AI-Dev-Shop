#!/usr/bin/env python3
"""Build a portable Agent Plugins 1.0.0 directory without running skill code."""

import argparse
from bisect import bisect_right
import contextlib
import fnmatch
import hashlib
import html
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[3]
SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MANAGED = ("skills", "plugin.json", "sources.json", "THIRD_PARTY_NOTICES.md")
SKILL_KEYS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
PIPELINE_TEXT = ("<AI_DEV_SHOP_ROOT>", "ADS-memory", "ADS_MEMORY_ROOT",
                 ".claude/commands", "agents/coordinator")
STANDALONE = "<!-- ads:standalone -->"
TEAM_START = "<!-- ads:team-only -->"
TEAM_END = "<!-- /ads:team-only -->"
TEAM_MARKER = re.compile(r"<!--\s*/?ads:team-only\b")
PIN = re.compile(r"[0-9a-fA-F]{40}\Z")
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
PLUGIN_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\Z")
TEXT_FILES = {".md", ".markdown", ".mdx"}
ROUTER_CAP = 4096
WORKSTATION = re.compile(
    r"(?<![\w/])(?:/Users/|/home/|/workspace/|[A-Za-z]:[/\\]+Users[/\\]+)"
    r"[a-zA-Z0-9_.@-]+[/\\]+[a-zA-Z0-9_-][a-zA-Z0-9_.@-]*"
)
SECRETS = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
    r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{50,}|"
    r"AKIA[A-Z0-9]{16}|sk-(?:proj-)?[A-Za-z0-9_-]{32,}|xox[baprs]-[A-Za-z0-9-]{24,})\b"
)
FIELD = re.compile(r"([A-Za-z_][\w.-]*):(?:[ \t]+(.*)|$)")
# Markdown destinations with angle wrappers, escaped chars, and balanced parens.
PARENS = r"\((?:[^()\\\n]|\\.|\((?:[^()\\\n]|\\.)*\))*\)"
PLACEHOLDER_DEST = r"<?<AI_DEV_SHOP_ROOT>/[^\s()<>]+>?"
DEST = PLACEHOLDER_DEST + r"|<[^<>\n]+>|(?:[^\s()\\<>]|\\.|" + PARENS + r")+"
TITLE = r"""(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?"""
LINK = re.compile(r"\[((?:\\.|[^\[\]\\\n]|\[[^\]\n]*\])*)\]\(\s*(" + DEST +
                  r"|)" + TITLE + r"\s*\)")
DEFINITION = re.compile(r"^\s{0,3}\[([^\]\n]+)\]:[ \t]*(" + DEST + r")" + TITLE + r"[ \t]*$")
CODE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
CROSS_REF = re.compile(
    r"<AI_DEV_SHOP_ROOT>/(?:skills/(?P<skill>[a-z0-9-]+)(?=/|[\s`<>\])}',;]|$)"
    r"(?:/[^\s`<>\[\](){}\"',;]*[\w/-])?|agents/(?P<agent>[a-z0-9-]+)/skills\.md\b)"
)


class ExportError(Exception):
    pass


class Diagnostics:
    def __init__(self):
        self.errors = []
        self.warnings = []

    def error(self, path, line, pattern):
        self.errors.append(f"{path}:{line}:{pattern}")

    def warn(self, path, line, pattern):
        self.warnings.append(f"{path}:{line}:{pattern}")

    @contextlib.contextmanager
    def collect(self, path):
        try:
            yield
        except UnicodeDecodeError as error:
            before = error.object[:error.start]
            line = len(re.findall(rb"\r\n|\n|\r", before)) + 1
            self.error(path, line, "invalid UTF-8")
        except (ExportError, OSError) as error:
            self.error(path, 1, str(error))

    def emit(self):
        for issue in sorted(set(self.errors)):
            print(f"ERROR {issue}", file=sys.stderr)
        for issue in sorted(set(self.warnings)):
            print(f"WARNING {issue}", file=sys.stderr)


def require(condition, message):
    if not condition:
        raise ExportError(message)


def closed(value, allowed, required=()):
    require(isinstance(value, dict), "expected an object")
    require(not (value.keys() - set(allowed)), f"unknown keys: {sorted(value.keys() - set(allowed))}")
    require(not (set(required) - value.keys()), f"missing keys: {sorted(set(required) - value.keys())}")


def strings(value):
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def skill_name(value):
    return isinstance(value, str) and len(value) <= 64 and NAME.fullmatch(value)


def plugin_name(value):
    return (isinstance(value, str) and len(value) <= 64 and PLUGIN_NAME.fullmatch(value)
            and "--" not in value and ".." not in value)


def safe_path(value):
    require(isinstance(value, str) and value and "\\" not in value and
            not any(ord(ch) < 32 for ch in value) and
            all(p not in ("", ".", "..", ".git") for p in value.split("/")),
            f"unsafe relative path: {value!r}")
    return value


def plain_local(root, rel):
    current = root
    for part in safe_path(rel).split("/"):
        current = current / part
        require(not current.is_symlink(), f"symlink not allowed: {rel}")
    return current


def read_local(file):
    require(file.is_file() and not file.is_symlink(), f"not a regular file: {file.name}")
    return file.read_bytes()


def repo_parts(repo):
    require(isinstance(repo, str) and not any(ch.isspace() for ch in repo), "invalid repository URL")
    url = urlsplit(repo)
    require((url.scheme == "https" and url.hostname and not url.username) or
            (url.scheme == "file" and not url.netloc and url.path.startswith("/")),
            "repository URL must be https:// or local file://")
    require(not url.query and not url.fragment, "repository URL must not have a query or fragment")
    parts = PurePosixPath(url.path).parts
    require(len(parts) >= 3, "repository URL must have an owner and repo")
    owner, name = parts[-2], parts[-1].removesuffix(".git")
    require(all(re.fullmatch(r"[a-zA-Z0-9_.-]+", p) and p not in {".", ".."} for p in (owner, name)),
            "invalid repository owner or name")
    return owner, name


def validate_manifest(value):
    closed(value, ("$schema", "name", "version", "description", "author", "homepage",
                   "repository", "license", "keywords", "extensions"), ("$schema", "name"))
    require(value["$schema"] == SCHEMA, "manifest must target Agent Plugins 1.0.0")
    require(plugin_name(value["name"]), "invalid plugin name")
    for key in ("version", "description", "homepage", "repository", "license"):
        require(key not in value or isinstance(value[key], str), f"manifest {key} must be a string")
    if "author" in value:
        closed(value["author"], ("name", "email", "url"))
        require(all(isinstance(v, str) for v in value["author"].values()), "author values must be strings")
    if "keywords" in value:
        require(isinstance(value["keywords"], list) and all(isinstance(v, str) for v in value["keywords"]),
                "keywords must be an array of strings")
    if "extensions" in value:
        require(isinstance(value["extensions"], dict) and
                all(k and isinstance(v, dict) for k, v in value["extensions"].items()),
                "extensions must be an object of namespace objects")


def validate_pin(entry, allowed):
    repo_parts(entry["repo"])
    require(isinstance(entry["sha"], str) and PIN.fullmatch(entry["sha"]), "pin must be a 40-hex SHA")
    require(isinstance(entry["license"], str) and entry["license"] in allowed,
            f"license is not allowed: {entry['license']!r}")
    require(("license_file" in entry) != ("license_source" in entry),
            "declare exactly one of license_file or license_source")
    if "license_file" in entry:
        safe_path(entry["license_file"])
    else:
        require(entry["license_source"] == "frontmatter", 'license_source must be "frontmatter"')


def exclusions(entry, key):
    entries = entry.get(key, [])
    require(strings(entries), f"{key} must be an array of paths")
    for item in entries:
        safe_path(item)
    return entries


def config_entries(cfg):
    for key in ("ads_skills", "ads_agents", "upstreams"):
        for entry in cfg.get(key, []):
            yield key, entry


def validate_config(cfg):
    closed(cfg, ("manifest", "preserve", "allowed_licenses", "forbidden_patterns",
                 "allow_cross_skill_links", "external_skills", "ads_skills", "ads_agents", "upstreams",
                 "router", "groups", "budgets"), ("manifest",))
    validate_manifest(cfg["manifest"])
    external = cfg.get("external_skills", {})
    require(isinstance(external, dict), "external_skills must be an object")
    for name, owner in external.items():
        require(skill_name(name), f"invalid external skill name: {name!r}")
        require(plugin_name(owner), f"invalid external plugin name for {name}: {owner!r}")
        require(owner != cfg["manifest"]["name"], f"external skill must name another plugin: {name}")
    preserve = exclusions(cfg, "preserve")
    require(len(set(preserve)) == len(preserve) and
            all("/" not in p and p.casefold() not in {m.casefold() for m in MANAGED} for p in preserve),
            "preserve must contain unique unmanaged root names")
    for key in ("allowed_licenses", "forbidden_patterns"):
        require(strings(cfg.get(key, [])), f"{key} must be an array of nonempty strings")
    for pattern in cfg.get("forbidden_patterns", []):
        try:
            compiled = re.compile(pattern)
        except re.error as error:
            raise ExportError(f"invalid forbidden pattern {pattern!r}: {error}") from error
        require(not compiled.search(""), f"forbidden pattern matches empty text: {pattern!r}")
    require(type(cfg.get("allow_cross_skill_links", False)) is bool, "allow_cross_skill_links must be boolean")
    allowed = cfg.get("allowed_licenses", [])
    for key in ("ads_skills", "ads_agents", "upstreams", "groups"):
        require(isinstance(cfg.get(key, []), list), f"{key} must be an array")
    pin_keys = {"repo", "sha", "license", "license_file", "license_source"}
    sources = set()
    names = set()
    for kind, entry in config_entries(cfg):
        if kind == "upstreams":
            closed(entry, pin_keys | {"path", "name", "exclude_globs", "rename_frontmatter"},
                   {"repo", "sha", "license", "path", "name"})
            validate_pin(entry, allowed)
            safe_path(entry["path"])
            exclusions(entry, "exclude_globs")
            require(type(entry.get("rename_frontmatter", False)) is bool, "rename_frontmatter must be boolean")
            name = entry["name"]
        else:
            if kind == "ads_skills":
                closed(entry, {"source", "name", "exclude_files", "derived_from"}, {"source"})
                exclusions(entry, "exclude_files")
                name = entry.get("name", entry["source"])
                if "derived_from" in entry:
                    pin = entry["derived_from"]
                    closed(pin, pin_keys | {"path"}, {"repo", "sha", "license"})
                    validate_pin(pin, allowed)
                    if "path" in pin:
                        safe_path(pin["path"])
                    if pin.get("license_source") == "frontmatter":
                        require("path" in pin, "derived_from frontmatter license requires its upstream path")
            else:
                closed(entry, {"source", "description"}, {"source", "description"})
                require(isinstance(entry["description"], str) and 0 < len(entry["description"].strip()) <= 1024
                        and len(entry["description"]) <= 1024, "invalid agent description")
                name = f"role-{entry['source']}"
            require(skill_name(entry["source"]), f"invalid source name: {entry['source']!r}")
            identity = (kind, entry["source"])
            require(identity not in sources, f"duplicate first-party source: {entry['source']}")
            sources.add(identity)
        require(skill_name(name) and name not in names, f"invalid or duplicate output skill name: {name!r}")
        names.add(name)
    router = cfg.get("router")
    if "router" in cfg:
        closed(router, {"name", "template"}, {"name", "template"})
        require(skill_name(router["name"]) and router["name"] not in names, "invalid or duplicate router name")
        safe_path(router["template"])
    require(router is not None or not cfg.get("groups"), "groups require a router")
    for group in cfg.get("groups", []):
        closed(group, {"area", "hint", "skills"}, {"area", "hint", "skills"})
        for key in ("area", "hint"):
            require(isinstance(group[key], str) and group[key].strip() and
                    len(group[key].splitlines()) == 1, f"invalid group {key}")
        require(strings(group["skills"]) and bool(group["skills"]) and
                len(set(group["skills"])) == len(group["skills"]) and
                set(group["skills"]) <= names, "group refers to an unknown or duplicate skill")
    budgets = cfg.get("budgets", {})
    closed(budgets, {"router_bytes", "per_file_bytes", "per_skill_bytes", "total_bytes"})
    for key, limit in budgets.items():
        if key == "per_skill_bytes" and isinstance(limit, dict):
            require(limit.keys() <= names | {"default"} | ({router["name"]} if router else set()),
                    "per-skill budget refers to an unknown skill")
            limits = limit.values()
        else:
            limits = (limit,)
        require(all(type(v) is int and v > 0 for v in limits), f"{key} must use positive integer limits")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON key: {key}")
        result[key] = value
    return result


def invalid_constant(value):
    raise ExportError(f"non-JSON constant: {value}")


def read_json(file):
    return json.loads(read_local(file), object_pairs_hook=unique_object, parse_constant=invalid_constant)


def merge_overlay(cfg, directory):
    manifest = cfg["manifest"]
    overlay = plain_local(directory, manifest["name"] + ".json")
    if not overlay.exists():
        return cfg
    data = read_json(overlay)
    closed(data, {"extensions", "host_skills"})
    manifest = dict(manifest)
    if "extensions" in data:
        validate_manifest({**manifest, "extensions": data["extensions"]})
        # Merge at the namespace boundary: the host owns its complete namespace.
        manifest["extensions"] = {**manifest.get("extensions", {}), **data["extensions"]}
    return {**cfg, "manifest": manifest, "host_skills": data.get("host_skills", [])}


def host_input_root(root):
    if root is not None:
        require(root.is_dir() and not root.is_symlink(), "host skills root must be a real directory")
        return root.resolve()
    return None


def scan_locations_and_secrets(data, label, diag):
    for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
        if WORKSTATION.search(line):
            diag.error(label, number, "workstation path")
        if SECRETS.search(line):
            diag.error(label, number, "secret-looking string")


def read_host_skill(folder, plugin, name):
    source = f"{plugin}/{name}"
    files, executable = {}, set()
    for path in sorted(folder.rglob("*")):
        rel = safe_path(path.relative_to(folder).as_posix())
        require(not path.is_symlink(), f"symlink in host skill: {source}/{rel}")
        if not path.is_dir():
            files[rel] = read_local(path)
            if path.stat().st_mode & 0o111:
                executable.add(rel)
    require("SKILL.md" in files, f"missing host SKILL.md: {source}")
    fields, _, body, offset = read_frontmatter(decode(files["SKILL.md"]))
    require(fields.get("name") == name, f"host skill frontmatter name must match its directory: {source}")
    require(not (fields.keys() - SKILL_KEYS), f"host skill has non-spec frontmatter keys: {source}")
    valid_skill(fields)
    markdown = {rel: (decode(data), f"{source}/{rel}", None) for rel, data in files.items()
                if rel != "SKILL.md" and PurePosixPath(rel).suffix.lower() in TEXT_FILES}
    markdown["SKILL.md"] = (body, f"{source}/SKILL.md", list(range(offset + 1, offset + 1 + len(body.splitlines()))))
    record = dict(origin="host", source_path=source, rewrites=0, stripped_blocks=0)
    return dict(files=files, executable=executable, markdown=markdown, record=record,
                description=fields["description"])


def load_host_skills(cfg, root):
    names = cfg.get("host_skills", [])
    require(strings(names) and all(map(skill_name, names)) and len(set(names)) == len(names),
            "host_skills must contain unique valid skill names")
    require(not names or root is not None, "host_skills requires --host-skills-dir")
    require(not names or "router" in cfg, "host_skills requires a plugin router")
    if root is None:
        return {}
    plugin = cfg["manifest"]["name"]
    folder = plain_local(root, plugin)
    require(not folder.exists() or folder.is_dir(), f"host-skill plugin must be a real directory: {plugin}")
    actual = {path.name: path for path in folder.iterdir()} if folder.exists() else {}
    missing, extra = set(names) - actual.keys(), actual.keys() - set(names)
    require(not missing, f"missing host skill: {', '.join(sorted(missing))}")
    require(not extra, f"unlisted host skill: {', '.join(sorted(extra))}")
    reserved = {cfg["router"]["name"]} if "router" in cfg else set()
    reserved.update(rewrite_map(cfg).values())
    reserved.update(entry["name"] for entry in cfg.get("upstreams", []))
    packages = {}
    for name in sorted(names):
        require(name not in reserved, f"host skill conflicts with recipe skill: {name}")
        path = actual[name]
        require(path.is_dir() and not path.is_symlink(), f"host skill must be a real directory: {name}")
        packages[name] = read_host_skill(path, plugin, name)
    return packages


def host_router_section(packages):
    if not packages:
        return b""
    lines = ["\n\n<!-- ads:host-skills -->", "## Host skills", ""]
    for name, package in sorted(packages.items()):
        description = html.escape(" ".join(package["description"].split()), quote=False)
        lines.append(f"- `{name}` — {description}")
    return "\n".join([*lines, "<!-- /ads:host-skills -->", ""]).encode()


def indexed_record(package):
    return {**package["record"], "files": {path: hashlib.sha256(data).hexdigest()
                                           for path, data in sorted(package["files"].items())}}


def load_config(file):
    cfg = read_json(file)
    validate_config(cfg)
    return cfg


def encoded_json(value):
    return (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()


def decode(data):
    return data.decode("utf-8-sig")


def lf(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def scalar(value):
    """Read the YAML scalar forms used by skill headers, rejecting unsupported constructs."""
    value = value.strip()
    if value.startswith('"'):
        # YAML also permits several escapes JSON does not; handle those without
        # evaluating arbitrary tags, aliases, or object constructors.
        match = re.fullmatch(r'("(?:[^"\\]|\\.)*")[ \t]*(?:#.*)?', value)
        require(match is not None, "invalid double-quoted frontmatter scalar")
        quoted = match[1]
        extras = {"0": "\0", "a": "\a", "v": "\v", "e": "\x1b", " ": " ",
                  "N": "\u0085", "_": "\u00a0", "L": "\u2028", "P": "\u2029", "\t": "\t"}
        def escape(m):
            code = m[1]
            if code in extras:
                return json.dumps(extras[code])[1:-1]
            if code.startswith(("x", "U")):
                return json.dumps(chr(int(code[1:], 16)))[1:-1]
            return m[0]
        try:
            return json.loads(re.sub(r"\\(x[0-9a-fA-F]{2}|U[0-9a-fA-F]{8}|.)", escape, quoted))
        except (ValueError, OverflowError) as error:
            raise ExportError("invalid double-quoted frontmatter escape") from error
    if value.startswith("'"):
        match = re.fullmatch(r"'((?:[^']|'')*)'[ \t]*(?:#.*)?", value)
        require(match is not None, "invalid single-quoted frontmatter scalar")
        return match[1].replace("''", "'")
    value = re.split(r"(?:^|\s+)#", value, maxsplit=1)[0].rstrip()
    if value in {"true", "false", "null", "~", "True", "False", "TRUE", "FALSE", "Null", "NULL", ""}:
        return {"true": True, "false": False}.get(value.lower())
    if re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", value):
        return float(value) if "." in value else int(value)
    require(not value.startswith(("&", "*", "!", "{", "[")), "unsupported frontmatter scalar")
    return value


def block_scalar(style, lines):
    indent = min((len(line) - len(line.lstrip(" ")) for line in lines if line.strip()), default=0)
    values = [line[indent:] if line.strip() else "" for line in lines]
    if style.startswith(">"):
        # Fold plain line breaks, preserving paragraph breaks and indentation.
        text = "\n".join(values)
        text = re.sub(r"(?<=[^\n])\n(?=[^\n ])", " ", text)
        text = re.sub(r"(?<=[^\n])\n(\n+)(?=[^\n])", r"\1", text)
    else:
        text = "\n".join(values)
    text += "\n" if lines else ""
    if style.endswith("-"):
        return text.rstrip("\n")
    if style.endswith("+"):
        return text
    return text.rstrip("\n") + ("\n" if text.strip("\n") else "")


def read_frontmatter(text):
    """Return fields, line indexes and body. Only string maps and scalars are emitted."""
    lines = text.splitlines(keepends=True)
    require(lines and lines[0].rstrip("\r\n") == "---", "missing opening frontmatter delimiter")
    end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip("\r\n") == "---"), None)
    require(end is not None, "missing closing frontmatter delimiter")
    fields, positions = {}, {}
    i = 1
    while i < end:
        line = lines[i].rstrip("\r\n")
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        match = FIELD.fullmatch(line)
        require(match is not None, f"unsupported frontmatter syntax on line {i + 1}")
        key, raw = match[1], match[2] or ""
        require(key not in fields, f"duplicate frontmatter key {key}")
        positions[key] = i
        j = i + 1
        while j < end and (not lines[j].strip() or lines[j].startswith((" ", "\t")) or
                           lines[j].startswith("#")):
            j += 1
        extra = [line.rstrip("\r\n") for line in lines[i + 1:j] if not line.startswith("#")]
        if re.fullmatch(r"[|>][+-]?(?:\s+#.*)?", raw):
            fields[key] = block_scalar(raw.split()[0], extra)
        elif key == "metadata" and (not raw.strip() or raw.lstrip().startswith("#")):
            entries = {}
            for entry in extra:
                if not entry.strip() or entry.lstrip().startswith("#"):
                    continue
                item = FIELD.fullmatch(entry.strip())
                if item is None:
                    item = re.fullmatch(r'("(?:[^"\\]|\\.)*"):[ \t]*(.*)', entry.strip())
                require(item is not None, "metadata must be a flat string map")
                subkey = scalar(item[1])
                require(isinstance(subkey, str) and subkey not in entries, "invalid or duplicate metadata key")
                entries[subkey] = scalar(item[2] or "")
            fields[key] = entries or None
        elif not raw.strip() and any(line.lstrip().startswith("- ") for line in extra):
            # A YAML sequence is not a space-delimited spec string.
            fields[key] = [line.lstrip()[2:] for line in extra if line.lstrip().startswith("- ")]
        elif key not in SKILL_KEYS and (extra and any(line.strip() for line in extra) or
                                         raw.startswith(("{", "["))):
            # Unknown upstream data is opaque. For first-party output it is
            # carried as string metadata, never interpreted as YAML.
            fields[key] = "\n".join([raw, *extra]).strip()
        elif key == "metadata" and raw.startswith("{"):
            try:
                fields[key] = json.loads(raw, object_pairs_hook=unique_object)
            except json.JSONDecodeError as error:
                raise ExportError("use block or JSON string-map metadata") from error
        else:
            fields[key] = scalar(" ".join([raw, *(part.strip() for part in extra if part.strip())]))
        i = j
    return fields, positions, "".join(lines[end + 1:]), end + 1


def valid_skill(fields):
    require(skill_name(fields.get("name")), "invalid skill name")
    for key, limit in (("description", 1024), ("compatibility", 500)):
        if key == "description" or key in fields:
            value = fields.get(key)
            require(isinstance(value, str) and (key != "description" or value.strip()) and len(value) <= limit,
                    f"{key} must be a string within the {limit}-character limit")
    require("compatibility" not in fields or fields["compatibility"].strip(),
            "compatibility must be a nonempty string")
    for key in ("license", "allowed-tools"):
        require(key not in fields or isinstance(fields[key], str), f"{key} must be a string")
    if "metadata" in fields:
        metadata = fields["metadata"]
        require(isinstance(metadata, dict) and
                all(isinstance(k, str) and isinstance(v, str) for k, v in metadata.items()),
                "metadata must be a string-to-string map")


def yaml_string(value):
    return json.dumps(value, ensure_ascii=False).replace("\u0085", "\\N").replace("\u2028", "\\L").replace("\u2029", "\\P")


def render_frontmatter(fields):
    lines = ["---"]
    for key in ("name", "description", "license", "compatibility", "allowed-tools", "metadata"):
        if key not in fields:
            continue
        value = fields[key]
        if key == "metadata":
            if value:
                lines.append("metadata:")
                lines.extend(f"  {yaml_string(k)}: {yaml_string(v)}" for k, v in sorted(value.items()))
            else:
                lines.append("metadata: {}")
        else:
            lines.append(f"{key}: {yaml_string(value)}")
    return "\n".join([*lines, "---", ""])


def begin_skill(text, origin):
    if origin == "ads-agent":
        first, sep, body = text.partition("\n")
        require(first == STANDALONE and sep, "agent missing leading standalone flag")
        return {}, {}, body, 1
    fields, positions, body, offset = read_frontmatter(text)
    if origin == "ads-skill":
        require(fields.get("standalone") is True, "skill missing standalone: true")
    return fields, positions, body, offset


def strip_team_blocks(text, source, diag, offset=0):
    lines, numbers = [], []
    stack = []
    stripped = 0
    for index, line in enumerate(text.splitlines(keepends=True), offset + 1):
        marker = line.strip()
        if TEAM_MARKER.search(line):
            if marker == TEAM_START:
                if stack:
                    diag.error(source, index, "nested team-only marker")
                stack.append(index)
                stripped += 1
            elif marker == TEAM_END:
                if stack:
                    stack.pop()
                else:
                    diag.error(source, index, "unmatched team-only end marker")
            else:
                diag.error(source, index, "team-only marker must be alone on its line")
            continue
        if not stack:
            lines.append(line)
            numbers.append(index)
    for index in stack:
        diag.error(source, index, "unclosed team-only block")
    return "".join(lines), numbers, stripped


def rewrite_refs(text, mapping, external=None):
    count = 0

    def target(match):
        if match["skill"]:
            local = mapping.get(("skills", match["skill"]))
            name = match["skill"]
        else:
            local = mapping.get(("agents", match["agent"]))
            name = f"role-{match['agent']}"
        if local:
            return f"the `{local}` skill"
        if external and name in external:
            return f"the `{name}` skill in the `{external[name]}` plugin (when that plugin is enabled)"
        return None

    def replace(match):
        nonlocal count
        rendered = target(match)
        if rendered:
            count += 1
            return rendered
        return match[0]

    def line_links(match):
        dest = match[2]
        ref = CROSS_REF.fullmatch(dest) or (
            CROSS_REF.fullmatch(dest[1:-1]) if dest.startswith("<") and dest.endswith(">") else None)
        if ref and target(ref):
            return f"{match[1]} ({replace(ref)})"
        return match[0]

    def code_span(match):
        if external:
            bare = match[2].strip()
            ref = CROSS_REF.fullmatch("<AI_DEV_SHOP_ROOT>/" + bare)
            if ref:
                name = ref["skill"] or f"role-{ref['agent']}"
                if name in external or bare in (f"skills/{name}/SKILL.md", f"agents/{ref['agent']}/skills.md"):
                    if target(ref):
                        return replace(ref)
        if any(target(ref) for ref in CROSS_REF.finditer(match[2])):
            return CROSS_REF.sub(replace, match[2].strip())
        return match[0]

    return "\n".join(CROSS_REF.sub(replace, CODE.sub(code_span, LINK.sub(line_links, line)))
                     for line in text.split("\n")), count


def scan_patterns(text, source, diag, patterns, numbers=None, warn=False):
    report = diag.warn if warn else diag.error
    for index, line in enumerate(text.splitlines()):
        for label, pattern in patterns:
            if pattern.search(line):
                report(source, numbers[index] if numbers is not None else index + 1, label)


def portability_patterns(cfg, upstream=False):
    custom = [(p, re.compile(p)) for p in cfg.get("forbidden_patterns", [])]
    return custom if upstream else [(p, re.compile(re.escape(p))) for p in PIPELINE_TEXT] + custom


def markdown_lines(text):
    fence = None
    for index, line in enumerate(text.splitlines()):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            continue
        if marker:
            fence = marker[1]
            continue
        spans = [match.span() for match in CODE.finditer(line)]
        yield index, line, spans


def inline_link_matches(line_group):
    """Match an inline link even when its destination is wrapped across lines."""
    offsets, offset = [], 0
    for _, line, _ in line_group:
        offsets.append(offset)
        offset += len(line) + 1
    contents = "\n".join(line for _, line, _ in line_group)
    for match in LINK.finditer(contents):
        row = bisect_right(offsets, match.start()) - 1
        index, line, spans = line_group[row]
        column = match.start() - offsets[row]
        if any(start <= column < end for start, end in spans):
            continue
        if column and line[column - 1] == "\\":
            continue
        yield index, column, min(len(line), match.end() - offsets[row]), match[2]


def markdown_links(text):
    definitions, references = {}, []
    groups, group = [], []
    for index, line, spans in markdown_lines(text):
        definition = DEFINITION.fullmatch(line)
        if not line.strip() or definition or (group and group[-1][0] + 1 != index):
            if group:
                groups.append(group)
                group = []
        if definition:
            definitions.setdefault(" ".join(definition[1].casefold().split()), (index, definition[2]))
        elif line.strip() and (group or len(line) - len(line.lstrip(" ")) < 4):
            group.append((index, line, spans))
    if group:
        groups.append(group)
    for group in groups:
        occupied = {}
        for index, start, end, target in inline_link_matches(group):
            occupied.setdefault(index, []).append((start, end))
            yield index, target
        for index, line, spans in group:
            for match in re.finditer(r"(?<!\\)\[([^\]\n]+)\](?:\[([^\]\n]*)\])?", line):
                if not any(start <= match.start() < end for start, end in (*spans, *occupied.get(index, ()))):
                    references.append(" ".join((match[2] or match[1]).casefold().split()))
    for name in sorted(set(references)):
        if name in definitions:
            yield definitions[name]


def check_links(text, source, name, rel, available, cross, diag, numbers=None):
    for index, target in markdown_links(text):
        if not target or target.startswith(("#", "?")):
            continue
        link = target[1:-1] if target.startswith("<") else target
        link = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", link)
        # Split fragment/query before unquoting so encoded delimiters stay in the filename.
        line = numbers[index] if numbers is not None else index + 1
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", link) or link.startswith("//"):
            continue
        path = unquote(re.split(r"[#?]", link, maxsplit=1)[0])
        if not path:
            continue
        resolved = posixpath.normpath(posixpath.join(name, posixpath.dirname(rel), path))
        if path.startswith("/") or "\\" in path or resolved == ".." or resolved.startswith("../"):
            diag.error(source, line, f"Markdown link escapes exported skills: {target}")
        elif resolved.split("/", 1)[0] != name and not cross:
            diag.error(source, line, f"cross-skill Markdown link: {target}")
        elif resolved not in available:
            diag.error(source, line, f"Markdown link does not resolve to an exported file: {target}")


def rewrite_map(cfg):
    return {(kind.removeprefix("ads_"), e["source"]):
            e.get("name", e["source"]) if kind == "ads_skills" else f"role-{e['source']}"
            for kind, e in config_entries(cfg) if kind != "upstreams"}


def available_files(skills):
    return {f"{name}/{rel}" for name, pkg in skills.items() for rel in pkg["files"]}


def project_first_party(files, source, name, origin, mapping, cfg, diag, description=None):
    """Project one first-party source. Return payload and diagnostic line mappings."""
    if "SKILL.md" not in files:
        raise ExportError("missing SKILL.md")
    text = lf(decode(files["SKILL.md"]))
    fields, _, body, offset = begin_skill(text, origin)
    # Frontmatter marker errors should point at the original lines too.
    if origin == "ads-skill":
        strip_team_blocks(text[:len(text) - len(body)], source, diag)
    data = dict.fromkeys(("rewrites", "stripped_blocks"), 0)
    data.update(origin=origin, source_path=source)
    if origin == "ads-agent":
        fields = {"name": name, "description": description}
    else:
        if fields.get("name") != name:
            require(skill_name(fields.get("name")), "invalid source skill name")
            data["renamed_from"] = fields["name"]
        fields["name"] = name
        fields.pop("standalone")
        extras = fields.keys() - SKILL_KEYS
        if extras:
            fields.setdefault("metadata", {})
            require(isinstance(fields["metadata"], dict), "metadata must be a string-to-string map")
            for key in sorted(extras):
                require(key not in fields["metadata"], f"metadata collision for {key}")
                value = fields.pop(key)
                fields["metadata"][key] = (value if isinstance(value, str) else
                                           json.dumps(value, ensure_ascii=False, sort_keys=True))
    valid_skill(fields)
    patterns = portability_patterns(cfg)
    scan_patterns(text.splitlines()[0] + "\n" + "\n".join(text.splitlines()[1:offset]), source, diag, patterns)
    output, markdown = {}, {}
    for rel, raw in sorted(files.items()):
        file = source if rel == "SKILL.md" else f"{posixpath.dirname(source)}/{rel}"
        if rel != "SKILL.md":
            try:
                original = lf(decode(raw))
            except UnicodeDecodeError:
                original = None
            if original is None or "\0" in original:
                if PurePosixPath(rel).suffix.lower() in TEXT_FILES:
                    diag.error(file, 1, "invalid UTF-8 Markdown")
                scan_patterns(raw.decode("utf-8", errors="surrogateescape"), file, diag, patterns)
                output[rel] = raw
                continue
        else:
            original = body
        clean, numbers, stripped = strip_team_blocks(original, file, diag, offset if rel == "SKILL.md" else 0)
        clean, rewrites = rewrite_refs(clean, mapping, cfg.get("external_skills"))
        scan_patterns(clean, file, diag, patterns, numbers)
        data["rewrites"] += rewrites
        data["stripped_blocks"] += stripped
        if PurePosixPath(rel).suffix.lower() in TEXT_FILES:
            markdown[rel] = (clean, file, numbers)
        if rel == "SKILL.md":
            clean = render_frontmatter(fields) + clean
        output[rel] = clean.encode()
    return {"files": output, "record": data, "markdown": markdown}


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    command = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "protocol.ext.allow=never"]
    if repo is not None:
        command += ["-C", str(repo)]
    result = subprocess.run([*command, *args], capture_output=True, env=env, check=False)
    if result.returncode:
        raise ExportError(result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return result.stdout


class GitTree:
    def __init__(self, root, sha):
        self.root, self.sha = root, sha

    def entries(self, path):
        data = git(self.root, "ls-tree", "-r", "-z", self.sha, "--", path)
        for entry in data.split(b"\0"):
            if entry:
                desc, rel = entry.split(b"\t", 1)
                mode, _, _ = desc.split()
                yield safe_path(rel.decode()), mode

    def read(self, path):
        require(list(self.entries(path)) in [[(path, b"100644")], [(path, b"100755")]],
                f"not a regular file in the pinned tree: {path}")
        return self.blob(path)

    def blob(self, path):
        return git(self.root, "show", f"{self.sha}:{path}")

    def executable(self, path):
        return {file for file, mode in self.entries(path) if mode == b"100755"}

    def tree(self, path, exclude=(), globs=()):
        files, dropped = {}, []
        for file, mode in self.entries(path):
            require(file.startswith(path + "/"), f"not a skill directory: {path}")
            rel = file[len(path) + 1:]
            if rel in exclude or any(fnmatch.fnmatchcase(rel, glob) for glob in globs):
                dropped.append(rel)
            else:
                require(mode in {b"100644", b"100755"}, f"non-regular Git entry: {file}")
                files[rel] = self.blob(file)
        return files, sorted(dropped)


class Worktree:
    def __init__(self, root):
        self.root = root

    def read(self, path):
        return read_local(plain_local(self.root, path))

    def executable(self, path):
        directory = plain_local(self.root, path)
        return {p.relative_to(self.root).as_posix() for p in directory.rglob("*")
                if not p.is_symlink() and p.is_file() and p.stat().st_mode & stat.S_IXUSR}

    def tree(self, path, exclude=(), globs=()):
        root = plain_local(self.root, path)
        require(root.is_dir(), f"missing source directory: {path}")
        files, dropped = {}, []
        # Export repository content plus intentional untracked files, not ignored
        # local artifacts such as bytecode, editor data or tool installations.
        tracked = git(self.root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", path)
        for raw in sorted(set(tracked.split(b"\0")) - {b""}):
            file = safe_path(raw.decode())
            require(file.startswith(path + "/"), f"not a skill directory: {path}")
            rel = file[len(path) + 1:]
            if rel in exclude or any(fnmatch.fnmatchcase(rel, glob) for glob in globs):
                dropped.append(rel)
            else:
                item = plain_local(self.root, file)
                if item.exists():  # a tracked worktree deletion is a deletion
                    files[rel] = read_local(item)
        return files, sorted(dropped)


class Upstreams:
    def __init__(self, cache, seed=None):
        self.cache, self.seed = cache, seed
        self.trees = {}

    def tree(self, entry):
        repo, sha = entry["repo"], entry["sha"].lower()
        key = (repo, sha)
        if key in self.trees:
            return self.trees[key]
        owner, name = repo_parts(repo)
        rel = f"{owner}__{name}"
        target = plain_local(self.cache, rel)
        if not target.exists():
            self.cache.mkdir(parents=True, exist_ok=True)
            seed = plain_local(self.seed, rel) if self.seed else None
            if seed is not None and seed.exists():
                require(seed.is_dir() and self.origin(seed) == repo, f"cache origin mismatch: {rel}")
                # Report mode must never fill or update the persistent cache.
                shutil.copytree(seed, target)
            else:
                git(None, "clone", "--bare", "--filter=blob:none", "--", repo, str(target))
        require(target.is_dir() and self.origin(target) == repo, f"cache origin mismatch: {rel}")
        try:
            git(target, "cat-file", "-e", sha)
        except ExportError:
            git(target, "fetch", "--no-tags", "origin", sha)
        require(git(target, "cat-file", "-t", sha).strip() == b"commit", f"pin is not a commit: {sha}")
        tree = self.trees[key] = GitTree(target, sha)
        return tree

    @staticmethod
    def origin(target):
        return git(target, "config", "--local", "--get", "remote.origin.url").decode().strip()


def renamed_upstream(data, position, name):
    lines = data.splitlines(keepends=True)
    old = lines[position]
    ending = old[len(old.rstrip(b"\r\n")):]
    fields = old.rstrip(b"\r\n")
    require(fields.startswith(b"name:"), "cannot locate upstream name line")
    match = re.fullmatch(rb"""name:([ \t]+)(?:"[^"]*"|'[^']*'|[^ \t#]+)([ \t]*(?:#.*)?)""", fields)
    require(match is not None, "upstream name must be a single scalar line to rename")
    lines[position] = b"name:" + match[1] + name.encode() + match[2] + ending
    return b"".join(lines)


def project_upstream(tree, entry, cfg, diag):
    path, name = entry["path"], entry["name"]
    files, dropped = tree.tree(path, globs=entry.get("exclude_globs", []))
    require("SKILL.md" in files, f"missing upstream SKILL.md: {path}")
    fields, positions, body, offset = read_frontmatter(decode(files["SKILL.md"]))
    source = f"{entry['repo']}@{entry['sha']}:{path}"
    for key in sorted(fields.keys() - SKILL_KEYS):
        diag.warn(f"{source}/SKILL.md", positions[key] + 1, f"non-spec frontmatter key: {key}")
    old = fields.get("name")
    require(skill_name(old), f"invalid upstream name: {old!r}")
    record = dict(origin="upstream", source_path=source, rewrites=0, stripped_blocks=0)
    if old != name:
        require(entry.get("rename_frontmatter") is True, f"upstream name {old} does not match {name}")
        files["SKILL.md"] = renamed_upstream(files["SKILL.md"], positions["name"], name)
        record["renamed_from"] = old
        fields["name"] = name
    # Pinned third-party headers are immutable except for an approved rename.
    # Surface deviations rather than rewriting third-party metadata silently.
    for key in ("description", "compatibility", "license", "allowed-tools", "metadata"):
        if key not in fields and key != "description":
            continue
        try:
            valid_skill({"name": name, "description": "placeholder", **{key: fields.get(key)}})
        except ExportError as error:
            diag.warn(f"{source}/SKILL.md", positions.get(key, 0) + 1, str(error))
    if dropped:
        record["dropped_files"] = dropped
    markdown = {}
    for rel, payload in sorted(files.items()):
        file = f"{source}/{rel}"
        text = payload.decode("utf-8", errors="surrogateescape")
        scan_patterns(text, file, diag, portability_patterns(cfg, upstream=True), warn=True)
        if PurePosixPath(rel).suffix.lower() in TEXT_FILES:
            if rel == "SKILL.md":
                markdown[rel] = (body, file, list(range(offset + 1, offset + 1 + len(body.splitlines()))))
            else:
                markdown[rel] = (text, file, None)
    executable = {item.removeprefix(path + "/") for item in tree.executable(path)}
    return {"files": files, "record": record, "markdown": markdown, "executable": executable}, fields


def identity(entry):
    return (entry["repo"], entry["sha"].lower(), entry["license"],
            entry.get("license_file") or entry["license_source"])


def register_license(upstreams, entry, notices, fields=None):
    tree = upstreams.tree(entry)
    path = entry.get("path")
    source = entry.get("license_file")
    if source:
        license_text = tree.read(source)
        require(bool(license_text.strip()), f"license file is empty: {source}")
    else:
        if fields is None:
            fields, _, _, _ = read_frontmatter(decode(tree.read(f"{path}/SKILL.md")))
        require(fields.get("license") == entry["license"], f"frontmatter license does not match {entry['license']}")
        license_files = ("LICENSE", "LICENSE.md", "LICENSE.txt", "LICENCE", "LICENCE.md", "LICENCE.txt",
                         "COPYING", "COPYING.md", "COPYING.txt")
        require(not any(list(tree.entries(file)) for file in license_files),
                "license_source frontmatter cannot omit the pinned root license file")
        license_text = None
    key = identity(entry)
    if key not in notices:
        legal = {}
        for notice in ("NOTICE", "NOTICE.md", "NOTICE.txt"):
            if list(tree.entries(notice)):
                legal[notice] = tree.read(notice)
        notices[key] = (set(), license_text, legal)
    if path:
        notices[key][0].add(path)


def render_notices(notices):
    document = [b"# Third-party notices\n"]
    upstream_records = []
    for (repo, sha, license, source), (paths, license_text, legal) in sorted(notices.items()):
        record = dict(repo=repo, sha=sha, license=license, license_source=source, paths=sorted(paths))
        evidence = license_text if license_text is not None else license.encode("utf-8")
        record["license_sha256"] = hashlib.sha256(evidence).hexdigest()
        record["notice_sha256"] = {name: hashlib.sha256(content).hexdigest() for name, content in legal.items()}
        upstream_records.append(record)
        document.append(f"\n## {repo}\n\nRevision: `{sha}`  \nLicense: `{license}`\n".encode())
        if license_text is None:
            document.append(b"\nThe skill declares its license in frontmatter. No license text is supplied.\n")
        else:
            document.extend((f"\n### {source}\n\n".encode(), license_text, b"\n"))
        for notice, content in legal.items():
            document.extend((f"\n### {notice}\n\n".encode(), content, b"\n"))
    return upstream_records, b"".join(document)


def project_router(cfg, directory, diag):
    router = cfg["router"]
    path, name = router["template"], router["name"]
    text = lf(decode(read_local(plain_local(directory, path))))
    require(text.count("{{skills_index}}") == 1, "router needs exactly one {{skills_index}} placeholder")
    lines = []
    for group in cfg.get("groups", []):
        names = ", ".join(f"`{skill}`" for skill in group["skills"])
        lines.append(f"- {group['area']}: {group['hint']} — {names}")
    fields, _, _, _ = read_frontmatter(text)
    require(fields.get("name") == name, "router frontmatter name must match its directory")
    require(not (fields.keys() - SKILL_KEYS), "router has non-spec frontmatter keys")
    valid_skill(fields)
    _, _, _, offset = read_frontmatter(text)
    require("{{skills_index}}" not in "".join(text.splitlines(keepends=True)[:offset]),
            "router index placeholder must be in the body")
    header_length = sum(len(line) for line in text.splitlines(keepends=True)[:offset])
    body, rewrites = rewrite_refs(text[header_length:], rewrite_map(cfg), cfg.get("external_skills"))
    rendered = text[:header_length] + body.replace("{{skills_index}}", "\n".join(lines))
    numbers = []
    for i, line in enumerate(text.splitlines(), 1):
        numbers.extend([i] * (max(1, len(lines)) if "{{skills_index}}" in line else 1))
    scan_patterns(rendered, path, diag, portability_patterns(cfg), numbers)
    _, _, body, _ = read_frontmatter(rendered)
    return {"files": {"SKILL.md": rendered.encode()},
            "record": dict(origin="router", source_path=path, rewrites=0, stripped_blocks=0),
            "markdown": {"SKILL.md": (body, path, numbers[offset:])}}


def first_party_packages(cfg, reader, diag):
    packages = {}
    mapping = rewrite_map(cfg)
    for kind, entry in config_entries(cfg):
        if kind == "upstreams":
            continue
        skill = kind == "ads_skills"
        src = entry["source"]
        path = f"skills/{src}/SKILL.md" if skill else f"agents/{src}/skills.md"
        name = mapping["skills" if skill else "agents", src]
        with diag.collect(path):
            if skill:
                files, dropped = reader.tree(f"skills/{src}", exclude=entry.get("exclude_files", []))
            else:
                files, dropped = {"SKILL.md": reader.read(path)}, []
            package = project_first_party(files, path, name, "ads-skill" if skill else "ads-agent",
                                          mapping, cfg, diag, entry.get("description"))
            if skill:
                prefix = f"skills/{src}/"
                package["executable"] = {item.removeprefix(prefix) for item in reader.executable(prefix[:-1])}
            if dropped:
                package["record"]["dropped_files"] = dropped
            if "derived_from" in entry:
                package["record"]["derived_from"] = entry["derived_from"]
            packages[name] = package
    return packages


def check_package_links(cfg, packages, diag, extra=()):
    available = available_files(packages) | set(extra)
    for name, package in sorted(packages.items()):
        for rel, (text, source, numbers) in sorted(package["markdown"].items()):
            check_links(text, source, name, rel, available, cfg.get("allow_cross_skill_links", False), diag, numbers)


def enforce_budgets(cfg, files, preserved, diag):
    budgets = cfg.get("budgets", {})
    contents = files | preserved
    total = sum(map(len, contents.values()))
    if total > budgets.get("total_bytes", total):
        diag.error("plugin.json", 1, f"total_bytes: {total} > {budgets['total_bytes']}")
    sizes = {}
    for path, data in sorted(contents.items()):
        size = len(data)
        if size > budgets.get("per_file_bytes", size):
            diag.error(path, 1, f"per_file_bytes: {size} > {budgets['per_file_bytes']}")
        if path.startswith("skills/"):
            name = path.split("/")[1]
            sizes[name] = sizes.get(name, 0) + size
    for name, size in sorted(sizes.items()):
        limit = budgets.get("per_skill_bytes", size)
        if isinstance(limit, dict):
            limit = limit.get(name, limit.get("default", size))
        if size > limit:
            diag.error(f"skills/{name}", 1, f"per_skill_bytes: {size} > {limit}")
    if "router" in cfg and "router_bytes" in budgets:
        path = f"skills/{cfg['router']['name']}/SKILL.md"
        if path in files and len(files[path]) > budgets["router_bytes"]:
            diag.error(path, 1, f"router_bytes: {len(files[path])} > {budgets['router_bytes']}")


def output_snapshot(out, preserve):
    if not out.exists():
        require(not out.is_symlink(), "output directory may not be a symlink")
        return {}, set()
    require(out.is_dir() and not out.is_symlink(), "output must be a real directory")
    data, paths = {}, set()

    def visit(path):
        rel = safe_path(path.relative_to(out).as_posix())
        require(not path.is_symlink(), f"symlink in package: {rel}")
        paths.add(rel)
        if path.is_dir():
            for child in path.iterdir():
                visit(child)
        else:
            require(path.is_file(), f"non-regular output entry: {rel}")
            data[rel] = path.read_bytes()

    for child in out.iterdir():
        require(child.name in {*MANAGED, *preserve}, f"unmanaged output path not in preserve: {child.name}")
        visit(child)
    return data, paths


def build(cfg, config_path, reader, ads, upstreams, preserved, diag, host_skills=None):
    host_skills = host_skills or {}
    packages = first_party_packages(cfg, reader, diag)
    notices = {}
    for kind, entry in config_entries(cfg):
        if kind == "upstreams":
            path = f"{entry['repo']}@{entry['sha']}:{entry['path']}/SKILL.md"
            with diag.collect(path):
                package, fields = project_upstream(upstreams.tree(entry), entry, cfg, diag)
                packages[entry["name"]] = package
                register_license(upstreams, entry, notices, fields)
        elif "derived_from" in entry:
            with diag.collect(f"skills/{entry['source']}/SKILL.md"):
                register_license(upstreams, entry["derived_from"], notices)
    if "router" in cfg:
        with diag.collect(cfg["router"]["template"]):
            router = packages[cfg["router"]["name"]] = project_router(cfg, config_path.parent, diag)
            if host_skills:
                rendered = router["files"]["SKILL.md"] + host_router_section(host_skills)
                router["files"]["SKILL.md"] = rendered
                if len(rendered) > ROUTER_CAP:
                    diag.error(cfg["router"]["template"], 1, f"hard router cap: {len(rendered)} > {ROUTER_CAP}")
    packages.update(host_skills)
    check_package_links(cfg, packages, diag)
    upstream_records, legal = render_notices(notices)
    outputs = {"plugin.json": encoded_json(cfg["manifest"]), "THIRD_PARTY_NOTICES.md": legal}
    records = {}
    executable = set()
    for name, pkg in sorted(packages.items()):
        records[name] = indexed_record(pkg)
        for path, data in sorted(pkg["files"].items()):
            dest = f"skills/{name}/{path}"
            outputs[dest] = data
            if path in pkg.get("executable", ()):
                executable.add(dest)
    outputs["sources.json"] = encoded_json(dict(schema_version=1, ads=ads, upstreams=upstream_records, skills=records))
    enforce_budgets(cfg, outputs, preserved, diag)
    return outputs, executable


def materialize(root, outputs, executable):
    (root / "skills").mkdir()
    for rel, data in sorted(outputs.items()):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if rel in executable:
            path.chmod(0o755)


def replace_managed(out, outputs, executable):
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ads-export-", dir=out.parent) as folder:
        stage = Path(folder) / "stage"
        backup = Path(folder) / "backup"
        stage.mkdir()
        backup.mkdir()
        materialize(stage, outputs, executable)
        if not out.exists():
            stage.rename(out)
            return
        moved, installed = [], []
        try:
            for name in MANAGED:
                if (out / name).exists():
                    (out / name).rename(backup / name)
                    moved.append(name)
                (stage / name).rename(out / name)
                installed.append(name)
        except OSError:
            for name in reversed(installed):
                (out / name).rename(stage / name)
            for name in reversed(moved):
                (backup / name).rename(out / name)
            raise


def drift(out, outputs, executable, old, old_paths, preserve):
    with tempfile.TemporaryDirectory(prefix="ads-plugin-check-") as folder:
        dest = Path(folder)
        materialize(dest, outputs, executable)
        expected, paths = output_snapshot(dest, ())
        managed = {p for p in old_paths if p.split("/")[0] not in preserve}
        shared = expected.keys() & old.keys()
        changes = sorted((paths ^ managed) |
                         {p for p in shared if expected[p] != old[p] or
                          ((out / p).stat().st_mode & stat.S_IXUSR != 0) != (p in executable)} |
                         {p for p in paths & managed if (p in expected) != (p in old)})
        for path in changes:
            status = "missing" if path not in managed else "extra" if path not in paths else "changed"
            print(f"DRIFT {status} {out / path}")
        return bool(changes)


def bump(cfg, path):
    changes, heads = [], {}
    for kind, entry in config_entries(cfg):
        pin = entry if kind == "upstreams" else entry.get("derived_from")
        if pin is None:
            continue
        repo = pin["repo"]
        if repo not in heads:
            match = re.fullmatch(rb"([0-9a-fA-F]{40})\tHEAD\n?", git(None, "ls-remote", "--", repo, "HEAD"))
            require(match is not None, f"could not resolve default-branch HEAD: {repo}")
            heads[repo] = match[1].decode().lower()
        old, new = pin["sha"], heads[repo]
        changes.append((repo, old, new))
        pin["sha"] = new
    if any(old != new for _, old, new in changes):
        mode = stat.S_IMODE(path.stat().st_mode)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fd:
            candidate = Path(fd.name)
            try:
                fd.write(encoded_json(cfg))
                fd.close()
                candidate.chmod(mode)
                candidate.replace(path)
            finally:
                candidate.unlink(missing_ok=True)
    for repo, old, new in sorted(set(changes)):
        print(f"{repo} {old} → {new}")


def copy_new_object(source, target):
    if not Path(target).exists():
        shutil.copy2(source, target)


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--overlay-dir", type=Path)
    parser.add_argument("--host-skills-dir", type=Path)
    parser.add_argument("--ads-ref", default="HEAD")
    parser.add_argument("--cache", type=Path, default=Path.home() / ".cache/ads-plugin-export")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--bump-upstreams", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--report", action="store_true")
    args = parser.parse_args(argv)
    diag = Diagnostics()
    with diag.collect(args.config):
        try:
            require(not args.config.is_symlink(), "config must not be a symlink")
            config_path = args.config.resolve()
            cfg = load_config(config_path)
            if args.bump_upstreams:
                bump(cfg, config_path)
                return 0
            if args.overlay_dir:
                require(args.overlay_dir.is_dir() and not args.overlay_dir.is_symlink(), "overlay directory must be real")
                cfg = merge_overlay(cfg, args.overlay_dir)
            require(not args.out.is_symlink(), "output directory must not be a symlink")
            out = args.out.resolve()
            cache = args.cache.expanduser().resolve()
            require(out != ROOT and not ROOT.is_relative_to(out) and
                    not any(out.is_relative_to(ROOT / part) for part in ("skills", "agents", ".git")),
                    "output overlaps the toolkit source")
            require(not config_path.is_relative_to(out) and not cache.is_relative_to(out)
                    and not out.is_relative_to(cache), "output overlaps config or cache")
            host_root = host_input_root(args.host_skills_dir)
            require(host_root is None or not (host_root.is_relative_to(out) or out.is_relative_to(host_root)),
                    "output overlaps host skills")
            host_skills = load_host_skills(cfg, host_root)
            for name, package in host_skills.items():
                for rel, data in package["files"].items():
                    label = f"skills/{name}/{rel}"
                    scan_locations_and_secrets(os.fsencode(label), label, diag)
                    scan_locations_and_secrets(data, label, diag)
            if "router" in cfg:
                template = plain_local(config_path.parent, cfg["router"]["template"])
                require(not template.resolve().is_relative_to(out), "output overlaps router template")
            old, old_paths = output_snapshot(out, cfg.get("preserve", []))
            preserved = {p: b for p, b in old.items() if p.split("/")[0] in cfg.get("preserve", [])}
            ref = args.ads_ref
            worktree = ref == "WORKTREE"
            require(ref in {"HEAD", "WORKTREE"} or PIN.fullmatch(ref), "invalid --ads-ref (use HEAD, WORKTREE or a 40-hex commit)")
            commit = git(ROOT, "rev-parse", "--verify", "HEAD" if worktree else ref).decode().strip()
            require(git(ROOT, "cat-file", "-t", commit).strip() == b"commit", "--ads-ref must identify a commit")
            ads = dict(ref=ref, commit=commit + ("+worktree" if worktree else ""))
            reader = Worktree(ROOT) if worktree else GitTree(ROOT, commit)
            with contextlib.ExitStack() as stack:
                # No cache writes in report or failed exports. Publish a newly
                # populated cache only after the full package validates.
                staged = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ads-plugin-cache-")))
                outputs, executable = build(cfg, config_path, reader, ads, Upstreams(staged, cache), preserved, diag,
                                            host_skills)
                if not diag.errors:
                    if args.check:
                        result = drift(out, outputs, executable, old, old_paths, cfg.get("preserve", []))
                    elif not args.report:
                        if any(staged.iterdir()):
                            cache.mkdir(parents=True, exist_ok=True)
                            for content in staged.iterdir():
                                cached = cache / content.name
                                if not cached.exists():
                                    shutil.copytree(content, cached)
                                else:
                                    require(not cached.is_symlink() and Upstreams.origin(cached) == Upstreams.origin(content),
                                            f"cache origin mismatch: {content.name}")
                                    # Merge newly fetched Git object files without replacing
                                    # the caller's existing remote or local configuration.
                                    shutil.copytree(content / "objects", cached / "objects", dirs_exist_ok=True,
                                                    copy_function=copy_new_object)
                        replace_managed(out, outputs, executable)
                        result = False
                    else:
                        result = False
                else:
                    result = True
        except (OSError, ValueError, UnicodeError) as error:
            diag.error(args.config, 1, str(error))
            result = True
    diag.emit()
    if diag.errors:
        return 1
    return int(result)


if __name__ == "__main__":
    sys.exit(run())
