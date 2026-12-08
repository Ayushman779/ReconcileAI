"""Validated synthetic demo policy corpus; no SDK, database, or model dependency.

Hashes detect drift against this local manifest, not independent author identity.
Approval here means approval of authored synthetic demonstration content only.
"""
from copy import deepcopy
from datetime import date
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re


DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "policies"
APPROVAL_BASIS = "AUTHOR_APPROVED_SYNTHETIC_DEMO_ONLY"
APPROVAL_STATUS = "APPROVED_FOR_DEMO"
MANIFEST_FIELDS = {"corpus_id", "approval_basis", "policies"}
ENTRY_FIELDS = {
    "policy_id", "version", "title", "source_file", "reviewed_file",
    "source_sha256", "reviewed_sha256", "business_entity", "jurisdiction",
    "currencies", "effective_from", "effective_to", "approval_status",
    "demo_only", "topics",
}
REVIEWED_FIELDS = {"policy_id", "version", "title", "sections"}
SECTION_FIELDS = {"section_id", "heading", "text"}
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
HASH = re.compile(r"[0-9a-f]{64}\Z")


class PolicyValidationError(ValueError):
    """The local policy corpus cannot be trusted for this demonstration."""


def _object(value, fields, label):
    if not isinstance(value, dict) or set(value) != fields:
        raise PolicyValidationError(f"{label}: invalid or missing fields")
    return value


def _text(value, label, *, limit=200):
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > limit or not value.isprintable():
        raise PolicyValidationError(f"{label}: expected nonempty trimmed text")
    return value


def _identifier(value, label):
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value):
        raise PolicyValidationError(f"{label}: invalid identifier")
    return value


