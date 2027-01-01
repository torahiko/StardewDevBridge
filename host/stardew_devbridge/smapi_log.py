"""SMAPI session log discovery, bounded parsing, segmentation, and sanitization."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .protocol import redact_text

_SMAPI_LINE_RE = re.compile(
    r"^\[(\d{2}:\d{2}:\d{2})\s+(TRACE|DEBUG|INFO|WARN|ERROR|ALERT)\s+([^\]]+)\]\s?(.*)$"
)
_USER_PATH_RE = re.compile(r"([A-Za-z]:\\Users\\)([^\\/\s\"']+)", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)
_KV_SECRET_RE = re.compile(r"((?:token|api[_-]?key|password|secret)\s*[:=]\s*)([^\s,;\"']+)", re.IGNORECASE)
_MODS_DIR_PREFIX = "Mods go here: "


def sanitize_log_text(text: str, extra_secrets: Iterable[str] | None = None) -> str:
    """Remove local usernames, obvious secrets, and any supplied session tokens."""
    out = redact_text(text, extra_secrets)
    out = _USER_PATH_RE.sub(r"\1<user>", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _KV_SECRET_RE.sub(r"\1[REDACTED]", out)
    return out


@dataclass(frozen=True)
class LogFileIdentity:
    path: Path
    st_dev: int
    st_ino: int
    header_len: int
    header_sha256: str


@dataclass(frozen=True)
class LogMatch:
    found: bool
    evidence_gap: bool
    reason: str
    identity: LogFileIdentity | None = None
    candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class LogEntry:
    timestamp: str
    level: str
    source: str
    message: str
    continuations: tuple[str, ...]
    start_offset: int
    end_offset: int

    @property
    def is_error(self) -> bool:
        return self.level in ("ERROR", "ALERT")

    def full_text(self) -> str:
        if not self.continuations:
            return self.message
        return self.message + "\n" + "\n".join(self.continuations)

    def to_summary_dict(self, extra_secrets: Iterable[str] | None = None, max_len: int = 400) -> dict[str, object]:
        text = sanitize_log_text(self.full_text(), extra_secrets)
        if len(text) > max_len:
            text = text[:max_len] + "...[truncated]"
        return {
            "time": self.timestamp,
            "level": self.level,
            "source": sanitize_log_text(self.source, extra_secrets),
            "summary": text,
            "startOffset": self.start_offset,
            "endOffset": self.end_offset,
        }


@dataclass(frozen=True)
class ParsedLogSlice:
    entries: tuple[LogEntry, ...]
    next_offset: int
    has_incomplete_tail: bool
    evidence_gap: bool
    gap_reason: str | None = None


@dataclass
class SessionLogReport:
    found: bool
    evidence_gap: bool
    gap_reasons: list[str] = field(default_factory=list)
    log_path: str | None = None
    mods_dir: str | None = None
    ready_offset: int | None = None
    startup_errors: list[dict[str, object]] = field(default_factory=list)
    pre_op_errors: list[dict[str, object]] = field(default_factory=list)
    op_delta_errors: list[dict[str, object]] = field(default_factory=list)
    skipped_mods: list[str] = field(default_factory=list)
    entry_failed_mods: list[str] = field(default_factory=list)
    has_incomplete_tail: bool = False
    file_identity: LogFileIdentity | None = None


def _compute_file_identity(path: Path) -> LogFileIdentity:
    st = path.stat()
    with path.open("rb") as f:
        header = f.read(512)
    return LogFileIdentity(
        path=path,
        st_dev=st.st_dev,
        st_ino=st.st_ino,
        header_len=len(header),
        header_sha256=hashlib.sha256(header).hexdigest(),
    )


def find_session_log(log_dir: str | Path, log_tag: str) -> LogMatch:
    """Locate the exact SMAPI log file containing SDB-INSTANCE:<log_tag>.

    Never guesses by filename or modification time.
    """
    directory = Path(log_dir)
    if not directory.exists() or not directory.is_dir():
        return LogMatch(found=False, evidence_gap=True, reason="log_dir_missing")

    marker = f"SDB-INSTANCE:{log_tag}".encode("utf-8")
    matches: list[Path] = []
    for path in sorted(directory.glob("*.txt")):
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if marker in data:
            matches.append(path)

    if len(matches) == 0:
        return LogMatch(found=False, evidence_gap=True, reason="instance_marker_not_found")
    if len(matches) > 1:
        return LogMatch(
            found=False,
            evidence_gap=True,
            reason="multiple_logs_matched_marker",
            candidates=tuple(p.name for p in matches),
        )

    matched = matches[0]
    try:
        identity = _compute_file_identity(matched)
    except OSError:
        return LogMatch(found=False, evidence_gap=True, reason="log_stat_failed")

    return LogMatch(found=True, evidence_gap=False, reason="ok", identity=identity)


class SmapiLogReader:
    """Offset-aware SMAPI log reader supporting safe incremental slicing."""

    def __init__(self, identity: LogFileIdentity, extra_secrets: Iterable[str] | None = None) -> None:
        self.identity = identity
        self._secrets = tuple(extra_secrets or ())

    def read_slice(self, start_offset: int = 0, end_offset: int | None = None) -> ParsedLogSlice:
        path = self.identity.path
        try:
            st = path.stat()
            with path.open("rb") as f:
                header = f.read(self.identity.header_len)
                header_sha = hashlib.sha256(header).hexdigest()
                if (
                    st.st_dev != self.identity.st_dev
                    or st.st_ino != self.identity.st_ino
                    or len(header) < self.identity.header_len
                    or header_sha != self.identity.header_sha256
                ):
                    return ParsedLogSlice((), start_offset, False, True, "log_file_replaced")

                if st.st_size < start_offset:
                    return ParsedLogSlice((), start_offset, False, True, "log_truncated")

                actual_end = st.st_size if end_offset is None else min(end_offset, st.st_size)
                if actual_end < start_offset:
                    return ParsedLogSlice((), start_offset, False, True, "invalid_offset_range")

                f.seek(start_offset)
                raw = f.read(actual_end - start_offset)
        except OSError:
            return ParsedLogSlice((), start_offset, False, True, "log_read_failed")

        last_nl = raw.rfind(b"\n")
        if last_nl == -1:
            return ParsedLogSlice((), start_offset, len(raw) > 0, False, None)

        has_incomplete_tail = last_nl < len(raw) - 1
        complete_bytes = raw[: last_nl + 1]
        next_offset = start_offset + last_nl + 1

        entries = _parse_complete_bytes(complete_bytes, base_offset=start_offset)
        return ParsedLogSlice(entries, next_offset, has_incomplete_tail, False, None)

    def build_session_report(
        self,
        log_tag: str,
        op_start_offset: int | None = None,
        op_end_offset: int | None = None,
    ) -> SessionLogReport:
        full = self.read_slice(0, None)
        report = SessionLogReport(
            found=True,
            evidence_gap=full.evidence_gap,
            log_path=str(self.identity.path),
            has_incomplete_tail=full.has_incomplete_tail,
            file_identity=self.identity,
        )
        if full.evidence_gap and full.gap_reason:
            report.gap_reasons.append(full.gap_reason)
            return report

        ready_token = f"SDB-READY:{log_tag}"
        ready_offset: int | None = None

        for entry in full.entries:
            if report.mods_dir is None and entry.source == "SMAPI" and entry.message.startswith(_MODS_DIR_PREFIX):
                report.mods_dir = entry.message[len(_MODS_DIR_PREFIX) :].strip()
            if ready_offset is None and ready_token in entry.message:
                ready_offset = entry.end_offset

        if ready_offset is None:
            report.evidence_gap = True
            report.gap_reasons.append("ready_marker_missing")
            # Still extract startup errors seen so far, without mixing op_delta.
            for entry in full.entries:
                if entry.is_error:
                    report.startup_errors.append(entry.to_summary_dict(self._secrets))
                _detect_skipped_or_entry_failure(entry, report)
            return report

        report.ready_offset = ready_offset

        for entry in full.entries:
            if entry.end_offset <= ready_offset:
                if entry.is_error:
                    report.startup_errors.append(entry.to_summary_dict(self._secrets))
                _detect_skipped_or_entry_failure(entry, report)
            elif op_start_offset is not None and entry.end_offset <= op_start_offset:
                if entry.is_error:
                    report.pre_op_errors.append(entry.to_summary_dict(self._secrets))
            elif op_start_offset is not None and (op_end_offset is None or entry.end_offset <= op_end_offset):
                if entry.is_error:
                    report.op_delta_errors.append(entry.to_summary_dict(self._secrets))
            elif op_start_offset is None:
                if entry.is_error:
                    report.pre_op_errors.append(entry.to_summary_dict(self._secrets))

        return report


def _parse_complete_bytes(data: bytes, base_offset: int) -> tuple[LogEntry, ...]:
    entries: list[LogEntry] = []
    cur_ts = ""
    cur_level = ""
    cur_source = ""
    cur_msg = ""
    cur_cont: list[str] = []
    cur_start = base_offset
    cur_end = base_offset

    def flush() -> None:
        if cur_ts:
            entries.append(
                LogEntry(
                    timestamp=cur_ts,
                    level=cur_level,
                    source=cur_source,
                    message=cur_msg,
                    continuations=tuple(cur_cont),
                    start_offset=cur_start,
                    end_offset=cur_end,
                )
            )

    pos = base_offset
    for raw_line in data.splitlines(keepends=True):
        line_start = pos
        pos += len(raw_line)
        line_text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        m = _SMAPI_LINE_RE.match(line_text)
        if m:
            flush()
            cur_ts, cur_level, cur_source, cur_msg = m.group(1), m.group(2), m.group(3).strip(), m.group(4)
            cur_cont = []
            cur_start = line_start
            cur_end = pos
        elif cur_ts:
            cur_cont.append(line_text)
            cur_end = pos

    flush()
    return tuple(entries)


def _detect_skipped_or_entry_failure(entry: LogEntry, report: SessionLogReport) -> None:
    full = entry.full_text()
    if entry.source == "SMAPI" and ("Skipped mods" in full or "these mods could not be added" in full.lower()):
        for line in entry.continuations:
            cleaned = line.strip(" \t-•")
            if cleaned and cleaned not in report.skipped_mods:
                report.skipped_mods.append(cleaned)
    if entry.is_error and (
        "mod failed in the Entry" in full
        or "failed on entry" in full.lower()
        or "GameLoop.Entry" in full
        or "threw an exception" in full.lower()
    ):
        src = entry.source
        if src and src != "SMAPI" and src not in report.entry_failed_mods:
            report.entry_failed_mods.append(src)
        # SMAPI also logs Entry failures with source == "SMAPI" mentioning the mod name in the message.
        m = re.search(r"mod\s+['\"]?([^'\":\n]+?)['\"]?\s+failed", full, re.IGNORECASE)
        if m:
            mod_name = m.group(1).strip()
            if mod_name and mod_name not in report.entry_failed_mods:
                report.entry_failed_mods.append(mod_name)
