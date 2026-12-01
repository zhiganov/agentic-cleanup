#!/usr/bin/env python3
"""Summarize storage footprint and file recency from a WizTree volume export."""

from __future__ import annotations

import argparse
import csv
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta


SYSTEM = "system-managed"
VENDOR = "vendor-managed"
HISTORY = "protected-history"
RUNTIME = "protected-runtime-state"
REVIEW = "review-only"

VOLUME_RULES = {
    "Windows component store": (SYSTEM, ("windows\\winsxs\\",)),
    "Windows update and servicing": (SYSTEM, (
        "windows\\softwaredistribution\\", "windows\\servicing\\", "windows\\installer\\",
        "programdata\\microsoft\\windows\\deliveryoptimization\\",
    )),
    "Windows packaged apps": (SYSTEM, ("program files\\windowsapps\\",)),
    "System Volume Information": (SYSTEM, ("system volume information\\",)),
    "Browser updater and installer files": (VENDOR, (
        "program files (x86)\\google\\googleupdater\\", "program files\\google\\googleupdater\\",
        "program files (x86)\\microsoft\\edgeupdate\\", "program files\\microsoft\\edgeupdate\\",
    )),
    "Browser installations": (VENDOR, (
        "program files (x86)\\microsoft\\edge\\", "program files (x86)\\microsoft\\edgecore\\",
        "program files (x86)\\microsoft\\edgewebview\\", "program files\\microsoft\\edge\\",
        "program files\\microsoft\\edgecore\\", "program files\\microsoft\\edgewebview\\",
        "program files\\bravesoftware\\brave-browser\\", "program files (x86)\\bravesoftware\\brave-browser\\",
        "program files\\google\\chrome\\", "program files (x86)\\google\\chrome\\",
    )),
    "Other Windows files": (SYSTEM, ("windows\\",)),
}

PROFILE_RULES = {
    "Claude Code project history": (HISTORY, (".claude\\projects\\",)),
    "Claude Code file history": (HISTORY, (".claude\\file-history\\",)),
    "Claude Code installations": (RUNTIME, (".local\\share\\claude\\",)),
    "Other Claude Code state": (RUNTIME, (".claude\\",)),
    "OpenCode state": (RUNTIME, (".local\\share\\opencode\\", ".local\\state\\opencode\\")),
    "Codex history": (HISTORY, (".codex\\sessions\\", ".codex\\archived_sessions\\")),
    "Other Codex state": (RUNTIME, (".codex\\",)),
    "Browser profiles": (REVIEW, (
        "appdata\\local\\google\\chrome\\user data\\", "appdata\\local\\microsoft\\edge\\user data\\",
        "appdata\\local\\bravesoftware\\brave-browser\\user data\\",
        "appdata\\local\\mozilla\\firefox\\profiles\\", "appdata\\roaming\\mozilla\\firefox\\profiles\\",
    )),
    "Other AppData": (REVIEW, ("appdata\\",)),
}

AGE_BUCKETS = ("0To30Days", "Over30To90Days", "Over90To180Days", "Over180Days", "unknown")
DRIVE_PATH = re.compile(r"^([a-z]):\\(.*)$")
BROWSER_INSTALLER = re.compile(
    r"^program files(?: \(x86\))?\\(?:bravesoftware\\brave-browser|google\\chrome|microsoft\\edge)"
    r"\\application\\[^\\]+\\installer\\"
)


def classify(relative: str) -> tuple[str, str]:
    if relative.startswith("program files") and BROWSER_INSTALLER.match(relative):
        return "Browser updater and installer files", VENDOR
    for label, (classification, prefixes) in VOLUME_RULES.items():
        if relative.startswith(prefixes):
            return label, classification

    if relative.startswith("users\\"):
        _, _, user_path = relative[len("users\\"):].partition("\\")
        if user_path in (".local\\bin\\claude.exe", ".local\\bin\\claude.exe.old") or user_path.startswith(
            ".local\\bin\\claude.exe.old."
        ):
            return "Claude Code installations", RUNTIME
        if user_path in (
            ".local\\share\\opencode\\opencode.db", ".local\\share\\opencode\\opencode.db-wal",
            ".local\\share\\opencode\\opencode.db-shm",
        ):
            return "OpenCode session database", RUNTIME
        for label, (classification, prefixes) in PROFILE_RULES.items():
            if user_path.startswith(prefixes):
                return label, classification
    return "Other indexed files", REVIEW


def nonnegative_int(text: str) -> int | None:
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value >= 0 else None


def local_datetime(text: str) -> datetime:
    value = datetime.fromisoformat(text.replace("/", "-"))
    if value.tzinfo is not None:
        raise ValueError("Use capture times in the export's local time zone, without an offset.")
    return value


def file_age(text: str, captured_at: datetime | None) -> str:
    if not text or captured_at is None:
        return "unknown"
    try:
        age = captured_at - local_datetime(text)
    except ValueError:
        return "unknown"
    if age < timedelta():
        return "unknown"
    for days, label in zip((30, 90, 180), AGE_BUCKETS):
        if age <= timedelta(days=days):
            return label
    return "Over180Days"


