#!/usr/bin/env python3
"""Offline checks for this Obsidian vault; never imports or runs bundled plugins.

Python 3.10+, dependencies in tools/requirements.txt, Node.js for `node --check`.
This checks document structure and known numbering, not game mechanics, the
meaning of instructions, full CSS/Obsidian compatibility, or plugin security.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import unquote

from markdown_it import MarkdownIt
from PIL import Image
import pymupdf
import tinycss2
import yaml

MD = MarkdownIt("commonmark").enable("table")
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".cache"}
WIKI = re.compile(r"(!?)\[\[([^\[\]\n]+)\]\]")


class UniqueLoader(yaml.SafeLoader):
    """Safe YAML loading, rejecting duplicate keys instead of overwriting them."""


def unique_mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ValueError(f"duplicate YAML key: {key}")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def frontmatter(text):
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise ValueError("unclosed YAML frontmatter")
    data = yaml.load("".join(lines[1:end]), Loader=UniqueLoader)
    if not isinstance(data, dict):
        raise ValueError("frontmatter must be a mapping")
    for field in ("tags", "aliases"):
        value = data.get(field, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"{field} must be a list of strings")
    if "pdf_reviewed" in data:
        date.fromisoformat(str(data["pdf_reviewed"]))
    return data, "".join(lines[end + 1:])


def cells(line):
    """Split a GFM table row, including correct odd/even backslash escaping."""
    result, part, slashes = [], [], 0
    for char in line.strip():
        if char == "|" and slashes % 2 == 0:
            result.append("".join(part).strip())
            part = []
        else:
            part.append(char)
        slashes = slashes + 1 if char == "\\" else 0
    result.append("".join(part).strip())
    if line.strip().startswith("|"):
        result.pop(0)
    if line.strip().endswith("|") and len(result) > 1 and result[-1] == "":
        result.pop()
    return result


def plain(children, include_code=False):
    return "".join(
        token.content if token.type == "text" or (include_code and token.type == "code_inline")
        else "\n" if token.type in {"softbreak", "hardbreak"}
        else " " if token.type == "code_inline" else ""
        for token in children or []
    )


def heading_text(inline):
    text = plain(inline.children, include_code=True)
    return WIKI.sub(lambda m: m[2].replace("\\|", "|").split("|")[-1], text).strip()


def normalize(text):
    return " ".join(html.unescape(unquote(text)).split()).casefold()


def slug(text):
    return re.sub(r"[^\w\- ]", "", text.casefold()).strip().replace(" ", "-")


def section(text, prefix):
    lines = text.splitlines()
    for start, line in enumerate(lines):
        match = re.match(r"^(#{1,6}) (.+)", line)
        if match and match[2].startswith(prefix):
            level = len(match[1])
            end = next((i for i in range(start + 1, len(lines))
                        if (m := re.match(r"^(#{1,6}) ", lines[i])) and len(m[1]) <= level), len(lines))
            return "\n".join(lines[start + 1:end])
    raise ValueError(f"missing section: {prefix}")


def step_numbers(text, checklist):
    pattern = r"^\s*- \[[ xX]\] \*\*(\d+)\." if checklist else r"^(\d+)\. "
    return [int(value) for value in re.findall(pattern, text, re.M)]


# These assertions detect accidental renumbering, not semantic changes.
# Each item: file, heading prefix, number of steps, checkbox list.
SEQUENCES = [
    ("UNIT 1 MCR.md", "📋 Чек-лист №1:", 14, True),
    ("UNIT 1 MCR.md", "🚀 Чек-лист №2:", 8, True),
    ("UNIT 1 MCR.md", "⚙️ Чек-лист №3:", 10, True),
    ("UNIT 1 MCR.md", "🛑 Плановый останов", 11, True),
    ("UNIT 2 MCR.md", "📋 Предпусковая подготовка", 15, True),
    ("UNIT 2 MCR.md", "🚀 Пуск реактора", 18, True),
    ("UNIT 2 MCR.md", "⚙️ Разгон и синхронизация", 10, True),
    ("UNIT 2 MCR.md", "🛑 Плановый останов", 13, True),
    ("UNIT 2 TCR.md", "📋 Официальный чек-лист", 20, True),
    ("UNIT 2 CMCR.md", "📋 Официальный чек-лист", 12, True),
    ("UNIT 2 EDG.md", "📋 Перед местным пуском", 2, True),
    ("UNIT 2 EDG.md", "⚙️ Местный пуск", 5, False),  # Editorial division of prose.
    ("UNIT 2 EDG.md", "⛽ Заправка", 5, False),
    ("UNIT 2 Refueling Guide.md", "📝 Пошаговый чек-лист", 32, True),
    ("Malfunctions & Leaks.md", "Заявка на обычный ремонт", 3, False),
    ("Malfunctions & Leaks.md", "Проверка насоса рециркуляции", 3, False),
    ("Malfunctions & Leaks.md", "Unit 1 — паровой расход ниже", 4, False),
    ("Malfunctions & Leaks.md", "Unit 1 — паровой расход выше", 3, False),
    ("Malfunctions & Leaks.md", "Проверка конденсатных насосов", 4, False),
    ("Malfunctions & Leaks.md", "Вариант A", 3, False),
    ("Malfunctions & Leaks.md", "Вариант B", 3, False),
    ("Malfunctions & Leaks.md", "Сравнение SJAE", 5, False),
    ("Malfunctions & Leaks.md", "Замена мембраны", 10, False),
    ("Malfunctions & Leaks.md", "Временный переход AUX/MAIN", 6, False),
    ("Malfunctions & Leaks.md", "Ремонт после аварийных действий", 4, False),
    ("Malfunctions & Leaks.md", "Замена фильтра", 8, False),
]
QR = [
    ("UNIT 2 TCR.md", "📖 Справочник оператора:", r"^### .*\(Пункт (\d+)\)", [4, 5, 6, 8, 9, 13, 16, 19]),
    ("UNIT 2 CMCR.md", "📖 Quick Reference", r"^### Шаг (\d+)", [2, 3, 7, 9, 11, 12]),
    ("UNIT 2 Refueling Guide.md", "📖 Quick Reference", r"^\| \*\*(\d+)\*\* \|", [5, 7, 11, 15, 16, 17, 20, 23]),
]


def json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def css_errors(nodes):
    for node in nodes:
        if node.type == "error":
            yield f"line {node.source_line}:{node.source_column}: {node.message}"
        for name in ("content", "arguments", "prelude"):
            value = getattr(node, name, None)
            if isinstance(value, list):
                yield from css_errors(value)


class VaultCheck:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.errors, self.warnings = [], []
        self.counts = Counter()
        self.notes, self.tokens, self.headings, self.json_data = {}, {}, {}, {}
        self.aliases, self.index = defaultdict(set), defaultdict(set)
        self.graph, self.embeds = defaultdict(set), defaultdict(set)
        self.used_images = set()
        self.files = []
        for folder, dirs, names in os.walk(self.root, followlinks=False):
            dirs[:] = sorted(name for name in dirs if name not in SKIP_DIRS)
            for name in sorted(names):
                path = Path(folder) / name
                if not path.resolve().is_relative_to(self.root):
                    self.issue(path, "symlink outside vault")
                elif path.is_file():
                    self.files.append(path)
        self.files.sort()
        self.pdf_pages = {}
        self.details = {}
        for path in self.files:
            self.index[path.name].add(path)
            if path.suffix == ".md":
                self.index[path.stem].add(path)

    def name(self, path):
        return path.relative_to(self.root).as_posix()

    def issue(self, path, message):
        self.errors.append(f"{self.name(path)}: {message}")

    def documents(self):
        for path in self.files:
            if not path.resolve().is_relative_to(self.root):
                self.issue(path, "symlink outside vault")
                continue
            try:
                if path.suffix == ".pdf":
                    with pymupdf.open(path) as doc:
                        if doc.needs_pass:
                            raise ValueError("PDF requires a password")
                        for page in doc:
                            page.get_text()
                        self.pdf_pages[path] = doc.page_count
                        self.counts["pdf_files"] += 1
                        self.counts["pdf_pages"] += doc.page_count
                elif path.suffix == ".md":
                    text = path.read_text(encoding="utf-8")
                    meta, body = frontmatter(text)
                    self.counts["markdown_files"] += 1
                    if meta is not None:
                        self.counts["yaml_blocks"] += 1
                        for alias in meta.get("aliases", []):
                            self.aliases[alias].add(path)
                    self.notes[path] = body
                    self.tokens[path] = MD.parse(body)
                    names, slugs, occurrences = set(), set(), Counter()
                    for i, token in enumerate(self.tokens[path][:-1]):
                        if token.type == "heading_open":
                            heading = heading_text(self.tokens[path][i + 1])
                            names.add(normalize(heading))
                            base = slug(heading)
                            slugs.add(base if not occurrences[base] else f"{base}-{occurrences[base]}")
                            occurrences[base] += 1
                    self.headings[path] = names | slugs
                elif path.suffix == ".json" and ".obsidian" in path.parts:
                    self.json_data[path] = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=json_pairs,
                                                      parse_constant=lambda v: (_ for _ in ()).throw(ValueError(v)))
                    self.counts["obsidian_json"] += 1
                elif path.suffix == ".png":
                    with Image.open(path) as image:
                        image.verify()
                    with Image.open(path) as image:
                        image.load()
                    self.counts["png_files"] += 1
                elif path.suffix == ".css" and ".obsidian" in path.parts:
                    errors = list(css_errors(tinycss2.parse_stylesheet(path.read_text(encoding="utf-8"))))
                    for error in errors:
                        self.issue(path, error)
                    self.counts["css_files"] += 1
            except Exception as exc:
                self.issue(path, f"{type(exc).__name__}: {exc}")

    def resolve(self, source, target, wiki=False):
        target = html.unescape(unquote(target))
        if not target:
            return source
        # Obsidian root-relative names, source-relative Markdown paths, then
        # unique vault-wide basenames/aliases. Do not silently accept ambiguity.
        relative = Path(target.lstrip("/"))
        candidates = [self.root / relative] if target.startswith("/") else [source.parent / relative, self.root / relative]
        if wiki and not relative.suffix:
            candidates = [p.with_suffix(".md") for p in candidates] + candidates
        for candidate in candidates:
            candidate = candidate.resolve()
            if not candidate.is_relative_to(self.root):
                raise ValueError(f"link escapes vault: {target}")
            if candidate.exists():
                return candidate
        if wiki and "/" not in target:
            matches = self.index.get(target, set()) | self.aliases.get(target, set())
            if len(matches) == 1:
                return next(iter(matches))
            if matches:
                raise ValueError(f"ambiguous wiki target: {target}")
        raise ValueError(f"missing link target: {target}")

    def link(self, source, raw, wiki=False, embed=False):
        if re.match(r"^[a-zA-Z][\w+.-]*:", raw) or raw.startswith("//"):
            self.counts["external_links_unchecked"] += 1
            return
        try:
            target, _, fragment = raw.partition("#")
            path = self.resolve(source, target.split("?", 1)[0], wiki)
            self.counts["internal_links"] += 1
            self.counts["wiki_links" if wiki else "markdown_links"] += 1
            if embed:
                self.counts["embeds"] += 1
                if path.suffix == ".png":
                    self.used_images.add(path)
                elif path.suffix == ".md":
                    self.embeds[source].add(path)
            if path.suffix == ".md":
                self.graph[source].add(path)
            if fragment:
                if path.suffix == ".pdf":
                    page = re.fullmatch(r"page=(\d+)", fragment)
                    if not page or not 1 <= int(page[1]) <= self.pdf_pages.get(path, 0):
                        raise ValueError(f"invalid physical PDF page: {raw}")
                    self.counts["pdf_page_links"] += 1
                elif path.suffix == ".md":
                    value = normalize(fragment)
                    if fragment.startswith("^"):
                        found = re.search(r"\^" + re.escape(fragment[1:]) + r"\s*$", self.notes.get(path, ""), re.M)
                    else:
                        found = value in self.headings.get(path, set())
                    if not found:
                        raise ValueError(f"missing heading/block: {raw}")
                    self.counts["heading_links"] += 1
                else:
                    raise ValueError(f"unsupported local fragment: {raw}")
        except ValueError as exc:
            self.issue(source, str(exc))

    def markdown(self):
        for path, tokens in self.tokens.items():
            lines = self.notes[path].splitlines()
            for token in tokens:
                if token.type == "table_open":
                    self.counts["tables"] += 1
                    start, end = token.map
                    expected = len(cells(lines[start]))
                    for index in range(start, end):
                        if len(cells(lines[index])) != expected:
                            self.issue(path, f"ragged table, body line {index + 1}")
                if token.type != "inline":
                    continue
                for match in WIKI.finditer(plain(token.children)):
                    self.link(path, match[2].replace("\\|", "|").split("|", 1)[0], wiki=True, embed=bool(match[1]))
                for child in token.children or []:
                    if child.type == "link_open":
                        self.link(path, child.attrGet("href") or "")
                    elif child.type == "image":
                        self.link(path, child.attrGet("src") or "", embed=True)
        for name, prefix, count, checkboxes in SEQUENCES:
            path = self.root / name
            if path not in self.notes:
                continue
            try:
                actual = step_numbers(section(self.notes[path], prefix), checkboxes)
                if actual != list(range(1, count + 1)):
                    raise ValueError(f"numbering {prefix}: expected 1–{count}, found {actual}")
                self.counts["numbered_sequences"] += 1
                self.counts["numbered_steps"] += count
            except ValueError as exc:
                self.issue(path, str(exc))
        for name, prefix, pattern, expected in QR:
            path = self.root / name
            if path in self.notes:
                try:
                    actual = list(map(int, re.findall(pattern, section(self.notes[path], prefix), re.M)))
                    if actual != expected:
                        raise ValueError(f"Quick Reference: expected {expected}, found {actual}")
                    self.counts["quick_reference_groups"] += len(expected)
                except ValueError as exc:
                    self.issue(path, str(exc))

    def configuration(self):
        node = shutil.which("node")
        for path in self.files:
            if path.suffix == ".js" and ".obsidian" in path.parts:
                if not node:
                    self.issue(path, "Node.js unavailable; syntax NOT checked")
                    continue
                result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=60)
                if result.returncode:
                    self.issue(path, f"node --check failed: {result.stderr[:500]}")
                self.counts["javascript_files"] += 1
        config = self.root / ".obsidian"
        plugins = self.json_data.get(config / "community-plugins.json", [])
        if not isinstance(plugins, list) or not all(isinstance(p, str) for p in plugins):
            self.issue(config / "community-plugins.json", "expected a list of plugin IDs")
            plugins = []
        for plugin in plugins:
            folder = config / "plugins" / plugin
            manifest = self.json_data.get(folder / "manifest.json", {})
            if manifest.get("id") != plugin or not (folder / "main.js").is_file():
                self.issue(folder, "enabled plugin has no matching manifest/main.js")
        appearance = self.json_data.get(config / "appearance.json", {})
        theme = appearance.get("cssTheme")
        if theme and not (config / "themes" / theme / "theme.css").is_file():
            self.issue(config / "appearance.json", "selected theme is missing")
        git_data = self.json_data.get(config / "plugins/obsidian-git/data.json", {})
        if any(git_data.get(k) for k in ("autoSaveInterval", "autoPushInterval", "autoPullInterval", "autoPullOnBoot")):
            self.warnings.append("Obsidian Git has automatic operations configured; plugins were NOT run")
        if (config / "workspace.json").exists():
            self.warnings.append("workspace.json is present; check whether personal workspace history should be shared")

    def inventories(self):
        images, hashes = [], defaultdict(list)
        for path in self.files:
            if path.suffix == ".png":
                images.append(path)
                hashes[hashlib.sha256(path.read_bytes()).hexdigest()].append(self.name(path))
        self.details["unused_png"] = [self.name(p) for p in images if p not in self.used_images]
        self.details["duplicate_png"] = [group for group in hashes.values() if len(group) > 1]
        if self.details["unused_png"]:
            self.warnings.append(f"{len(self.details['unused_png'])} PNG files are not embedded; nothing deleted")
        if self.details["duplicate_png"]:
            self.warnings.append(f"{len(self.details['duplicate_png'])} byte-identical PNG pairs/groups; nothing deleted")
        start = self.root / "Главная.md"
        if start in self.notes:
            seen, pending = set(), [start]
            while pending:
                path = pending.pop()
                if path not in seen:
                    seen.add(path)
                    pending.extend(self.graph[path])
            missing = sorted(self.name(p) for p in self.notes if p not in seen)
            self.details["unreachable_notes"] = missing
            if missing:
                self.warnings.append(f"notes unreachable from Главная: {missing}")
        active, done = set(), set()

        def visit(path):
            if path in active:
                self.issue(path, "cyclic Markdown embed")
                return
            if path in done:
                return
            active.add(path)
            for other in self.embeds.get(path, set()):
                visit(other)
            active.remove(path)
            done.add(path)

        for path in self.notes:
            visit(path)

    def baseline(self, ref):
        args = ["git", "-C", str(self.root)]
        commit = subprocess.run(args + ["rev-parse", "--verify", "--end-of-options", ref + "^{commit}"],
                                capture_output=True, text=True, check=True).stdout.strip()
        names = subprocess.run(args + ["ls-tree", "-r", "--name-only", "-z", commit, "--", "_PDF", "_resourses", ".obsidian"],
                               capture_output=True, check=True).stdout.decode().split("\0")
        for name in filter(None, names):
            old = subprocess.run(args + ["show", f"{commit}:{name}"], capture_output=True, check=True).stdout
            path = self.root / name
            if not path.is_file() or path.read_bytes() != old:
                self.issue(path, f"protected original differs from baseline {commit[:12]}")
            else:
                self.counts["unchanged_protected_files"] += 1
        self.details["baseline_commit"] = commit

    def run(self, baseline=None):
        self.documents()
        self.markdown()
        self.configuration()
        self.inventories()
        if baseline:
            self.baseline(baseline)
        return {"status": "FAIL" if self.errors else "PASS", "counts": dict(sorted(self.counts.items())),
                "errors": self.errors, "warnings": self.warnings, "details": self.details}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--baseline", help="also verify original PDF/PNG/.obsidian bytes against this local Git commit")
    parser.add_argument("--json", type=Path, help="write the report outside the vault or to an ignored file")
    args = parser.parse_args()
    if not args.root.is_dir():
        parser.error("--root must be an existing vault directory")
    try:
        result = VaultCheck(args.root).run(args.baseline)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    output = json.dumps(result, ensure_ascii=False, indent=2)
    print(output)
    if args.json:
        args.json.write_text(output + "\n", encoding="utf-8")
    return int(bool(result["errors"]))


if __name__ == "__main__":
    sys.exit(main())
