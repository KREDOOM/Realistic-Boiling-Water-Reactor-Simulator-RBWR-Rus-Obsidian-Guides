"""Regression tests for the validator, using disposable synthetic vaults."""

from pathlib import Path
import tempfile
import unittest

from PIL import Image
import pymupdf

from check_vault import VaultCheck, cells, frontmatter, section, step_numbers


class ParsingTests(unittest.TestCase):
    def test_frontmatter(self):
        meta, body = frontmatter("---\ntags: [rbwr]\npdf_reviewed: 2026-11-19\n---\n# Title\n")
        self.assertEqual(meta["tags"], ["rbwr"])
        self.assertEqual(body, "# Title\n")

    def test_duplicate_yaml_key(self):
        with self.assertRaises(ValueError):
            frontmatter("---\ntags: []\ntags: []\n---\n")

    def test_unclosed_yaml(self):
        with self.assertRaises(ValueError):
            frontmatter("---\ntags: []\n")

    def test_invalid_metadata(self):
        for data in ("tags: rbwr", "pdf_reviewed: invalid", "[not, a, mapping]"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                frontmatter(f"---\n{data}\n---\n")

    def test_escaped_table_pipe(self):
        self.assertEqual(cells(r"| [[Note\|Label]] | x |"), [r"[[Note\|Label]]", "x"])
        self.assertEqual(cells(r"| a\\|b |"), [r"a\\", "b"])

    def test_section_includes_subsections(self):
        text = "## Checklist\n### Phase 1\n- [ ] **1.** A\n### Phase 2\n- [ ] **2.** B\n## Other\n"
        self.assertEqual(step_numbers(section(text, "Checklist"), True), [1, 2])

    def test_skipped_step_not_normalized(self):
        self.assertEqual(step_numbers("1. first\n3. third\n", False), [1, 3])


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def check(self):
        return VaultCheck(self.root).run()

    def test_valid_wiki_heading_and_alias(self):
        self.write("Главная.md", "# Main\n[[Note#Part|Read]] [[Alias]]\n")
        self.write("Note.md", "---\naliases: [Alias]\n---\n# Note\n## Part\n")
        result = self.check()
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["details"]["unreachable_notes"], [])

    def test_markdown_url_and_heading_decoding(self):
        self.write("Main.md", "[Read](A%20B.md#some-heading)\n")
        self.write("A B.md", "# Some Heading\n")
        self.assertEqual(self.check()["errors"], [])

    def test_code_examples_are_not_links(self):
        self.write("Main.md", "`[[Missing]]`\n\n```md\n[[Also missing]]\n```\n")
        result = self.check()
        self.assertEqual(result["errors"], [])
        self.assertNotIn("internal_links", result["counts"])

    def test_missing_file_and_heading(self):
        self.write("Main.md", "[[Missing]] [[Main#Missing heading]]\n")
        self.assertEqual(len(self.check()["errors"]), 2)

    def test_source_relative_wiki(self):
        self.write("Folder/Main.md", "[[Sibling]]\n")
        self.write("Folder/Sibling.md", "# Sibling\n")
        self.assertEqual(self.check()["errors"], [])

    def test_ambiguous_wiki(self):
        self.write("Main.md", "[[Note]]\n")
        self.write("A/Note.md", "# A\n")
        self.write("B/Note.md", "# B\n")
        self.assertIn("ambiguous", self.check()["errors"][0])

    def test_path_traversal_rejected(self):
        self.write("Main.md", "[[../../outside]]\n")
        self.assertIn("escapes vault", self.check()["errors"][0])

    def test_pdf_ranges(self):
        with pymupdf.open() as doc:
            doc.new_page()
            doc.save(self.root / "Source.pdf")
        self.write("Main.md", "[[Source.pdf#page=1]] [[Source.pdf#page=2]] [[Source.pdf#page=0]]\n")
        result = self.check()
        self.assertEqual(len(result["errors"]), 2)
        self.assertEqual(result["counts"]["pdf_page_links"], 1)

    def test_escaped_table_link(self):
        self.write("Main.md", "| Link | Value |\n| --- | --- |\n| [[Note\\|Label]] | OK |\n")
        self.write("Note.md", "# Note\n")
        self.assertEqual(self.check()["errors"], [])

    def test_ragged_table(self):
        self.write("Main.md", "| A | B |\n| --- | --- |\n| 1 | 2 | 3 |\n")
        self.assertIn("ragged table", self.check()["errors"][0])

    def test_cyclic_embed(self):
        self.write("A.md", "![[B]]\n")
        self.write("B.md", "![[A]]\n")
        self.assertTrue(any("cyclic" in error for error in self.check()["errors"]))

    def test_corrupt_png(self):
        (self.root / "bad.png").write_bytes(b"not a PNG")
        self.assertEqual(self.check()["status"], "FAIL")

    def test_duplicate_unused_png_are_advisory(self):
        Image.new("RGB", (2, 2), "blue").save(self.root / "one.png")
        (self.root / "two.png").write_bytes((self.root / "one.png").read_bytes())
        result = self.check()
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(len(result["details"]["unused_png"]), 2)
        self.assertEqual(len(result["details"]["duplicate_png"]), 1)

    def test_duplicate_json_key_and_nan(self):
        for data in ('{"x": 1, "x": 2}', '{"x": NaN}'):
            self.write(".obsidian/app.json", data)
            with self.subTest(data=data):
                self.assertEqual(self.check()["status"], "FAIL")

    def test_missing_enabled_plugin(self):
        self.write(".obsidian/community-plugins.json", '["missing"]')
        self.assertEqual(self.check()["status"], "FAIL")

    def test_external_link_is_not_fetched(self):
        self.write("Main.md", "[External](https://example.invalid/test)\n")
        result = self.check()
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["counts"]["external_links_unchecked"], 1)

    def test_known_checklist_gap(self):
        self.write("UNIT 2 CMCR.md", "## 📋 Официальный чек-лист\n- [ ] **1.** A\n- [ ] **3.** B\n")
        self.assertTrue(any("numbering" in error for error in self.check()["errors"]))

    def test_css_parse_error(self):
        self.write(".obsidian/test.css", "a { color: 'unterminated\n }")
        self.assertEqual(self.check()["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()