@dataclass
class Storage:
    logical: int = 0
    allocated_known: int = 0
    missing_allocation: int = 0
    age_bytes: dict[str, int] = field(default_factory=lambda: dict.fromkeys(AGE_BUCKETS, 0))

    def add(self, logical: int, allocated: int | None, age: str) -> None:
        self.logical += logical
        self.age_bytes[age] += logical
        if allocated is None:
            self.missing_allocation += 1
        else:
            self.allocated_known += allocated

    def report(self) -> dict:
        return {
            "logicalBytes": self.logical,
            "allocatedBytes": None if self.missing_allocation else self.allocated_known,
            "knownAllocatedBytes": self.allocated_known,
            "fileRowsWithUnknownAllocation": self.missing_allocation,
            "logicalBytesByLastModifiedAge": self.age_bytes,
        }


def summarize(csv_path: str, captured_at: datetime | None) -> dict:
    scopes: dict[tuple[str, str], Storage] = {}
    total = Storage()
    volumes = set()
    roots = set()
    counts = dict.fromkeys(("includedFileRows", "excludedFileRows", "invalidRows"), 0)
    with open(csv_path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle, strict=True)
        for row in reader:
            if row and row[0].strip().casefold() in ("file name", "filename"):
                columns = {name.strip().casefold(): index for index, name in enumerate(row)}
                break
        else:
            raise ValueError("WizTree CSV header not found.")
        if "size" not in columns:
            raise ValueError("WizTree CSV has no Size column.")

        def cell(row: list[str], name: str) -> str:
            index = columns.get(name)
            return row[index].strip() if index is not None and index < len(row) else ""

        for row in reader:
            if not row:
                continue
            path = row[0].strip().casefold().replace("/", "\\")
            match = DRIVE_PATH.fullmatch(path)
            if match is None:
                counts["invalidRows"] += 1
                continue
            volume, relative = match.groups()
            volumes.add(volume)
            if not relative:
                roots.add(volume)
                continue
            attributes = cell(row, "attributes")
            flags = nonnegative_int(attributes)
            if path.endswith("\\") or (flags is not None and flags & 0x10) or "D" in attributes.upper():
                continue  # Directory totals already include descendants.
            if (relative in ("pagefile.sys", "swapfile.sys") or relative.endswith("\\hiberfil.sys")
                    or relative == "hiberfil.sys" or (flags is not None and flags & 0x400)
                    or (flags is None and "L" in attributes.upper())):
                counts["excludedFileRows"] += 1
                continue
            logical = nonnegative_int(cell(row, "size"))
            if logical is None:
                counts["invalidRows"] += 1
                continue
            allocated = nonnegative_int(cell(row, "allocated"))
            age = file_age(cell(row, "modified"), captured_at)
            key = classify(relative)
            if key not in scopes:
                scopes[key] = Storage()
            scopes[key].add(logical, allocated, age)
            total.add(logical, allocated, age)
            counts["includedFileRows"] += 1

    if len(volumes) != 1 or roots != volumes or not counts["includedFileRows"]:
        raise ValueError("Expected a single-volume export with its drive root and file rows.")
    return {
        "volume": next(iter(volumes)).upper() + ":",
        "capturedAt": captured_at.isoformat() if captured_at else None,
        "coverage": counts,
        "totals": total.report(),
        "scopes": scopes,
    }


def build_report(current: dict, previous: dict | None) -> dict:
    scopes = current.pop("scopes")
    baseline = previous["scopes"] if previous else {}
    empty = Storage()
    entries = []
    for label, classification in scopes.keys() | baseline.keys():
        key = (label, classification)
        entry = {"label": label, "classification": classification, **scopes.get(key, empty).report()}
        if previous:
            entry["logicalBytesDelta"] = entry["logicalBytes"] - baseline.get(key, empty).logical
        entries.append(entry)
    current["entries"] = sorted(entries, key=lambda entry: (-entry["logicalBytes"], entry["label"]))
    if previous:
        current["comparison"] = {
            "previousCapturedAt": previous["capturedAt"],
            "logicalBytesDelta": current["totals"]["logicalBytes"] - previous["totals"]["logicalBytes"],
        }
    return {
        "schemaVersion": "1.0",
        "purpose": "read-only-storage-attribution",
        "measurementMethod": "wiztree-index-file-rows",
        "identityDeduplication": "unavailable-in-export",
        "estimatedReclaimableBytes": None,
        **current,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path")
    parser.add_argument("--captured-at", help="Known scan time (ISO 8601, local to the export)")
    parser.add_argument("--previous", help="Earlier export of the same volume with the same scope and settings")
    parser.add_argument("--previous-captured-at", help="Known scan time of the earlier export")
    args = parser.parse_args()
    if bool(args.previous) != bool(args.previous_captured_at) or (args.previous and not args.captured_at):
        parser.error("A comparison requires both export capture times.")

    try:
        captured_at = local_datetime(args.captured_at) if args.captured_at else None
        previous_at = local_datetime(args.previous_captured_at) if args.previous else None
    except ValueError:
        parser.error("Capture times must be ISO 8601 local timestamps without offsets.")
    if previous_at is not None and previous_at >= captured_at:
        parser.error("The earlier export must predate the current export.")

    try:
        current = summarize(args.csv_path, captured_at)
        previous = summarize(args.previous, previous_at) if args.previous else None
    except (OSError, UnicodeError, csv.Error):
        parser.error("Unable to read or parse a WizTree export.")
    except ValueError as error:
        parser.error(str(error))
    if previous:
        if current["volume"] != previous["volume"]:
            parser.error("The exports report different drive letters.")
        if current["coverage"]["invalidRows"] or previous["coverage"]["invalidRows"]:
            parser.error("The comparison has invalid rows. Summarize the current export on its own.")
    print(json.dumps(build_report(current, previous), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
