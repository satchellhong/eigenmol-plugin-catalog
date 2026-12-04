#!/usr/bin/env python3
"""Validate, build and verify the EigenMol plugin catalog.

    python3 tools/catalog.py validate          check every file in plugins/
    python3 tools/catalog.py build             write index.json from plugins/
    python3 tools/catalog.py build --check     fail if index.json is out of date
    python3 tools/catalog.py verify [ID ...]   download listed packages and
                                               compare them with their entries
    python3 tools/catalog.py verify --changed REF
                                               download only the releases a
                                               change adds or edits against REF
    python3 tools/catalog.py record ID VERSION --validator PATH \
            --eigenmol-commit SHA --signed-off-by NAME [--package FILE]
                                               run EigenMol's validator on a
                                               listed release and write its
                                               conformance record
                                               (conformance/<id>/<version>.json)
                                               to commit with the pull request
    python3 tools/catalog.py availability [--all] [--limit N] [--week W]
                                               ask each plugin's newest package
                                               address whether it still answers
                                               (HEAD, or a 1-byte ranged GET where
                                               HEAD is refused; nothing else is
                                               downloaded or checked). Beyond
                                               --limit, weekly runs rotate
                                               through every listing

Standard library only, so it runs the same on a contributor's laptop and in
CI without installing anything.

`verify` downloads a package and reads it as a ZIP. It never extracts a file
to disk and never runs anything from it: it reads `plugin.json` out of the
archive, compares the plugin id and version with the entry, and compares the
SHA-256 of the bytes with the one the entry lists.

The rules here are the rules EigenMol applies when it reads the catalog
(`rust/src/plugin/catalog.rs` in EigenMol). An entry this script accepts is an
entry EigenMol lists; one it refuses, EigenMol would skip with a reason.
"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import io
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGINS = ROOT / "plugins"
INDEX = ROOT / "index.json"
CONFORMANCE = ROOT / "conformance"
RECORD_FORMAT = "eigenmol-plugin-conformance-record"
RECORD_SCHEMA = 1
COMMIT = re.compile(r"^[0-9a-f]{7,40}$")

CATALOG_FORMAT = "eigenmol-plugin-catalog"
ENTRY_FORMAT = "eigenmol-plugin-catalog-entry"
SCHEMA_VERSION = 1
CATALOG_NAME = "EigenMol plugin catalog"
CATALOG_HOMEPAGE = "https://github.com/satchellhong/eigenmol-plugin-catalog"

CATEGORIES = {
    "docking",
    "energy",
    "structure-prediction",
    "analysis",
    "preparation",
    "utility",
    "example",
}
STATUSES = {"active", "deprecated"}
PLATFORM = re.compile(r"^(macos|windows|linux)(-(arm64|x86_64))?$")
VERSION = re.compile(r"^\d+\.\d+\.\d+([-+][0-9A-Za-z.\-+]*)?$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SPEC = re.compile(r"^\d+\.\d+$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_ID_LENGTH = 128
# What `verify` will download: a plugin package is its own code; an engine or
# an environment is built by the plugin's setup.
MAX_PACKAGE_BYTES = 256 * 1024 * 1024
MANIFEST_SEARCH_DEPTH = 3

ENTRY_FIELDS = {
    "format": True,
    "schema_version": True,
    "id": True,
    "name": True,
    "summary": True,
    "description": False,
    "publisher": True,
    "category": True,
    "license": True,
    "homepage": False,
    "source_repository": True,
    "status": False,
    "network": True,
    "releases": True,
}
RELEASE_FIELDS = {
    "version": True,
    "url": True,
    "sha256": True,
    "size": False,
    "platforms": True,
    "plugin_spec": True,
    "published": True,
}


def id_is_well_formed(value: str) -> bool:
    """The manifest's id rule, exactly."""
    if not value or len(value) > MAX_ID_LENGTH or "." not in value:
        return False
    if value.startswith(".") or value.endswith(".") or ".." in value:
        return False
    return all(c.islower() and c.isascii() or c.isdigit() or c in ".-_" for c in value)


def is_https(value: str) -> bool:
    parsed = urllib.parse.urlparse(value)
    return parsed.scheme == "https" and bool(parsed.netloc)


def package_url_problem(url: str) -> str | None:
    """A release must name the package itself, never a repository page."""
    if not is_https(url):
        return "url is not an https:// address"
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    if host in ("github.com", "www.github.com"):
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) != 6 or parts[2:4] != ["releases", "download"]:
            return (
                "a github.com url has to be a release asset: "
                "https://github.com/OWNER/REPO/releases/download/TAG/FILE.zip"
            )
    if not parsed.path.lower().endswith(".zip"):
        return "url does not name a .zip package"
    if parsed.query or parsed.fragment:
        return "url carries a query or a fragment; list a plain, permanent address"
    return None


