"""Turn an uploaded Spotify export into rows for one hosted user.

The upload is untrusted input, so this module:

* rejects zip-slip names, symlinks, encrypted entries, and oversized archives;
* extracts only files that look like Spotify listening history;
* flattens every member to a generated filename, so no path survives from the
  archive;
* parses each file with the same code the local importer uses, writes in
  batches, and records an ``imports`` audit row either way.

Expected problems (bad zip, no history files, corrupt JSON) are reported as a
failed/partial import instead of raising, so the web layer can show a useful
message. Unexpected errors still propagate.
"""

from __future__ import annotations

import json
import stat
import tempfile
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from import_extended_history import find_files, parse_file
from sqlalchemy.orm import Session

from .models import ImportJob
from .repository import finish_import, start_import, upsert_streams
from spotify_history.utils import normalize_utc_timestamp

MAX_UPLOAD_BYTES = 512 * 1024 * 1024
MAX_EXTRACTED_BYTES = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_FILES = 500
MAX_WARNINGS = 10
DEFAULT_MIN_MS = 30_000
DEFAULT_BATCH_ROWS = 2_000


class ImportFailure(RuntimeError):
    """An upload that cannot be imported, with a message safe to show users."""


@dataclass
class ImportReport:
    status: str = "running"
    files_found: int = 0
    files_imported: int = 0
    rows_read: int = 0
    rows_prepared: int = 0
    rows_written: int = 0
    duplicates: int = 0
    skipped_files: int = 0
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def skipped_rows(self) -> int:
        return max(self.rows_read - self.rows_prepared, 0)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "files_found": self.files_found,
            "files_imported": self.files_imported,
            "rows_read": self.rows_read,
            "rows_prepared": self.rows_prepared,
            "rows_written": self.rows_written,
            "duplicates": self.duplicates,
            "skipped_rows": self.skipped_rows,
            "skipped_files": self.skipped_files,
            "warnings": list(self.warnings),
            "error": self.error,
        }


def is_history_filename(name: str) -> bool:
    """Match the extended and basic Spotify export filenames, case-insensitively."""
    base = PurePosixPath(name.replace("\\", "/")).name.lower()
    return "streaming_history_audio" in base or base.startswith("streaminghistory")