def _date(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise PolicyValidationError(f"{label}: expected YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise PolicyValidationError(f"{label}: invalid calendar date") from error


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PolicyValidationError("JSON contains duplicate field names")
        result[key] = value
    return result


def _json(content, label):
    try:
        return json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, ValueError) as error:
        if isinstance(error, PolicyValidationError):
            raise
        raise PolicyValidationError(f"{label}: invalid UTF-8 JSON") from error


class PolicyCatalog:
    def __init__(self, root: Path = DEFAULT_ROOT):
        try:
            supplied_root = Path(root)
            if (supplied_root.is_symlink()
                    or (hasattr(supplied_root, "is_junction") and supplied_root.is_junction())):
                raise PolicyValidationError("Policy root symlinks and junctions are not allowed")
            self.root = supplied_root.resolve(strict=True)
            if not self.root.is_dir():
                raise PolicyValidationError("Policy root must be a directory")
        except (OSError, RuntimeError) as error:
            raise PolicyValidationError("Policy root is unavailable") from error
        self._corpus_id = None
        self._sections = {}
        self.validate()

    @property
    def corpus_id(self):
        self.validate()
        return self._corpus_id

    @property
    def entries(self):
        return self.validate()

    def _path(self, relative, *, area=None):
        if (not isinstance(relative, str) or not relative or relative != relative.strip()
                or not relative.isprintable() or "\\" in relative or ":" in relative):
            raise PolicyValidationError("Policy paths must be relative POSIX paths")
        posix, windows = PurePosixPath(relative), PureWindowsPath(relative)
        parts = relative.split("/")
        if posix.is_absolute() or windows.is_absolute() or any(part in {"", ".", ".."} for part in parts):
            raise PolicyValidationError("Policy path traversal is not allowed")
        if area is not None and (len(parts) != 2 or parts[0] != area):
            raise PolicyValidationError(f"Policy file must be directly under {area}")
        candidate = self.root
        try:
            for part in parts:
                candidate = candidate / part
                if candidate.is_symlink() or (hasattr(candidate, "is_junction") and candidate.is_junction()):
                    raise PolicyValidationError("Policy symlinks and junctions are not allowed")
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(self.root) or not resolved.is_file():
                raise PolicyValidationError("Policy path must remain inside the policy root")
            return resolved
        except (OSError, RuntimeError) as error:
            raise PolicyValidationError("Policy file is unavailable") from error

    def _read(self, relative, *, area=None):
        try:
            path = self._path(relative, area=area)
            if path.stat().st_size > 1_000_000:
                raise PolicyValidationError("Policy file exceeds the demo size limit")
            return path.read_bytes()
        except OSError as error:
            raise PolicyValidationError("Policy file could not be read") from error

    def _entry(self, entry):
        _object(entry, ENTRY_FIELDS, "Policy entry")
        for field in ("policy_id", "version"):
            _identifier(entry[field], field)
        for field in ("title", "business_entity", "jurisdiction"):
            _text(entry[field], field)
        if entry["approval_status"] != APPROVAL_STATUS or entry["demo_only"] is not True:
            raise PolicyValidationError("Only explicitly approved synthetic demo policies are allowed")
        if entry["jurisdiction"] != "DEMO_ONLY":
            raise PolicyValidationError("Synthetic demo policies require DEMO_ONLY jurisdiction")
        for field in ("source_sha256", "reviewed_sha256"):
            if not isinstance(entry[field], str) or not HASH.fullmatch(entry[field]):
                raise PolicyValidationError(f"{field}: expected lowercase SHA-256")
        currencies = entry["currencies"]
        if (not isinstance(currencies, list) or not currencies
                or not all(isinstance(c, str) and re.fullmatch(r"[A-Z]{3}", c) for c in currencies)
                or len(set(currencies)) != len(currencies)):
            raise PolicyValidationError("Policy currencies must be unique three-letter codes")
        topics = entry["topics"]
        if (not isinstance(topics, list) or not topics
                or not all(isinstance(t, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", t) for t in topics)
                or len(set(topics)) != len(topics)):
            raise PolicyValidationError("Policy topics must be unique uppercase labels")
        start = _date(entry["effective_from"], "effective_from")
        end = None if entry["effective_to"] is None else _date(entry["effective_to"], "effective_to")
        if end is not None and end <= start:
            raise PolicyValidationError("Policy effective_to must be after effective_from (exclusive)")
        return start, end

    def validate(self):
        """Re-read and validate every file; return independent manifest entry copies."""
        manifest = _object(_json(self._read("manifest.json"), "Policy manifest"), MANIFEST_FIELDS, "Policy manifest")
        corpus_id = _identifier(manifest["corpus_id"], "corpus_id")
        if manifest["approval_basis"] != APPROVAL_BASIS:
            raise PolicyValidationError("Manifest approval must explicitly describe synthetic demo authorship")
        entries = manifest["policies"]
        if not isinstance(entries, list) or not entries:
            raise PolicyValidationError("Policy manifest must contain policies")
        identities = set()
        windows = {}
        for entry in entries:
            start, end = self._entry(entry)
            identity = (entry["policy_id"], entry["version"], entry["business_entity"], entry["jurisdiction"])
            if identity in identities:
                raise PolicyValidationError("Duplicate policy version and scope")
            identities.add(identity)
            for currency in entry["currencies"]:
                scope = (entry["policy_id"], entry["business_entity"], entry["jurisdiction"], currency)
                for prior_start, prior_end in windows.get(scope, []):
                    if (prior_end is None or start < prior_end) and (end is None or prior_start < end):
                        raise PolicyValidationError("Overlapping active policy versions for the same scope and currency")
                windows.setdefault(scope, []).append((start, end))
        sections = {}
        for entry in entries:
            source = self._read(entry["source_file"], area="source")
            reviewed = self._read(entry["reviewed_file"], area="reviewed")
            if hashlib.sha256(source).hexdigest() != entry["source_sha256"]:
                raise PolicyValidationError("Policy source hash mismatch")
            if hashlib.sha256(reviewed).hexdigest() != entry["reviewed_sha256"]:
                raise PolicyValidationError("Reviewed policy hash mismatch")
            try:
                markdown = source.decode("utf-8")
            except UnicodeError as error:
                raise PolicyValidationError("Policy source must be UTF-8") from error
            document = _object(_json(reviewed, "Reviewed policy"), REVIEWED_FIELDS, "Reviewed policy")
            if any(document[field] != entry[field] for field in ("policy_id", "version", "title")):
                raise PolicyValidationError("Reviewed policy identity does not match manifest")
            if not isinstance(document["sections"], list) or not document["sections"]:
                raise PolicyValidationError("Reviewed policy requires sections")
            seen = set()
            for section in document["sections"]:
                _object(section, SECTION_FIELDS, "Policy section")
                section_id = _identifier(section["section_id"], "section_id")
                if section_id in seen:
                    raise PolicyValidationError("Duplicate reviewed section ID")
                seen.add(section_id)
                _text(section["heading"], "Section heading")
                text = section["text"]
                if not isinstance(text, str) or not text.strip() or len(text) > 700 or "\x00" in text:
                    raise PolicyValidationError("Policy section text must contain 1 to 700 characters")
                if text not in markdown or section["heading"] not in markdown:
                    raise PolicyValidationError("Reviewed section provenance does not match source Markdown")
                reference = f"policy://{corpus_id}/{entry['policy_id']}/{entry['version']}/{section_id}"
                result = {**entry, **section, "source_reference": reference,
                          "corpus_id": corpus_id, "approval_basis": manifest["approval_basis"]}
                key = (entry["policy_id"], entry["version"], section_id)
                if key in sections and sections[key] != result:
                    raise PolicyValidationError("Section identity is ambiguous across policy scopes")
                sections[key] = result
        self._corpus_id, self._sections = corpus_id, sections
        return deepcopy(entries)

    def get_section(self, policy_id, version, section_id):
        self.validate()
        key = tuple(_identifier(value, label) for value, label in
                    ((policy_id, "policy_id"), (version, "version"), (section_id, "section_id")))
        if key not in self._sections:
            raise PolicyValidationError("Unknown policy version or reviewed section")
        return deepcopy(self._sections[key])

    def eligible(self, as_of_date: str, business_entity: str, jurisdiction: str, currency: str):
        as_of = _date(as_of_date, "as_of_date")
        for value, label in ((business_entity, "business_entity"), (jurisdiction, "jurisdiction"), (currency, "currency")):
            _text(value, label)
        return [entry for entry in self.validate()
                if entry["business_entity"] == business_entity and entry["jurisdiction"] == jurisdiction
                and currency in entry["currencies"] and _date(entry["effective_from"], "effective_from") <= as_of
                and (entry["effective_to"] is None or as_of < _date(entry["effective_to"], "effective_to"))]

    def eligible_sections(self, as_of_date, business_entity, jurisdiction, currency):
        eligible = {(entry["policy_id"], entry["version"]) for entry in
                    self.eligible(as_of_date, business_entity, jurisdiction, currency)}
        fields = (
            "policy_id", "version", "section_id", "title", "heading", "text",
            "source_reference", "source_sha256", "reviewed_sha256", "effective_from", "effective_to",
        )
        return [{field: section[field] for field in fields} | {"scope_currency": currency}
                for key, section in self._sections.items() if key[:2] in eligible]