def check_entry(entry: object, filename: str | None = None) -> list[str]:
    """Every reason this entry would not be listed. Empty when it is valid."""
    problems: list[str] = []
    if not isinstance(entry, dict):
        return ["the file is not a JSON object"]

    for field, required in ENTRY_FIELDS.items():
        if required and field not in entry:
            problems.append(f"`{field}` is missing")
    for field in entry:
        if field not in ENTRY_FIELDS:
            problems.append(f"`{field}` is not a field of a catalog entry")

    if entry.get("format") not in (None, ENTRY_FORMAT):
        problems.append(f"`format` has to be `{ENTRY_FORMAT}`")
    if "schema_version" in entry and entry.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"`schema_version` has to be {SCHEMA_VERSION}")

    plugin_id = entry.get("id")
    if not isinstance(plugin_id, str) or not id_is_well_formed(plugin_id):
        problems.append(
            "`id` is not a plugin id: lowercase letters, digits, `.`, `-`, `_`, with at "
            "least one dot, as the plugin's manifest writes it"
        )
    elif filename is not None and filename != f"{plugin_id}.json":
        problems.append(f"the file has to be called {plugin_id}.json")

    for field, limit in (("name", 80), ("summary", 200), ("description", 4000)):
        value = entry.get(field)
        if field in entry and (not isinstance(value, str) or not value.strip()):
            problems.append(f"`{field}` has to be non-empty text")
        elif isinstance(value, str) and len(value) > limit:
            problems.append(f"`{field}` is longer than {limit} characters")

    publisher = entry.get("publisher")
    if "publisher" in entry:
        if not isinstance(publisher, dict) or not str(publisher.get("name", "")).strip():
            problems.append("`publisher.name` is missing")
        else:
            extra = set(publisher) - {"name", "url"}
            if extra:
                problems.append(f"`publisher` has unknown fields: {sorted(extra)}")
            if "url" in publisher and not is_https(str(publisher["url"])):
                problems.append("`publisher.url` is not an https:// address")

    if "category" in entry and entry.get("category") not in CATEGORIES:
        problems.append(f"`category` has to be one of {sorted(CATEGORIES)}")
    if "status" in entry and entry.get("status") not in STATUSES:
        problems.append(f"`status` has to be one of {sorted(STATUSES)}")
    if "license" in entry and (
        not isinstance(entry.get("license"), str) or not entry["license"].strip()
    ):
        problems.append("`license` has to name the plugin's licence (an SPDX id, or `proprietary`)")

    for field in ("homepage", "source_repository"):
        if field in entry and not is_https(str(entry.get(field))):
            problems.append(f"`{field}` is not an https:// address")

    network = entry.get("network")
    if "network" in entry:
        if not isinstance(network, dict):
            problems.append("`network` has to be an object")
        else:
            for key in ("setup", "runs"):
                if not isinstance(network.get(key), bool):
                    problems.append(f"`network.{key}` has to be true or false")
            extra = set(network) - {"setup", "runs", "note"}
            if extra:
                problems.append(f"`network` has unknown fields: {sorted(extra)}")
            if network.get("runs") is True and not str(network.get("note", "")).strip():
                problems.append(
                    "`network.note` has to say what a run sends and where, when "
                    "`network.runs` is true"
                )

    releases = entry.get("releases")
    if "releases" in entry:
        if not isinstance(releases, list) or not releases:
            problems.append("`releases` has to list at least one version")
        else:
            seen: set[str] = set()
            for index, release in enumerate(releases):
                label = f"releases[{index}]"
                if not isinstance(release, dict):
                    problems.append(f"{label} is not an object")
                    continue
                version = release.get("version")
                if isinstance(version, str):
                    label = f"version {version}"
                    if version in seen:
                        problems.append(f"{label} is listed twice")
                    seen.add(version)
                problems.extend(f"{label}: {p}" for p in check_release(release))
    return problems


def check_release(release: dict) -> list[str]:
    problems: list[str] = []
    for field, required in RELEASE_FIELDS.items():
        if required and field not in release:
            problems.append(f"`{field}` is missing")
    for field in release:
        if field not in RELEASE_FIELDS:
            problems.append(f"`{field}` is not a field of a release")
    version = release.get("version")
    if "version" in release and (not isinstance(version, str) or not VERSION.match(version)):
        problems.append("`version` is not three numbers (1.2.0), as the manifest writes it")
    url = release.get("url")
    if "url" in release:
        problem = package_url_problem(url) if isinstance(url, str) else "url is not text"
        if problem:
            problems.append(problem)
    sha = release.get("sha256")
    if "sha256" in release and (not isinstance(sha, str) or not SHA256.match(sha)):
        problems.append("`sha256` is not 64 lowercase hexadecimal characters")
    size = release.get("size")
    if "size" in release and (not isinstance(size, int) or size <= 0):
        problems.append("`size` has to be the package's size in bytes")
    platforms = release.get("platforms")
    if "platforms" in release:
        if not isinstance(platforms, list) or not all(
            isinstance(p, str) and PLATFORM.match(p) for p in platforms
        ):
            problems.append(
                "`platforms` has to list names like macos-arm64, windows-x86_64 or linux "
                "(an empty list means any platform)"
            )
    spec = release.get("plugin_spec")
    if "plugin_spec" in release and (not isinstance(spec, str) or not SPEC.match(spec)):
        problems.append("`plugin_spec` is the specification version, e.g. 1.2")
    published = release.get("published")
    if "published" in release and (not isinstance(published, str) or not DATE.match(published)):
        problems.append("`published` is a date, YYYY-MM-DD")
    return problems