def _safe_member_name(info: zipfile.ZipInfo) -> str | None:
    """Return a safe basename, or ``None`` for entries we should skip/reject."""
    raw = info.filename
    if "\x00" in raw or "\\" in raw:
        raise ImportFailure("The archive contains an unsafe file name.")
    path = PurePosixPath(raw)
    if path.is_absolute() or (path.drive and path.drive != ""):
        raise ImportFailure("The archive contains an absolute path.")
    parts = [part for part in path.parts if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ImportFailure("The archive contains a path traversal entry.")
    if not parts:
        return None
    # A drive letter or colon in any segment is a Windows escape attempt; the
    # flattened name would be harmless, but such archives are never legitimate.
    if any(":" in part for part in parts):
        raise ImportFailure("The archive contains an unsafe file name.")
    return parts[-1]


def _check_member(info: zipfile.ZipInfo, *, remaining: int) -> None:
    if info.is_dir():
        return
    if info.flag_bits & 0x1:
        raise ImportFailure("The archive is password-protected; export it unencrypted.")
    mode = info.external_attr >> 16
    if stat.S_ISLNK(mode):
        raise ImportFailure("The archive contains a symbolic link, which is not allowed.")
    if info.file_size > remaining:
        raise ImportFailure(
            "The archive expands to more data than this app accepts. "
            "Try uploading the ZIP Spotify gave you without re-compressing it."
        )


def _copy_member(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    destination: Path,
    *,
    budget: int,
) -> int:
    """Stream one member to disk, stopping if it grows past the remaining budget."""
    written = 0
    with archive.open(info) as source, destination.open("wb") as target:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > budget:
                raise ImportFailure(
                    "The archive expands to more data than this app accepts."
                )
            target.write(chunk)
    return written


def extract_history_archive(
    archive_path: Path,
    destination: Path,
    *,
    max_extracted_bytes: int = MAX_EXTRACTED_BYTES,
    max_files: int = MAX_ARCHIVE_FILES,
) -> list[Path]:
    """Safely extract history JSON files from a Spotify ZIP into ``destination``."""
    if archive_path.stat().st_size > MAX_UPLOAD_BYTES:
        raise ImportFailure("The uploaded archive is larger than 512 MB.")
    destination.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    total = 0
    try:
        with zipfile.ZipFile(archive_path) as archive:
            members = archive.infolist()
            if len(members) > max_files:
                raise ImportFailure(
                    f"The archive contains more than {max_files} entries."
                )
            for index, info in enumerate(members):
                if info.is_dir():
                    continue
                basename = _safe_member_name(info)
                if basename is None or not is_history_filename(basename):
                    continue
                _check_member(info, remaining=max_extracted_bytes - total)
                if len(extracted) >= max_files:
                    raise ImportFailure(
                        f"The archive contains more than {max_files} history files."
                    )
                target = destination / f"{index:04d}_{basename}"
                total += _copy_member(
                    archive, info, target, budget=max_extracted_bytes - total
                )
                extracted.append(target)
    except zipfile.BadZipFile as exc:
        raise ImportFailure("That file is not a valid ZIP archive.") from exc
    except OSError as exc:
        raise ImportFailure(f"Could not read the archive: {exc}") from exc
    return extracted


def _collect_files(source: Path, stack: ExitStack) -> list[Path]:
    """Return the JSON files to import, extracting a ZIP to a temp folder."""
    if not source.exists():
        raise ImportFailure("The uploaded file could not be found.")
    if source.is_dir():
        return find_files(source, recursive=True)
    if source.suffix.lower() == ".zip":
        destination = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        return extract_history_archive(source, destination)
    if source.suffix.lower() == ".json":
        return [source]
    raise ImportFailure("Upload a Spotify export ZIP or one of its JSON files.")


def _warn(report: ImportReport, message: str) -> None:
    if len(report.warnings) < MAX_WARNINGS:
        report.warnings.append(message)
    elif len(report.warnings) == MAX_WARNINGS:
        report.warnings.append("More files were skipped; see the import summary.")


def import_archive(
    session: Session,
    user_id: int,
    source: Path | str,
    *,
    filename: str | None = None,
    exclude_skips: bool = False,
    min_ms: int = DEFAULT_MIN_MS,
    keep_missing_uri: bool = True,
    min_date: str | None = None,
    batch_rows: int = DEFAULT_BATCH_ROWS,
) -> tuple[ImportJob, ImportReport]:
    """Import a ZIP/folder/JSON into one user's streams and record an audit row.

    The caller owns the transaction. On expected failures the job is marked
    failed here, but it is only persisted when the caller commits.
    """
    path = Path(source)
    job = start_import(session, user_id, filename or path.name)
    report = ImportReport()

    cutoff: str | None = None
    if min_date:
        cutoff = normalize_utc_timestamp(min_date)
        if cutoff is None:
            report.status = "failed"
            report.error = f"Invalid minimum date: {min_date}"
            finish_import(session, job, status="failed", error=report.error)
            return job, report

    try:
        with ExitStack() as stack:
            files = _collect_files(path, stack)
            report.files_found = len(files)
            if not files:
                raise ImportFailure(
                    "No Spotify listening history was found. Upload the ZIP "
                    "Spotify emailed you, or a StreamingHistory JSON from inside it."
                )

            for file_path in files:
                try:
                    rows, stats = parse_file(
                        file_path,
                        exclude_skips=exclude_skips,
                        min_ms=min_ms,
                        keep_missing_uri=keep_missing_uri,
                        min_date=cutoff,
                    )
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    report.skipped_files += 1
                    _warn(report, f"Skipped {file_path.name}: {exc}")
                    continue

                report.files_imported += 1
                report.rows_read += stats.get("read", 0)
                report.rows_prepared += len(rows)
                if rows:
                    result = upsert_streams(
                        session, user_id, rows, chunk_size=batch_rows
                    )
                    report.rows_written += result["written"]
    except ImportFailure as exc:
        report.status = "failed"
        report.error = str(exc)
        finish_import(
            session,
            job,
            status="failed",
            rows_read=report.rows_read,
            rows_prepared=report.rows_prepared,
            rows_written=report.rows_written,
            duplicates=report.duplicates,
            error=report.error,
        )
        return job, report

    report.duplicates = max(report.rows_prepared - report.rows_written, 0)
    report.status = "partial" if report.skipped_files else "complete"
    if not report.files_imported:
        report.status = "failed"
        report.error = "None of the history files in that upload could be read."
    finish_import(
        session,
        job,
        status=report.status,
        rows_read=report.rows_read,
        rows_prepared=report.rows_prepared,
        rows_written=report.rows_written,
        duplicates=report.duplicates,
        error=report.error
        or ("; ".join(report.warnings) if report.warnings else None),
    )
    return job, report


def import_archive_bytes(
    session: Session,
    user_id: int,
    *,
    data: bytes,
    filename: str,
    **kwargs: Any,
) -> tuple[ImportJob, ImportReport]:
    """Convenience wrapper for small uploads already held in memory."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ImportFailure("The uploaded archive is larger than 512 MB.")
    suffix = Path(filename).suffix or ".zip"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"upload{suffix}"
        path.write_bytes(data)
        return import_archive(session, user_id, path, filename=filename, **kwargs)


def iter_report_lines(report: ImportReport) -> Iterable[str]:
    """Short human-readable summary, shared by the UI and logs."""
    yield f"Files: {report.files_imported}/{report.files_found}"
    yield f"Rows read: {report.rows_read:,}"
    yield f"Rows prepared: {report.rows_prepared:,}"
    yield f"Rows written: {report.rows_written:,}"
    yield f"Duplicates ignored: {report.duplicates:,}"
    if report.skipped_files:
        yield f"Files skipped: {report.skipped_files}"
    if report.error:
        yield f"Error: {report.error}"
