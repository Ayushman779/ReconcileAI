"""Local authored-demo corpus integrity tests; no SDK or database is used."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from reconcile_ai.policy.catalog import DEFAULT_ROOT, PolicyCatalog, PolicyValidationError


class PolicyCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="reconcile-policy-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "policies"
        shutil.copytree(DEFAULT_ROOT, self.root)

    def manifest(self):
        return json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))

    def save_manifest(self, manifest):
        (self.root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    def change_reviewed(self, modify):
        manifest = self.manifest()
        entry = manifest["policies"][0]
        path = self.root / entry["reviewed_file"]
        document = json.loads(path.read_text(encoding="utf-8"))
        modify(document)
        path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        entry["reviewed_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.save_manifest(manifest)

    def add_second_version(self, *, start="2026-12-01", currencies=None):
        manifest = self.manifest()
        first = manifest["policies"][0]
        second = deepcopy(first)
        second["version"] = "2.0"
        second["effective_from"] = start
        second["source_file"] = "source/PAY-001-v2.md"
        second["reviewed_file"] = "reviewed/PAY-001-v2.sections.json"
        if currencies is not None:
            second["currencies"] = currencies
        source = (self.root / first["source_file"]).read_text(encoding="utf-8")
        source = source.replace("Version: 1.0", "Version: 2.0")
        source = source.replace("Effective from: 2026-11-01", f"Effective from: {start}")
        (self.root / second["source_file"]).write_text(source, encoding="utf-8")
        reviewed = json.loads((self.root / first["reviewed_file"]).read_text(encoding="utf-8"))
        reviewed["version"] = "2.0"
        (self.root / second["reviewed_file"]).write_text(json.dumps(reviewed), encoding="utf-8")
        second["source_sha256"] = hashlib.sha256((self.root / second["source_file"]).read_bytes()).hexdigest()
        second["reviewed_sha256"] = hashlib.sha256((self.root / second["reviewed_file"]).read_bytes()).hexdigest()
        manifest["policies"].append(second)
        self.save_manifest(manifest)
        return manifest

    def test_demo_corpus_contains_five_scoped_approved_policies(self):
        catalog = PolicyCatalog(self.root)
        self.assertEqual("reconcileai-demo-policies-v1", catalog.corpus_id)
        entries = catalog.validate()
        self.assertEqual({"PAY-001", "DUP-001", "OVR-001", "LATE-001", "DATA-001"},
                         {entry["policy_id"] for entry in entries})
        for entry in entries:
            self.assertEqual("AUTHOR_APPROVED_SYNTHETIC_DEMO_ONLY", self.manifest()["approval_basis"])
            self.assertEqual("APPROVED_FOR_DEMO", entry["approval_status"])
            self.assertIs(True, entry["demo_only"])
            self.assertEqual("DEMO_ONLY", entry["jurisdiction"])
            self.assertEqual(["INR"], entry["currencies"])

    def test_eligible_policies_require_exact_scope_and_effective_date(self):
        catalog = PolicyCatalog(self.root)
        eligible = catalog.eligible("2026-11-30", "DEMO_ENTITY", "DEMO_ONLY", "INR")
        self.assertEqual(5, len(eligible))
        for args in (("2026-10-31", "DEMO_ENTITY", "DEMO_ONLY", "INR"),
                     ("2026-11-30", "OTHER_ENTITY", "DEMO_ONLY", "INR"),
                     ("2026-11-30", "DEMO_ENTITY", "OTHER_JURISDICTION", "INR"),
                     ("2026-11-30", "DEMO_ENTITY", "DEMO_ONLY", "USD")):
            with self.subTest(args=args):
                self.assertEqual([], catalog.eligible(*args))
        self.assertEqual(5, len(catalog.eligible("2026-11-01", "DEMO_ENTITY", "DEMO_ONLY", "INR")))

    def test_effective_to_is_exclusive(self):
        manifest = self.manifest()
        manifest["policies"][0]["effective_to"] = "2026-11-30"
        self.save_manifest(manifest)
        catalog = PolicyCatalog(self.root)
        before = catalog.eligible("2026-11-29", "DEMO_ENTITY", "DEMO_ONLY", "INR")
        on_end = catalog.eligible("2026-11-30", "DEMO_ENTITY", "DEMO_ONLY", "INR")
        self.assertIn("PAY-001", {entry["policy_id"] for entry in before})
        self.assertNotIn("PAY-001", {entry["policy_id"] for entry in on_end})

    def test_get_section_returns_stable_reference_and_scope_provenance(self):
        section = PolicyCatalog(self.root).get_section("PAY-001", "1.0", "1")
        self.assertEqual("policy://reconcileai-demo-policies-v1/PAY-001/1.0/1", section["source_reference"])
        self.assertEqual("PAY-001", section["policy_id"])
        self.assertEqual("1.0", section["version"])
        self.assertEqual("1", section["section_id"])
        self.assertEqual("DEMO_ENTITY", section["business_entity"])
        self.assertEqual("DEMO_ONLY", section["jurisdiction"])
        self.assertEqual("2026-11-01", section["effective_from"])
        self.assertIsNone(section["effective_to"])
        self.assertEqual(64, len(section["source_sha256"]))
        self.assertEqual(64, len(section["reviewed_sha256"]))
        self.assertNotIn("page_number", section)

    def test_every_reviewed_section_has_short_source_text(self):
        catalog = PolicyCatalog(self.root)
        count = 0
        for entry in catalog.entries:
            reviewed = json.loads((self.root / entry["reviewed_file"]).read_text(encoding="utf-8"))
            source = (self.root / entry["source_file"]).read_text(encoding="utf-8")
            for item in reviewed["sections"]:
                section = catalog.get_section(entry["policy_id"], entry["version"], item["section_id"])
                self.assertGreater(len(section["text"]), 0)
                self.assertLessEqual(len(section["text"]), 700)
                self.assertIn(section["text"], source)
                count += 1
        self.assertEqual(15, count)

    def test_returned_entries_and_sections_are_deep_copies(self):
        catalog = PolicyCatalog(self.root)
        entries = catalog.entries
        entries[0]["currencies"].append("USD")
        entries[0]["title"] = "Changed by caller"
        section = catalog.get_section("PAY-001", "1.0", "1")
        section["topics"].append("CALLER_MUTATION")
        self.assertEqual(["INR"], catalog.entries[0]["currencies"])
        self.assertNotEqual("Changed by caller", catalog.entries[0]["title"])
        self.assertNotIn("CALLER_MUTATION", catalog.get_section("PAY-001", "1.0", "1")["topics"])

    def test_source_tampering_is_detected_on_later_reads(self):
        catalog = PolicyCatalog(self.root)
        source = self.root / catalog.entries[0]["source_file"]
        source.write_bytes(source.read_bytes() + b"\nChanged after initial validation.\n")
        for read in (catalog.validate, lambda: catalog.entries, lambda: catalog.get_section("PAY-001", "1.0", "1")):
            with self.subTest(read=read), self.assertRaisesRegex(PolicyValidationError, "source hash"):
                read()

    def test_reviewed_tampering_is_detected(self):
        reviewed = self.root / self.manifest()["policies"][0]["reviewed_file"]
        reviewed.write_bytes(reviewed.read_bytes() + b" ")
        with self.assertRaisesRegex(PolicyValidationError, "Reviewed policy hash"):
            PolicyCatalog(self.root)

    def test_reviewed_identity_must_match_manifest_even_after_rehash(self):
        self.change_reviewed(lambda document: document.update(version="9.0"))
        with self.assertRaisesRegex(PolicyValidationError, "identity"):
            PolicyCatalog(self.root)

    def test_reviewed_text_must_exist_in_source_even_after_rehash(self):
        def mutate(document):
            document["sections"][0]["text"] = "This sentence was not authored in the Markdown source."
        self.change_reviewed(mutate)
        with self.assertRaisesRegex(PolicyValidationError, "provenance"):
            PolicyCatalog(self.root)

    def test_sections_need_unique_identifiers(self):
        def mutate(document):
            document["sections"].append(deepcopy(document["sections"][0]))
        self.change_reviewed(mutate)
        with self.assertRaisesRegex(PolicyValidationError, "Duplicate reviewed section"):
            PolicyCatalog(self.root)

    def test_section_text_must_be_nonempty_and_bounded(self):
        original = self.manifest()
        original_reviewed = (self.root / original["policies"][0]["reviewed_file"]).read_bytes()
        for text in ("", "   ", "x" * 701):
            with self.subTest(length=len(text)):
                self.save_manifest(original)
                (self.root / original["policies"][0]["reviewed_file"]).write_bytes(original_reviewed)
                self.change_reviewed(lambda document: document["sections"][0].update(text=text))
                with self.assertRaisesRegex(PolicyValidationError, "1 to 700"):
                    PolicyCatalog(self.root)

    def test_empty_reviewed_sections_are_rejected(self):
        self.change_reviewed(lambda document: document.update(sections=[]))
        with self.assertRaises(PolicyValidationError):
            PolicyCatalog(self.root)

    def test_manifest_requires_explicit_demo_author_approval(self):
        original = self.manifest()
        changes = [("approval_status", "APPROVED"), ("demo_only", False),
                   ("demo_only", 1), ("jurisdiction", "REAL_JURISDICTION")]
        for field, value in changes:
            manifest = deepcopy(original)
            manifest["policies"][0][field] = value
            self.save_manifest(manifest)
            with self.subTest(field=field, value=value), self.assertRaises(PolicyValidationError):
                PolicyCatalog(self.root)
        manifest = deepcopy(original)
        manifest["approval_basis"] = "UNVERIFIED"
        self.save_manifest(manifest)
        with self.assertRaises(PolicyValidationError):
            PolicyCatalog(self.root)

    def test_duplicate_policy_version_and_scope_is_rejected(self):
        manifest = self.manifest()
        manifest["policies"].append(deepcopy(manifest["policies"][0]))
        self.save_manifest(manifest)
        with self.assertRaisesRegex(PolicyValidationError, "Duplicate policy"):
            PolicyCatalog(self.root)

    def test_overlapping_active_versions_are_rejected(self):
        self.add_second_version(start="2026-11-15")
        with self.assertRaisesRegex(PolicyValidationError, "Overlapping active"):
            PolicyCatalog(self.root)

    def test_adjacent_versions_have_no_overlap_at_exclusive_boundary(self):
        manifest = self.add_second_version()
        manifest["policies"][0]["effective_to"] = "2026-12-01"
        self.save_manifest(manifest)
        catalog = PolicyCatalog(self.root)
        before = catalog.eligible("2026-11-30", "DEMO_ENTITY", "DEMO_ONLY", "INR")
        after = catalog.eligible("2026-12-01", "DEMO_ENTITY", "DEMO_ONLY", "INR")
        self.assertEqual(["1.0"], [entry["version"] for entry in before if entry["policy_id"] == "PAY-001"])
        self.assertEqual(["2.0"], [entry["version"] for entry in after if entry["policy_id"] == "PAY-001"])

    def test_version_overlap_check_is_scoped_by_currency(self):
        self.add_second_version(start="2026-11-15", currencies=["USD"])
        catalog = PolicyCatalog(self.root)
        inr = catalog.eligible("2026-11-30", "DEMO_ENTITY", "DEMO_ONLY", "INR")
        usd = catalog.eligible("2026-11-30", "DEMO_ENTITY", "DEMO_ONLY", "USD")
        self.assertEqual(["1.0"], [entry["version"] for entry in inr if entry["policy_id"] == "PAY-001"])
        self.assertEqual(["2.0"], [entry["version"] for entry in usd if entry["policy_id"] == "PAY-001"])

    def test_invalid_effective_windows_are_rejected(self):
        original = self.manifest()
        for end in ("2026-11-01", "2026-10-31", "2026-02-30", "2026-1-2"):
            manifest = deepcopy(original)
            manifest["policies"][0]["effective_to"] = end
            self.save_manifest(manifest)
            with self.subTest(end=end), self.assertRaises(PolicyValidationError):
                PolicyCatalog(self.root)

    def test_invalid_snapshot_date_is_rejected(self):
        catalog = PolicyCatalog(self.root)
        for as_of in ("2026-02-30", "2026-1-2", None):
            with self.subTest(as_of=as_of), self.assertRaises(PolicyValidationError):
                catalog.eligible(as_of, "DEMO_ENTITY", "DEMO_ONLY", "INR")

    def test_paths_cannot_traverse_or_be_absolute(self):
        original = self.manifest()
        for source in ("../PAY-001.md", "source/../source/PAY-001.md", "/source/PAY-001.md",
                       "C:/source/PAY-001.md", "source\\PAY-001.md", "source//PAY-001.md"):
            manifest = deepcopy(original)
            manifest["policies"][0]["source_file"] = source
            self.save_manifest(manifest)
            with self.subTest(source=source), self.assertRaises(PolicyValidationError):
                PolicyCatalog(self.root)

    def test_symlinked_source_directory_is_rejected(self):
        original = self.root / "source"
        moved = self.root.parent / "outside-source"
        original.rename(moved)
        try:
            original.symlink_to(moved, target_is_directory=True)
        except (OSError, NotImplementedError) as error:
            moved.rename(original)
            self.skipTest(f"Local account cannot create test symlinks: {type(error).__name__}")
        with self.assertRaisesRegex(PolicyValidationError, "symlinks and junctions"):
            PolicyCatalog(self.root)

    @unittest.skipUnless(hasattr(Path, "is_junction"), "Path junction detection unavailable")
    def test_junction_detection_blocks_directory_before_read(self):
        source = self.root / "source"
        with patch.object(Path, "is_junction", autospec=True, side_effect=lambda path: path == source):
            with self.assertRaisesRegex(PolicyValidationError, "symlinks and junctions"):
                PolicyCatalog(self.root)

    @unittest.skipUnless(hasattr(Path, "is_junction"), "Path junction detection unavailable")
    def test_root_itself_cannot_be_a_junction(self):
        with patch.object(Path, "is_junction", autospec=True, side_effect=lambda path: path == self.root):
            with self.assertRaisesRegex(PolicyValidationError, "root symlinks and junctions"):
                PolicyCatalog(self.root)

    def test_missing_files_and_invalid_json_raise_validation_errors(self):
        manifest_path = self.root / "manifest.json"
        original = manifest_path.read_bytes()
        manifest_path.write_text("{bad json", encoding="utf-8")
        with self.assertRaises(PolicyValidationError):
            PolicyCatalog(self.root)
        manifest_path.write_bytes(original)
        manifest_path.unlink()
        with self.assertRaises(PolicyValidationError):
            PolicyCatalog(self.root)

    def test_duplicate_json_fields_are_rejected(self):
        path = self.root / "manifest.json"
        path.write_text('{"corpus_id":"first","corpus_id":"second"}', encoding="utf-8")
        with self.assertRaisesRegex(PolicyValidationError, "duplicate field"):
            PolicyCatalog(self.root)

    def test_unknown_section_and_unsafe_identifiers_are_rejected(self):
        catalog = PolicyCatalog(self.root)
        for args in (("PAY-001", "1.0", "999"), ("UNKNOWN", "1.0", "1"),
                     ("PAY-001", "9.0", "1"), ("../PAY-001", "1.0", "1")):
            with self.subTest(args=args), self.assertRaises(PolicyValidationError):
                catalog.get_section(*args)


if __name__ == "__main__":
    unittest.main()