def load_entries() -> tuple[list[dict], list[str]]:
    entries: list[dict] = []
    problems: list[str] = []
    ids: dict[str, str] = {}
    for path in sorted(PLUGINS.glob("*.json")):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            problems.append(f"plugins/{path.name}: not readable JSON ({error})")
            continue
        found = check_entry(entry, path.name)
        problems.extend(f"plugins/{path.name}: {p}" for p in found)
        plugin_id = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(plugin_id, str):
            if plugin_id in ids:
                problems.append(
                    f"plugins/{path.name}: the id {plugin_id} is already listed by "
                    f"plugins/{ids[plugin_id]}"
                )
            ids[plugin_id] = path.name
        if not found:
            entries.append(entry)
    for path in sorted(PLUGINS.iterdir()) if PLUGINS.exists() else []:
        if path.name in ("README.md", ".gitkeep") or path.suffix == ".json":
            continue
        problems.append(f"plugins/{path.name}: only one <plugin id>.json per plugin belongs here")
    return entries, problems


def build_index(entries: list[dict]) -> str:
    listed = []
    for entry in sorted(entries, key=lambda item: item["id"]):
        item = {key: value for key, value in entry.items() if key not in ("format", "schema_version")}
        item.setdefault("status", "active")
        listed.append(item)
    document = {
        "format": CATALOG_FORMAT,
        "schema_version": SCHEMA_VERSION,
        "name": CATALOG_NAME,
        "homepage": CATALOG_HOMEPAGE,
        "plugins": listed,
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------------------
# Verifying packages against entries
# ---------------------------------------------------------------------------


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "eigenmol-plugin-catalog-verify"})
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - https only
        announced = response.headers.get("Content-Length")
        if announced and int(announced) > MAX_PACKAGE_BYTES:
            raise ValueError(f"the package is larger than {MAX_PACKAGE_BYTES} bytes")
        body = response.read(MAX_PACKAGE_BYTES + 1)
    if len(body) > MAX_PACKAGE_BYTES:
        raise ValueError(f"the package is larger than {MAX_PACKAGE_BYTES} bytes")
    return body


def manifest_in(archive: bytes) -> dict:
    """The one plugin.json in a package, read without extracting anything."""
    return json.loads(manifest_bytes_in(archive).decode("utf-8"))


def manifest_bytes_in(archive: bytes) -> bytes:
    """The bytes of the one plugin.json in a package, read without extracting."""
    with zipfile.ZipFile(io.BytesIO(archive)) as package:
        candidates = []
        for info in package.infolist():
            name = info.filename
            parts = [part for part in name.split("/") if part]
            if name.startswith("/") or ".." in parts:
                raise ValueError(f"the package has an entry that escapes it: {name}")
            if parts and parts[-1] == "plugin.json" and len(parts) <= MANIFEST_SEARCH_DEPTH:
                candidates.append(info)
        if not candidates:
            raise ValueError("the package holds no plugin.json")
        shallowest = min(len(c.filename.strip("/").split("/")) for c in candidates)
        top = [c for c in candidates if len(c.filename.strip("/").split("/")) == shallowest]
        if len(top) > 1:
            raise ValueError("the package holds several plugins; list one package per plugin")
        if top[0].file_size > 1024 * 1024:
            raise ValueError("plugin.json is larger than 1 MB")
        return package.read(top[0])


def verify_release(
    entry: dict, release: dict, fetch=download, validator=None, record=None
) -> list[str]:
    """Download one release and compare it with the entry. Runs nothing from it.

    The configuration admission is judged by EigenMol's validator when one is
    available, otherwise by the release's committed conformance record; with
    neither, the release is **not checked**, which is reported as such and is
    never a pass (see `conformance_problems`). `record` overrides the file
    under conformance/ (tests)."""
    label = f"{entry['id']} {release['version']}"
    try:
        body = fetch(release["url"])
    except Exception as error:  # noqa: BLE001 - every failure is a sentence
        return [f"{label}: the package could not be downloaded ({error})"]
    problems = []
    digest = hashlib.sha256(body).hexdigest()
    if digest != release["sha256"]:
        problems.append(f"{label}: the package's SHA-256 is {digest}, the entry lists {release['sha256']}")
    if "size" in release and release["size"] != len(body):
        problems.append(f"{label}: the package is {len(body)} bytes, the entry lists {release['size']}")
    try:
        manifest_bytes = manifest_bytes_in(body)
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (ValueError, zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError) as error:
        return problems + [f"{label}: {error}"]
    if manifest.get("id") != entry["id"]:
        problems.append(f"{label}: the package is the plugin {manifest.get('id')!r}, not {entry['id']}")
    if manifest.get("version") != release["version"]:
        problems.append(
            f"{label}: the package is version {manifest.get('version')!r}, not {release['version']}"
        )
    declared = manifest.get("platforms") or []
    listed = release.get("platforms") or []
    if declared and listed and not set(listed) <= set(declared) | {p.split("-")[0] for p in declared}:
        problems.append(
            f"{label}: the entry lists platforms {listed}, the manifest declares {declared}"
        )
    spec = str(manifest.get("spec_version", ""))
    if spec and release.get("plugin_spec") and spec != release["plugin_spec"]:
        problems.append(
            f"{label}: the entry lists plugin_spec {release['plugin_spec']}, the manifest declares {spec}"
        )
    problems.extend(
        conformance_problems(
            label, entry, release, manifest, hashlib.sha256(manifest_bytes).hexdigest(),
            validator=validator, record=record,
        )
    )
    return problems


