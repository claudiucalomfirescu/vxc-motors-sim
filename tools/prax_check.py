#!/usr/bin/env python3
"""Check a repository against the Prax Systems repository contract.

    python3 prax_check.py <repo> [--level bronze|silver|gold] [--record FILE] [--json]

bronze  the required files exist, are filled in, and hold what a rebuild needs
silver  bronze, plus every requirement has a test or a manual check, demo data, an offline explainer
gold    silver, plus a rebuild record (--record) in which every requirement passed

Standard library only, so it runs in any fresh clone. Exit code 0 when the repo meets the level, else 1.
"""
import argparse
import json
import re
import sys
from pathlib import Path

LEVELS = ["bronze", "silver", "gold"]
BLUEPRINT = "blueprint"  # everything a model needs to rebuild the repo, in one folder
BLUEPRINT_FILES = ["GOAL.md", "SPEC.md", "ARCHITECTURE.md", "PROMPTS.md", "ROADMAP.md", "DECISIONS.md"]
REQUIRED_FILES = ["prax.yaml", "README.md"] + [f"{BLUEPRINT}/{f}" for f in BLUEPRINT_FILES]
SILVER_PATHS = ["demo/DEMO.md", "explainers/index.html", "tests"]
MANIFEST_KEYS = ["prax", "name", "kind", "one_liner", "status", "run", "docs", "explainer"]
PLACEHOLDER = re.compile(r"<name>|<one-liner|R-001 \| The <component>")
# A requirement is a table row, heading or bullet of SPEC.md that starts with its id.
REQUIREMENT = re.compile(r"^\s*[|#*-][|#*\s`-]*(R-\d{3})\b(.*)$", re.M)
CITED = re.compile(r"(?<![A-Za-z])R-?(\d{3})(?!\d)")  # in tests: R-004 or test_R004_...
# An explainer must open offline from file://, so it may not load anything from the network.
NETWORK_LOAD = re.compile(r"<(?:script|link|img|iframe|video|audio|source)\b[^>]*\b(?:src|href)=[\"']?(?:https?:)?//"
                          r"|url\([\"']?(?:https?:)?//|@import", re.I)
TEXT_SUFFIXES = {".py", ".js", ".ts", ".go", ".rs", ".java", ".sh", ".md", ".html", ".txt", ".yaml", ".yml", ".json"}


def read(path):
    return path.read_text(encoding="utf-8", errors="ignore") if path.is_file() else ""


def requirements(repo):
    """{R-id: is it checked by hand?} from SPEC.md."""
    return {rid: "manual:" in row.lower() for rid, row in REQUIREMENT.findall(read(repo / BLUEPRINT / "SPEC.md"))}


def bronze(repo):
    for f in REQUIRED_FILES:
        text = read(repo / f)
        if not (repo / f).is_file():
            yield f"missing {f}"
        elif len(text) < 120 and f != "prax.yaml":
            yield f"{f} is nearly empty"
        elif PLACEHOLDER.search(text):
            yield f"{f} still contains template placeholders"
    for f in BLUEPRINT_FILES:
        if (repo / f).is_file():
            yield f"{f} is in the repo root; move it to {BLUEPRINT}/"

    if manifest := read(repo / "prax.yaml"):
        yield from (f"prax.yaml has no '{k}'" for k in MANIFEST_KEYS if not re.search(rf"^{k}:", manifest, re.M))
    if prompts := read(repo / BLUEPRINT / "PROMPTS.md"):
        yield from (f"PROMPTS.md has no {p}" for p in ("P-REBUILD", "P-VERIFY") if p not in prompts)
        if not re.search(r"P-0?1\b", prompts):
            yield "PROMPTS.md has no step-by-step prompts (P-01…)"
    if read(repo / BLUEPRINT / "SPEC.md") and not requirements(repo):
        yield "SPEC.md defines no requirements (R-001…)"
    if readme := read(repo / "README.md"):
        if "```" not in readme:
            yield "README.md has no quickstart commands"
        if f"{BLUEPRINT}/" not in readme:
            yield f"README.md does not point readers to {BLUEPRINT}/"


def uncovered(repo):
    """Requirements that no test cites and that are not marked manual."""
    tests = [p for p in (repo / "tests").rglob("*") if p.suffix in TEXT_SUFFIXES]
    cited = {f"R-{n}" for p in tests for n in CITED.findall(read(p))}
    return sorted(rid for rid, manual in requirements(repo).items() if not manual and rid not in cited)


def silver(repo):
    yield from (f"silver: missing {p}" for p in SILVER_PATHS if not (repo / p).exists())
    data = repo / "demo" / "data"
    if not data.is_dir() or not any(data.iterdir()):
        yield "silver: demo/data/ has no recorded demo data"
    if NETWORK_LOAD.search(read(repo / "explainers" / "index.html")):
        yield "silver: explainers/index.html loads something from the network"
    if missing := uncovered(repo):
        yield "silver: requirements with no test or manual check: " + ", ".join(missing)


def gold(repo, record):
    """The record is a rebuild's own result.json (contract K-prax-rebuild@0.1)."""
    if not record:
        yield "gold: needs --record, the result.json of a rebuild"
        return
    name = re.search(r"^name:\s*[\"']?([\w.-]+)", read(repo / "prax.yaml"), re.M)
    if not name or record.get("system") != name.group(1):
        yield f"gold: the record is for {record.get('system')}, not for this repo"
    results = record.get("requirements", {})
    unproven = sorted(r for r in requirements(repo) if results.get(r, {}).get("result") != "pass" or not results[r].get("evidence"))
    if unproven:
        yield "gold: the rebuild does not prove " + ", ".join(unproven)


def check(repo, level, record=None):
    """(problems, notes) for one repo at one level."""
    problems = list(bronze(repo))
    if level != "bronze":
        problems += silver(repo)
    if level == "gold":
        problems += gold(repo, record)
    reqs = requirements(repo)
    notes = [f"{len(reqs)} requirements in SPEC.md"]
    if level != "bronze" and reqs:
        notes.append(f"{len(reqs) - len(uncovered(repo))}/{len(reqs)} requirements covered")
    if level == "gold" and record:
        notes.append(f"rebuilt in {record.get('language')} by {record.get('model')} from commit {record.get('commit')}")
    if not re.search(r"\bK-[\w-]+@\d", read(repo / BLUEPRINT / "SPEC.md")):
        notes.append("SPEC.md names no versioned contract (K-…@n)")
    return problems, notes


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("repo", type=Path)
    ap.add_argument("--level", choices=LEVELS, default="bronze")
    ap.add_argument("--record", type=Path, help="gold: the result.json of a rebuild")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    problems, notes = check(a.repo, a.level, json.loads(a.record.read_text(encoding="utf-8")) if a.record else None)
    if a.json:
        print(json.dumps({"repo": str(a.repo), "level": a.level, "ok": not problems,
                          "problems": problems, "notes": notes}, indent=2))
    else:
        print(f"{a.repo}: {'FAIL' if problems else 'PASS'} ({a.level})")
        for p in problems:
            print(f"  ✗ {p}")
        for n in notes:
            print(f"  · {n}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
