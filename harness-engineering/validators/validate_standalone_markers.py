#!/usr/bin/env python3
"""Check standalone sources using the plugin export projection rules."""

import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "framework/operations/scripts"))
import export_plugin as exporter


def validate(root, cfg, diag):
    # For an independently opted-in source, keep the example's target set as-is.
    # Such a source is checked, but is not automatically a target for rewrites.
    reader = exporter.Worktree(root)
    packages = exporter.first_party_packages(cfg, reader, diag)
    mapping = exporter.rewrite_map(cfg)
    for category, filename in (("skills", "SKILL.md"), ("agents", "skills.md")):
        for path in sorted((root / category).glob(f"*/{filename}")):
            source = path.relative_to(root).as_posix()
            name = path.parent.name
            if (category, name) in mapping:
                continue
            with diag.collect(source):
                text = exporter.lf(exporter.decode(exporter.read_local(path)))
                if category == "skills":
                    header = text.split("\n---", 1)[0] if text.startswith("---\n") else ""
                    if not re.search(r"^standalone:", header, re.M):
                        continue
                    fields, _, _, _ = exporter.read_frontmatter(text)
                    if fields.get("standalone") is not True:
                        continue
                    files, _ = reader.tree(f"skills/{name}")
                    output_name, origin = name, "ads-skill"
                else:
                    if not text.startswith(exporter.STANDALONE + "\n"):
                        continue
                    files = {"SKILL.md": reader.read(source)}
                    output_name, origin = f"role-{name}", "ads-agent"
                package = exporter.project_first_party(files, source, output_name, origin, mapping,
                                                       cfg, diag, f"Specialist guidance for {name}.")
                if output_name in packages:
                    diag.error(source, 1, f"conflicting standalone output name: {output_name}")
                else:
                    packages[output_name] = package
    exporter.check_package_links(cfg, packages, diag)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--config", type=Path, default=ROOT / "framework/operations/plugin-export/example.export.json")
    args = parser.parse_args(argv)
    diag = exporter.Diagnostics()
    with diag.collect(args.config):
        try:
            validate(args.root, exporter.load_config(args.config), diag)
        except (OSError, ValueError) as error:
            diag.error(args.config, 1, str(error))
    diag.emit()
    if diag.errors:
        return 1
    print("Standalone marker validation passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