# ---------------------------------------------------------------------------
# Configuration admission (EigenMol Plugin Specification 1.4)
# ---------------------------------------------------------------------------

def find_validator() -> str | None:
    """EigenMol's own declaration check (`eigenmol-plugin-check`), when present."""
    configured = os.environ.get("EIGENMOL_PLUGIN_CHECK", "").strip()
    if configured:
        return configured if os.path.isfile(configured) else None
    return shutil.which("eigenmol-plugin-check")


def declares_settings(manifest: dict) -> bool:
    """Whether any action declares engine settings (`parameters`)."""
    return any(
        isinstance(action, dict) and action.get("parameters")
        for action in manifest.get("actions") or []
    )


def configuration_problems(label: str, manifest: dict, validator=None) -> list[str]:
    """Admits a release's configuration declaration, with EigenMol's own validator.

    The catalog does not re-implement the validator: it runs
    `eigenmol-plugin-check --manifest-only --json` on the manifest it read from
    the package, so a listing is judged by exactly the rules EigenMol applies
    when it discovers the plugin. Admission requires a **valid** manifest, and,
    when any action declares engine settings, a **1.4 compliant** declaration
    (every setting described: kind, semantic type, meaning, default source or
    automatic behaviour, every choice explained, every preset sourced). A
    release with no engine settings may be a legacy (spec ≤ 1.3) manifest.
    Successful execution is not enough: a user has to be able to understand
    every value the plugin asks for.
    """
    report, problems = run_validator(label, manifest, validator)
    if report is None:
        return problems
    return admission_problems(label, manifest, report)


# The sentence that starts every "not checked" problem, so a caller can tell
# an unchecked release from a refused one.
NOT_CHECKED = "configuration NOT checked"


