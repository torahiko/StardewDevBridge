"""Launch candidate identity evaluation separating artifact, registry, entry init, and business outcome."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .smapi_log import SessionLogReport


def compute_sha256(path: str | Path) -> str | None:
    try:
        h = hashlib.sha256()
        with Path(path).open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest().lower()
    except OSError:
        return None


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _norm_path(value: str | None) -> str:
    if not value:
        return ""
    return os.path.normcase(os.path.normpath(value.strip()))


@dataclass(frozen=True)
class CandidateRecord:
    mod_unique_id: str
    expected_version: str
    configuration: str
    build_id: str
    isolated_mods_dir: str
    entry_dll_relpath: str
    expected_sha256: str
    recorded_at_utc: str

    def entry_dll_path(self) -> Path:
        return Path(self.isolated_mods_dir) / self.entry_dll_relpath


@dataclass(frozen=True)
class LaunchIdentityEvaluation:
    candidate_identity: str  # "verified" | "mismatch" | "insufficient_evidence"
    registry_status: str     # "loaded" | "not_loaded" | "version_mismatch" | "unknown"
    entry_initialization: str  # "ok" | "failed" | "skipped" | "unknown"
    business_outcome: str    # always "not_evaluated" at identity stage
    can_observe: bool
    can_authorize_target_input: bool
    can_signoff_fix: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "candidateIdentity": self.candidate_identity,
            "registryStatus": self.registry_status,
            "entryInitialization": self.entry_initialization,
            "businessOutcome": self.business_outcome,
            "canObserve": self.can_observe,
            "canAuthorizeTargetInput": self.can_authorize_target_input,
            "canSignoffFix": self.can_signoff_fix,
            "reasons": list(self.reasons),
        }


def evaluate_launch_identity(
    candidate: CandidateRecord,
    status_data: dict[str, Any],
    mods_data: dict[str, Any],
    log_report: SessionLogReport,
    current_dll_sha256: str | None = None,
    disk_mtime_utc: datetime | None = None,
) -> LaunchIdentityEvaluation:
    reasons: list[str] = []

    process_start = _parse_iso_utc(status_data.get("processStartTimeUtc"))
    dll_path = candidate.entry_dll_path()
    actual_sha = (current_dll_sha256 or compute_sha256(dll_path) or "").lower()
    expected_sha = candidate.expected_sha256.lower()

    if disk_mtime_utc is None:
        try:
            disk_mtime_utc = datetime.fromtimestamp(dll_path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            disk_mtime_utc = None

    # 1. Registry status (runtime mods.list)
    registry_status = "not_loaded"
    target_mod_name: str | None = None
    mods_list = mods_data.get("mods")
    if isinstance(mods_list, list):
        matched_mod = next(
            (m for m in mods_list if isinstance(m, dict) and m.get("uniqueId") == candidate.mod_unique_id),
            None,
        )
        if matched_mod is not None:
            actual_ver = str(matched_mod.get("version", ""))
            target_mod_name = str(matched_mod.get("name", "")) or None
            if actual_ver == candidate.expected_version:
                registry_status = "loaded"
            else:
                registry_status = "version_mismatch"
                reasons.append(f"version_mismatch:{actual_ver}!={candidate.expected_version}")
        else:
            reasons.append("target_mod_not_in_registry")
    else:
        registry_status = "unknown"
        reasons.append("mods_list_missing")

    # 2. Candidate identity (artifact hash, post-launch replacement, isolated mods dir)
    candidate_identity = "verified"
    if not expected_sha or not actual_sha:
        candidate_identity = "insufficient_evidence"
        reasons.append("artifact_sha256_missing")
    elif actual_sha != expected_sha:
        candidate_identity = "mismatch"
        reasons.append("artifact_sha256_mismatch")

    if process_start is not None and disk_mtime_utc is not None and disk_mtime_utc > process_start:
        # Disk artifact modified/replaced after process launch -> cannot prove what is in memory.
        if candidate_identity == "verified":
            candidate_identity = "insufficient_evidence"
        elif candidate_identity == "mismatch":
            candidate_identity = "insufficient_evidence"
        reasons.append("disk_artifact_modified_after_launch")

    if log_report.found and not log_report.evidence_gap:
        if not log_report.mods_dir:
            if candidate_identity == "verified":
                candidate_identity = "insufficient_evidence"
            reasons.append("log_mods_dir_missing")
        elif _norm_path(log_report.mods_dir) != _norm_path(candidate.isolated_mods_dir):
            candidate_identity = "mismatch"
            reasons.append("mods_dir_mismatch")
    else:
        if candidate_identity == "verified":
            candidate_identity = "insufficient_evidence"
        reasons.append("smapi_log_evidence_gap")

    # 3. Entry initialization status (log skips & entry exceptions)
    def _matches_target(text: str) -> bool:
        t = text.lower()
        if candidate.mod_unique_id.lower() in t:
            return True
        if target_mod_name and target_mod_name.lower() in t:
            return True
        return False

    if not log_report.found or log_report.evidence_gap:
        entry_initialization = "unknown"
    elif any(_matches_target(item) for item in log_report.skipped_mods):
        entry_initialization = "skipped"
        reasons.append("target_mod_skipped_by_smapi")
    elif any(_matches_target(item) for item in log_report.entry_failed_mods):
        entry_initialization = "failed"
        reasons.append("target_mod_entry_failed")
    elif registry_status == "loaded":
        entry_initialization = "ok"
    else:
        entry_initialization = "unknown"

    can_authorize_target_input = (
        registry_status == "loaded"
        and candidate_identity != "mismatch"
        and entry_initialization not in ("failed", "skipped")
    )
    can_signoff_fix = (
        candidate_identity == "verified"
        and registry_status == "loaded"
        and entry_initialization == "ok"
    )

    return LaunchIdentityEvaluation(
        candidate_identity=candidate_identity,
        registry_status=registry_status,
        entry_initialization=entry_initialization,
        business_outcome="not_evaluated",
        can_observe=True,
        can_authorize_target_input=can_authorize_target_input,
        can_signoff_fix=can_signoff_fix,
        reasons=tuple(reasons),
    )