def run_validator(label: str, manifest: dict, validator) -> tuple[dict | None, list[str]]:
    """EigenMol's validator's JSON report on a manifest, or why there is none."""
    validator = validator if validator is not None else find_validator()
    if not validator:
        return None, [
            f"{label}: {NOT_CHECKED}: EigenMol's validator (eigenmol-plugin-check) was not "
            "found and the release has no conformance record; a maintainer runs "
            "`tools/catalog.py record` (docs/MAINTAINING.md) and commits the record"
        ]
    with tempfile.TemporaryDirectory(prefix="catalog-manifest-") as folder:
        path = Path(folder) / "plugin.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        try:
            finished = subprocess.run(
                [validator, str(path), "--manifest-only", "--json"],
                capture_output=True, text=True, timeout=120, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return None, [f"{label}: EigenMol's validator could not run ({error})"]
    try:
        report = json.loads(finished.stdout)
    except ValueError:
        return None, [
            f"{label}: EigenMol's validator did not answer in JSON: {finished.stderr.strip()[-300:]}"
        ]
    if not isinstance(report, dict):
        return None, [f"{label}: EigenMol's validator did not answer with a report"]
    return report, []


def admission_problems(label: str, manifest: dict, report: dict) -> list[str]:
    """The admission rule over a validator report."""
    if not report.get("valid"):
        fatal = [p for p in report.get("problems", []) if p.get("fatal")]
        listed = "; ".join(f"{p.get('field')}: {p.get('message')}" for p in fatal[:5])
        return [f"{label}: the manifest is not usable in EigenMol ({listed})"]
    configuration = report.get("configuration") or {}
    level = configuration.get("level", "")
    if declares_settings(manifest) and level != "compliant":
        gaps = configuration.get("gaps") or []
        listed = "; ".join(f"{g.get('field')}: {g.get('message')}" for g in gaps[:5])
        more = f" and {len(gaps) - 5} more" if len(gaps) > 5 else ""
        return [
            f"{label}: its engine settings are a {level or 'unknown'} declaration; a listed plugin "
            f"that declares settings must be specification 1.4 compliant ({listed}{more})"
        ]
    return []


# ---------------------------------------------------------------------------
# Conformance records: a maintainer's validator run, committed with the PR
# ---------------------------------------------------------------------------
#
# The public runner has no EigenMol validator. A release is admitted there only
# by a conformance record a maintainer produced with EigenMol's own validator
# (`tools/catalog.py record`, built by tools/build_validator.sh from a stated
# EigenMol commit) and committed with the pull request. CI checks that the
# record is about exactly this package (its SHA-256) and this manifest (the
# SHA-256 of the plugin.json inside it) and that it admits it. Without the
# validator and without a record the release is NOT checked, and that is a
# failure, never a pass.


def record_path(plugin_id: str, version: str, root: Path = ROOT) -> Path:
    return root / "conformance" / plugin_id / f"{version}.json"


def load_record(plugin_id: str, version: str, root: Path = ROOT) -> dict | None:
    path = record_path(plugin_id, version, root)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        return {"_unreadable": str(error)}


def record_shape_problems(record: object) -> list[str]:
    """What a record must state, whatever it is about."""
    if not isinstance(record, dict):
        return ["the record is not a JSON object"]
    if "_unreadable" in record:
        return [f"the record is not readable JSON ({record['_unreadable']})"]
    problems = []
    if record.get("format") != RECORD_FORMAT or record.get("schema_version") != RECORD_SCHEMA:
        problems.append(f"the record is not a {RECORD_FORMAT} schema {RECORD_SCHEMA} document")
    for field in ("plugin_id", "version", "checked_at", "signed_off_by"):
        if not isinstance(record.get(field), str) or not record[field].strip():
            problems.append(f"the record has no `{field}`")
    for field in ("package_sha256", "manifest_sha256"):
        if not isinstance(record.get(field), str) or not SHA256.match(record[field]):
            problems.append(f"the record's `{field}` is not a SHA-256")
    validator = record.get("validator")
    if not isinstance(validator, dict):
        problems.append("the record does not say which validator ran (`validator`)")
    else:
        if validator.get("name") != "eigenmol-plugin-check":
            problems.append("the record's validator is not eigenmol-plugin-check")
        if not isinstance(validator.get("binary_sha256"), str) or not SHA256.match(
            validator["binary_sha256"]
        ):
            problems.append("the record's `validator.binary_sha256` is not a SHA-256")
        if not isinstance(validator.get("eigenmol_commit"), str) or not COMMIT.match(
            validator["eigenmol_commit"]
        ):
            problems.append("the record's `validator.eigenmol_commit` is not a git commit")
    if not isinstance(record.get("report"), dict):
        problems.append("the record carries no validator `report`")
    return problems


def record_problems(
    label: str, entry: dict, release: dict, manifest: dict, manifest_digest: str, record: dict
) -> list[str]:
    """Whether a record admits exactly this package and this manifest."""
    shape = record_shape_problems(record)
    if shape:
        return [f"{label}: conformance record: {p}" for p in shape]
    problems = []
    if record["plugin_id"] != entry["id"] or record["version"] != release["version"]:
        problems.append(
            f"{label}: the conformance record is about {record['plugin_id']} {record['version']}"
        )
    if record["package_sha256"] != release["sha256"]:
        problems.append(
            f"{label}: the conformance record was made for the package {record['package_sha256']}, "
            f"the entry lists {release['sha256']}"
        )
    if record["manifest_sha256"] != manifest_digest:
        problems.append(
            f"{label}: the conformance record was made for another plugin.json "
            f"({record['manifest_sha256']}; this package's is {manifest_digest})"
        )
    if problems:
        return problems
    # The rule is applied again to the stored report, so a record that says
    # "refused" or hides a gap does not admit.
    return admission_problems(label, manifest, record["report"])


def conformance_problems(
    label: str,
    entry: dict,
    release: dict,
    manifest: dict,
    manifest_digest: str,
    validator=None,
    record=None,
) -> list[str]:
    """Admission by the validator when present, else by the committed record."""
    if record is None:
        record = load_record(entry["id"], release["version"])
    validator = validator if validator is not None else find_validator()
    if validator:
        problems = configuration_problems(label, manifest, validator=validator)
        if record is not None:
            # A record committed beside the release must agree with what the
            # validator says now about these bytes.
            problems.extend(record_problems(label, entry, release, manifest, manifest_digest, record))
        return problems
    if record is not None:
        return record_problems(label, entry, release, manifest, manifest_digest, record)
    return run_validator(label, manifest, "")[1]


def validator_identity(path: str) -> dict:
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return {"name": "eigenmol-plugin-check", "binary_sha256": digest}


def write_record(
    entry: dict,
    release: dict,
    body: bytes,
    validator: str,
    eigenmol_commit: str,
    signed_off_by: str,
    root: Path = ROOT,
    now: str | None = None,
) -> tuple[Path | None, list[str]]:
    """Runs the validator on one release and writes its conformance record.

    Writes nothing when the package is not the listed one, the validator
    cannot run, or the release is not admitted: a record exists only for a
    release the validator admitted."""
    label = f"{entry['id']} {release['version']}"
    if not COMMIT.match(eigenmol_commit or ""):
        return None, [f"{label}: --eigenmol-commit is not a git commit ({eigenmol_commit!r})"]
    if not (signed_off_by or "").strip():
        return None, [f"{label}: --signed-off-by names nobody"]
    digest = hashlib.sha256(body).hexdigest()
    if digest != release["sha256"]:
        return None, [f"{label}: the package's SHA-256 is {digest}, the entry lists {release['sha256']}"]
    try:
        manifest_bytes = manifest_bytes_in(body)
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (ValueError, zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError) as error:
        return None, [f"{label}: {error}"]
    if manifest.get("id") != entry["id"] or manifest.get("version") != release["version"]:
        return None, [f"{label}: the package is {manifest.get('id')!r} {manifest.get('version')!r}"]
    report, problems = run_validator(label, manifest, validator)
    if report is None:
        return None, problems
    refused = admission_problems(label, manifest, report)
    if refused:
        return None, refused
    import datetime

    record = {
        "format": RECORD_FORMAT,
        "schema_version": RECORD_SCHEMA,
        "plugin_id": entry["id"],
        "version": release["version"],
        "package_sha256": digest,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "validator": {
            **validator_identity(validator),
            "eigenmol_commit": eigenmol_commit,
            "reported": report.get("validator") or "not reported by this validator",
        },
        "result": {
            "valid": bool(report.get("valid")),
            "level": (report.get("configuration") or {}).get("level", ""),
            "admitted": True,
        },
        "report": report,
        "checked_at": now
        or datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "signed_off_by": signed_off_by.strip(),
    }
    path = record_path(entry["id"], release["version"], root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    return path, []


def orphan_record_problems(entries: list[dict], root: Path = ROOT) -> list[str]:
    """A record for a release the catalog does not list is a mistake."""
    listed = {(e["id"], r["version"]) for e in entries for r in e["releases"]}
    problems = []
    folder = root / "conformance"
    for path in sorted(folder.glob("*/*.json")) if folder.exists() else []:
        key = (path.parent.name, path.stem)
        relative = path.relative_to(root)
        if key not in listed:
            problems.append(f"{relative}: a conformance record for a release the catalog does not list")
            continue
        record = load_record(*key, root=root)
        for problem in record_shape_problems(record):
            problems.append(f"{relative}: {problem}")
    return problems


# ---------------------------------------------------------------------------
# What a change touches
# ---------------------------------------------------------------------------

# A release field whose change means the package has to be downloaded again.
PACKAGE_FIELDS = ("version", "url", "sha256", "size", "platforms", "plugin_spec")


def entry_at(ref: str, plugin_id: str, root: Path = ROOT) -> dict | None:
    """The entry as it is at a git ref, or None when it did not exist there."""
    result = subprocess.run(
        ["git", "show", f"{ref}:plugins/{plugin_id}.json"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        entry = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return entry if isinstance(entry, dict) else None


def changed_releases(entry: dict, before: dict | None) -> list[dict]:
    """The releases of `entry` that are new or whose package fields changed.

    A release that only moved, or whose `published` date or the entry's prose
    changed, names the same bytes and is not downloaded again. A catalog of
    hundreds of plugins is verified at the cost of what a pull request
    changes, not at the cost of everything listed.
    """
    old = {}
    for release in (before or {}).get("releases", []) or []:
        if isinstance(release, dict) and isinstance(release.get("version"), str):
            old[release["version"]] = release
    out = []
    for release in entry["releases"]:
        previous = old.get(release["version"])
        if previous is None or any(previous.get(f) != release.get(f) for f in PACKAGE_FIELDS):
            out.append(release)
    # A changed id is a different entry: everything is new.
    if before is not None and before.get("id") != entry.get("id"):
        return list(entry["releases"])
    return out


def changed_ids(ref: str, root: Path = ROOT) -> list[str]:
    """Plugin ids whose entry files differ from `ref`: added, modified, or the
    new name of a renamed file. A deleted entry names nothing to download."""
    result = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=AMR", f"{ref}...HEAD", "--", "plugins/"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"git diff against {ref} failed")
    ids = []
    for line in result.stdout.splitlines():
        name = line.strip().removeprefix("plugins/")
        if name.endswith(".json") and "/" not in name:
            ids.append(name[: -len(".json")])
    return ids


# The answers to a HEAD request that mean "this server does not do HEAD here",
# not "the file is gone". GitHub's release CDN and some object stores answer
# HEAD with 403 or 405; a ranged GET of one byte asks the same question.
HEAD_NOT_SUPPORTED = {403, 405, 501}

# Availability limits: a weekly report, not a crawl. One request per listed
# address (two when HEAD is refused), each with its own timeout, and a cap on
# how many addresses one run asks about.
AVAILABILITY_TIMEOUT = 15
AVAILABILITY_LIMIT = 300


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follows at most five redirects, and only to HTTPS addresses."""

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802 - urllib API
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.HTTPError(
                newurl, code, f"redirect to a non-HTTPS address ({newurl})", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HttpsOnlyRedirects())


def head_status(url: str, opener=None, timeout: float = AVAILABILITY_TIMEOUT) -> tuple[int, str]:
    """The HTTP status `url` answers with, and how it was asked (`HEAD`, or
    `GET bytes=0-0` when the server refuses HEAD). Redirects are followed, at
    most five and only to HTTPS.

    Availability only: this says the address still answers, not that the bytes
    still match — integrity is the SHA-256 and manifest check `verify` and the
    application make on a download. A ranged GET **reads** at most one byte
    and closes the connection; a server that ignores `Range` may still send
    more before the close, so the bytes on the wire are not promised to be one.
    """
    opener = opener or _OPENER.open

    def ask(method: str, headers: dict) -> int:
        request = urllib.request.Request(
            url,
            method=method,
            headers={"User-Agent": "eigenmol-plugin-catalog-availability", **headers},
        )
        try:
            with opener(request, timeout=timeout) as response:  # noqa: S310 - https only
                if method == "GET":
                    response.read(1)
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

    status = ask("HEAD", {})
    if status in HEAD_NOT_SUPPORTED:
        return ask("GET", {"Range": "bytes=0-0"}), "GET bytes=0-0"
    return status, "HEAD"


def week_number(now: float | None = None) -> int:
    """Whole weeks since 1970-01-01 (UTC). The schedule runs weekly, so
    consecutive runs see consecutive numbers."""
    import time

    return int((time.time() if now is None else now) // (7 * 24 * 3600))


def _rotation_key(entry_id: str, version: str, cycle: int) -> str:
    return hashlib.sha256(f"{cycle}:{entry_id}:{version}".encode()).hexdigest()


def availability_targets(
    entries: list[dict],
    every_release: bool = False,
    limit: int = AVAILABILITY_LIMIT,
    week: int | None = None,
) -> tuple[list[tuple[dict, dict]], dict]:
    """The (entry, release) pairs one availability run asks about, and how
    they were chosen.

    By default only each plugin's newest listed release: that is the one the
    application offers first, and older releases were verified when they were
    added. `every_release` asks about all of them.

    **Rotation.** With more addresses than `limit`, a run asks one batch, and
    consecutive weekly runs walk the batches, so every address is asked once
    every `batches` weeks — a catalog of 1,000 listings and a limit of 300 is
    covered in four weeks rather than the same 300 every week. The order is a
    SHA-256 of `cycle:id:version`, so it is reproducible from the week number
    alone, needs no state between runs, and is reshuffled each cycle: a
    listing added or removed shifts a batch boundary by one place for the rest
    of that cycle at most, and nothing stays at a boundary cycle after cycle.
    `week=None` uses the current UTC week.
    """
    pairs = []
    for entry in entries:
        releases = entry["releases"] if every_release else entry["releases"][:1]
        pairs.extend((entry, release) for release in releases)
    total = len(pairs)
    limit = max(1, limit)
    batches = max(1, -(-total // limit))
    week = week_number() if week is None else week
    cycle, batch = divmod(week, batches)
    pairs.sort(key=lambda pair: _rotation_key(pair[0]["id"], pair[1]["version"], cycle))
    chosen = pairs[batch * limit : (batch + 1) * limit]
    return chosen, {
        "total": total,
        "batches": batches,
        "batch": batch,
        "cycle": cycle,
        "week": week,
        "left_out": total - len(chosen),
    }


AVAILABILITY_BUDGET = 900  # seconds for a whole run


def check_availability(
    pairs: list[tuple[dict, dict]],
    status=head_status,
    budget: float = AVAILABILITY_BUDGET,
    clock=None,
) -> tuple[list[str], int]:
    """One sentence per address that did not answer with a success, and how
    many addresses were not asked because the run's time budget ran out."""
    import time

    clock = clock or time.monotonic
    started = clock()
    failures = []
    for index, (entry, release) in enumerate(pairs):
        if clock() - started > budget:
            return failures, len(pairs) - index
        try:
            code, method = status(release["url"])
        except Exception as error:  # noqa: BLE001 - every failure is a sentence
            failures.append(f"{entry['id']} {release['version']}: no answer ({error})")
            continue
        if code >= 400:
            failures.append(f"{entry['id']} {release['version']}: HTTP {code} ({method})")
    return failures, 0


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def report_failures(failures: list[str]) -> int:
    """Prints verification failures. Exit 3 when the only ones are releases
    whose configuration was not checked, so a CI status reads "not checked"
    rather than either success or an ordinary refusal; 1 otherwise."""
    unchecked = [f for f in failures if NOT_CHECKED in f]
    if unchecked and len(unchecked) == len(failures):
        print(f"Conformance NOT checked for {len(unchecked)} release(s) (this is not a pass):")
        for failure in unchecked:
            print(f"  - {failure}")
        return 3
    print("Verification failed:")
    for failure in failures:
        print(f"  - {failure}")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate", help="check every entry in plugins/")
    build = commands.add_parser("build", help="write index.json from plugins/")
    build.add_argument("--check", action="store_true", help="fail if index.json is out of date")
    verify = commands.add_parser("verify", help="download packages and compare them with their entries")
    verify.add_argument("ids", nargs="*", help="plugin ids to verify; every entry when none")
    verify.add_argument(
        "--changed",
        metavar="REF",
        help="verify only the releases added or edited since REF (a pull request's base)",
    )
    record = commands.add_parser(
        "record",
        help="run EigenMol's validator on a listed release and write its conformance record",
    )
    record.add_argument("id")
    record.add_argument("version")
    record.add_argument("--validator", required=True, help="the eigenmol-plugin-check binary")
    record.add_argument(
        "--eigenmol-commit", required=True, help="the EigenMol commit the validator was built from"
    )
    record.add_argument("--signed-off-by", required=True, help="the maintainer making the record")
    record.add_argument("--package", help="a local copy of the package (else it is downloaded)")
    availability = commands.add_parser(
        "availability",
        help="ask each plugin's newest package address whether it answers; downloads nothing",
    )
    availability.add_argument(
        "--all", action="store_true", help="every listed release, not only each plugin's newest"
    )
    availability.add_argument(
        "--limit",
        type=int,
        default=AVAILABILITY_LIMIT,
        help=f"ask about at most this many addresses (default {AVAILABILITY_LIMIT})",
    )
    availability.add_argument(
        "--week",
        type=int,
        default=None,
        help="the week number to rotate from (default: this UTC week); for a re-run or a test",
    )
    arguments = parser.parse_args(argv)

    entries, problems = load_entries()
    if not problems:
        problems = orphan_record_problems(entries)
    if problems:
        print("The catalog has problems:")
        for problem in problems:
            print(f"  - {problem}")
        return 1

    if arguments.command == "record":
        entry = next((e for e in entries if e["id"] == arguments.id), None)
        release = entry and next(
            (r for r in entry["releases"] if r["version"] == arguments.version), None
        )
        if not release:
            print(f"Not in the catalog: {arguments.id} {arguments.version}")
            return 1
        try:
            body = (
                Path(arguments.package).read_bytes() if arguments.package else download(release["url"])
            )
        except Exception as error:  # noqa: BLE001 - every failure is a sentence
            print(f"{arguments.id} {arguments.version}: the package could not be read ({error})")
            return 1
        path, refused = write_record(
            entry, release, body, arguments.validator, arguments.eigenmol_commit,
            arguments.signed_off_by,
        )
        if refused:
            print("No record written:")
            for problem in refused:
                print(f"  - {problem}")
            return 1
        print(f"Wrote {path.relative_to(ROOT)}. Commit it with the pull request.")
        return 0

    if arguments.command == "validate":
        print(f"{len(entries)} entr{'y' if len(entries) == 1 else 'ies'} valid.")
        return 0

    if arguments.command == "build":
        text = build_index(entries)
        if arguments.check:
            current = INDEX.read_text(encoding="utf-8") if INDEX.exists() else ""
            if current != text:
                print("index.json is out of date. Run `python3 tools/catalog.py build` and commit it.")
                return 1
            print("index.json is up to date.")
            return 0
        INDEX.write_text(text, encoding="utf-8")
        print(f"Wrote index.json with {len(entries)} plugin(s).")
        return 0

    if arguments.command == "availability":
        pairs, info = availability_targets(entries, arguments.all, arguments.limit, arguments.week)
        failures, unasked = check_availability(pairs)
        if info["batches"] > 1:
            print(
                f"Week {info['week']}: batch {info['batch'] + 1} of {info['batches']} "
                f"(cycle {info['cycle']}) — {len(pairs)} of {info['total']} address(es) this run; "
                f"each is asked once every {info['batches']} weeks."
            )
        if unasked:
            print(f"{unasked} address(es) not asked: the {AVAILABILITY_BUDGET} s budget ran out.")
            pairs = pairs[: len(pairs) - unasked]
        if failures:
            print("Addresses that did not answer:")
            for failure in failures:
                print(f"  - {failure}")
            return 1
        print(f"{len(pairs)} address(es) answer. (Availability only; `verify` checks the bytes.)")
        return 0

    if arguments.changed:
        by_id = {entry["id"]: entry for entry in entries}
        try:
            ids = changed_ids(arguments.changed)
        except RuntimeError as error:
            print(error)
            return 1
        failures = []
        checked = 0
        for plugin_id in ids:
            entry = by_id.get(plugin_id)
            if entry is None:
                continue  # removed or renamed away: nothing to download
            for release in changed_releases(entry, entry_at(arguments.changed, plugin_id)):
                checked += 1
                failures.extend(verify_release(entry, release))
        if failures:
            return report_failures(failures)
        print(
            f"{checked} changed package(s) match their entries "
            f"({len(ids)} entr{'y' if len(ids) == 1 else 'ies'} changed)."
        )
        return 0

    wanted = set(arguments.ids)
    unknown = wanted - {entry["id"] for entry in entries}
    if unknown:
        print(f"Not in the catalog: {', '.join(sorted(unknown))}")
        return 1
    failures: list[str] = []
    checked = 0
    for entry in entries:
        if wanted and entry["id"] not in wanted:
            continue
        for release in entry["releases"]:
            checked += 1
            failures.extend(verify_release(entry, release))
    if failures:
        return report_failures(failures)
    print(f"{checked} package(s) match their entries.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
