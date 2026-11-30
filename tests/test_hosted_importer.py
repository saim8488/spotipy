"""Offline tests for ZIP handling and the hosted import pipeline."""

from __future__ import annotations

import json
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path

from sqlalchemy import func, select

from hosted.db import init_db, make_engine, make_session_factory, session_scope
from hosted.importer import (
    ImportFailure,
    extract_history_archive,
    import_archive,
    import_archive_bytes,
    is_history_filename,
    iter_report_lines,
)
from hosted.models import ImportJob, Stream, Track
from hosted.repository import count_streams, get_or_create_user, load_streams_frame


def extended_record(
    ts: str = "2023-01-01T10:00:00Z",
    uri: str = "spotify:track:abc",
    *,
    name: str = "Song",
    artist: str = "Artist",
    album: str = "Album",
    ms: int = 200_000,
) -> dict[str, object]:
    return {
        "ts": ts,
        "spotify_track_uri": uri,
        "master_metadata_track_name": name,
        "master_metadata_album_artist_name": artist,
        "master_metadata_album_album_name": album,
        "ms_played": ms,
    }


def basic_record(
    end_time: str = "2023-01-01 10:00",
    *,
    name: str = "Basic Song",
    artist: str = "Basic Artist",
    ms: int = 200_000,
) -> dict[str, object]:
    return {
        "endTime": end_time,
        "artistName": artist,
        "trackName": name,
        "msPlayed": ms,
    }


class ImporterTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = make_engine("sqlite://")
        init_db(self.engine)
        self.factory = make_session_factory(self.engine)
        with session_scope(self.factory) as session:
            self.user = get_or_create_user(session, "spotify-user")
            self.user_id = self.user.id
        self.addCleanup(self.engine.dispose)

    def make_zip(
        self,
        entries: dict[str, str | bytes | dict[str, object] | list[object]],
        *,
        name: str = "export.zip",
        compression: int = zipfile.ZIP_DEFLATED,
    ) -> Path:
        path = self.root / name
        with zipfile.ZipFile(path, "w", compression=compression) as archive:
            for member, content in entries.items():
                if isinstance(content, (dict, list)):
                    content = json.dumps(content)
                if isinstance(content, str):
                    content = content.encode("utf-8")
                archive.writestr(member, content)
        return path

    def run_import(self, source: Path | str, **kwargs: object):
        with session_scope(self.factory) as session:
            job, report = import_archive(
                session, self.user_id, source, **kwargs
            )
            job_id = job.id
        with session_scope(self.factory) as session:
            stored = session.get(ImportJob, job_id)
        return stored, report

    def streams(self):
        with session_scope(self.factory) as session:
            return load_streams_frame(session, self.user_id)


class FilenameTests(unittest.TestCase):
    def test_recognises_both_export_styles(self) -> None:
        for name in (
            "Streaming_History_Audio_2022-2023_0.json",
            "StreamingHistory0.json",
            "StreamingHistory_music_0.json",
            "nested/Streaming_History_Audio_0.json",
        ):
            with self.subTest(name=name):
                self.assertTrue(is_history_filename(name))

    def test_ignores_unrelated_files(self) -> None:
        for name in ("Userdata.json", "Playlist1.json", "Identity.json", "notes.txt"):
            with self.subTest(name=name):
                self.assertFalse(is_history_filename(name))


class ImportTests(ImporterTestCase):
    def test_imports_a_zip_and_records_the_job(self) -> None:
        archive = self.make_zip(
            {"Streaming_History_Audio_2023_0.json": [extended_record()]}
        )
        job, report = self.run_import(archive)
        self.assertEqual(report.status, "complete")
        self.assertEqual(report.files_found, 1)
        self.assertEqual(report.files_imported, 1)
        self.assertEqual(report.rows_read, 1)
        self.assertEqual(report.rows_prepared, 1)
        self.assertEqual(report.rows_written, 1)
        self.assertEqual(report.duplicates, 0)
        self.assertEqual(job.status, "complete")
        self.assertEqual(job.rows_written, 1)
        self.assertIsNotNone(job.finished_at)

        frame = self.streams()
        self.assertEqual(len(frame), 1)
        self.assertEqual(frame.iloc[0]["source"], "extended_history")
        self.assertEqual(frame.iloc[0]["track_name"], "Song")

    def test_nested_folders_are_found(self) -> None:
        archive = self.make_zip(
            {
                "Spotify Extended Streaming History/Streaming_History_Audio_0.json": [
                    extended_record()
                ]
            }
        )
        _, report = self.run_import(archive)
        self.assertEqual(report.status, "complete")
        self.assertEqual(report.rows_written, 1)

    def test_overlapping_files_are_deduplicated(self) -> None:
        records = [extended_record()]
        archive = self.make_zip(
            {
                "Streaming_History_Audio_0.json": records,
                "Streaming_History_Audio_1.json": records,
            }
        )
        _, report = self.run_import(archive)
        self.assertEqual(report.rows_prepared, 2)
        self.assertEqual(report.rows_written, 1)
        self.assertEqual(report.duplicates, 1)
        self.assertEqual(len(self.streams()), 1)

    def test_reimporting_the_same_zip_is_idempotent(self) -> None:
        archive = self.make_zip(
            {"StreamingHistory0.json": [extended_record()]}
        )
        self.run_import(archive)
        _, report = self.run_import(archive)
        self.assertEqual(report.rows_written, 0)
        self.assertEqual(report.duplicates, 1)
        self.assertEqual(
            len(self.streams()),
            1,
        )
        with session_scope(self.factory) as session:
            self.assertEqual(
                session.scalar(select(func.count()).select_from(ImportJob)), 2
            )

    def test_basic_export_without_uris_is_supported(self) -> None:
        archive = self.make_zip(
            {"StreamingHistory_music_0.json": [basic_record()]}
        )
        _, report = self.run_import(archive)
        self.assertEqual(report.status, "complete")
        frame = self.streams()
        self.assertEqual(len(frame), 1)
        self.assertTrue(
            str(frame.iloc[0]["track_uri"]).startswith("spotify:unknown:")
        )

    def test_missing_uris_are_dropped_when_requested(self) -> None:
        archive = self.make_zip(
            {
                "Streaming_History_Audio_0.json": [
                    extended_record(uri=""),
                    extended_record(uri="spotify:track:real"),
                ]
            }
        )
        _, report = self.run_import(archive, keep_missing_uri=False)
        self.assertEqual(report.rows_prepared, 1)
        self.assertEqual(len(self.streams()), 1)

    def test_short_plays_can_be_excluded(self) -> None:
        archive = self.make_zip(
            {
                "Streaming_History_Audio_0.json": [
                    extended_record(ms=5_000),
                    extended_record(ts="2023-01-02T10:00:00Z"),
                ]
            }
        )
        _, report = self.run_import(archive, exclude_skips=True, min_ms=30_000)
        self.assertEqual(report.rows_read, 2)
        self.assertEqual(report.rows_prepared, 1)

    def test_min_date_filters_older_plays(self) -> None:
        archive = self.make_zip(
            {
                "Streaming_History_Audio_0.json": [
                    extended_record(ts="2019-01-01T10:00:00Z"),
                    extended_record(ts="2023-01-02T10:00:00Z"),
                ]
            }
        )
        _, report = self.run_import(archive, min_date="2020-01-01")
        self.assertEqual(report.rows_prepared, 1)
        self.assertEqual(len(self.streams()), 1)

    def test_invalid_min_date_fails_cleanly(self) -> None:
        archive = self.make_zip(
            {"StreamingHistory0.json": [extended_record()]}
        )
        job, report = self.run_import(archive, min_date="not-a-date")
        self.assertEqual(report.status, "failed")
        self.assertEqual(job.status, "failed")
        self.assertIn("Invalid minimum date", report.error or "")
        self.assertEqual(len(self.streams()), 0)

    def test_corrupt_json_marks_the_import_partial(self) -> None:
        archive = self.make_zip(
            {
                "Streaming_History_Audio_0.json": [extended_record()],
                "Streaming_History_Audio_1.json": b"{not json",
            }
        )
        job, report = self.run_import(archive)
        self.assertEqual(report.status, "partial")
        self.assertEqual(report.files_imported, 1)
        self.assertEqual(report.skipped_files, 1)
        self.assertTrue(report.warnings)
        self.assertEqual(job.status, "partial")
        self.assertEqual(len(self.streams()), 1)
        self.assertIn("Skipped", job.error or "")

    def test_all_files_corrupt_marks_the_import_failed(self) -> None:
        archive = self.make_zip(
            {"StreamingHistory0.json": b"[not json"}
        )
        job, report = self.run_import(archive)
        self.assertEqual(report.status, "failed")
        self.assertEqual(job.status, "failed")
        self.assertIn("could be read", report.error or "")

    def test_directory_import_works(self) -> None:
        folder = self.root / "export"
        folder.mkdir()
        (folder / "Streaming_History_Audio_0.json").write_text(
            json.dumps([extended_record()]), encoding="utf-8"
        )
        _, report = self.run_import(folder)
        self.assertEqual(report.status, "complete")
        self.assertEqual(report.rows_written, 1)

    def test_single_json_upload_is_accepted_even_if_renamed(self) -> None:
        path = self.root / "download.json"
        path.write_text(json.dumps([extended_record()]), encoding="utf-8")
        _, report = self.run_import(path)
        self.assertEqual(report.status, "complete")
        self.assertEqual(report.rows_written, 1)

    def test_job_keeps_the_original_upload_name(self) -> None:
        archive = self.make_zip(
            {"StreamingHistory0.json": [extended_record()]}
        )
        job, _ = self.run_import(archive, filename="my history.zip")
        self.assertEqual(job.filename, "my history.zip")

    def test_bytes_wrapper(self) -> None:
        buffer = self.root / "buffer.zip"
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(
                "StreamingHistory0.json", json.dumps([extended_record()])
            )
        with session_scope(self.factory) as session:
            job, report = import_archive_bytes(
                session,
                self.user_id,
                data=buffer.read_bytes(),
                filename="upload.zip",
            )
        self.assertEqual(report.status, "complete")
        self.assertEqual(report.rows_written, 1)
        self.assertEqual(job.filename, "upload.zip")

    def test_users_imports_stay_separate(self) -> None:
        with session_scope(self.factory) as session:
            other = get_or_create_user(session, "other-user")
            other_id = other.id
        archive = self.make_zip(
            {"StreamingHistory0.json": [extended_record()]}
        )
        self.run_import(archive)
        with session_scope(self.factory) as session:
            job, report = import_archive(session, other_id, archive)
        self.assertEqual(report.rows_written, 1)
        with session_scope(self.factory) as session:
            self.assertEqual(count_streams(session, self.user_id), 1)
            self.assertEqual(count_streams(session, other_id), 1)
            self.assertEqual(
                session.scalar(select(func.count()).select_from(Stream)), 2
            )
            self.assertEqual(
                session.scalar(select(func.count()).select_from(Track)), 1
            )

    def test_report_lines_are_human_readable(self) -> None:
        archive = self.make_zip(
            {"StreamingHistory0.json": [extended_record()]}
        )
        _, report = self.run_import(archive)
        text = "\n".join(iter_report_lines(report))
        self.assertIn("Files: 1/1", text)
        self.assertIn("Rows written: 1", text)


class ArchiveSafetyTests(ImporterTestCase):
    def extract(self, entries: dict[str, bytes], *, max_bytes: int | None = None):
        archive = self.make_zip(entries)
        destination = self.root / "out"
        kwargs: dict[str, int] = {}
        if max_bytes is not None:
            kwargs["max_extracted_bytes"] = max_bytes
        return extract_history_archive(archive, destination, **kwargs)

    def test_only_history_files_are_extracted(self) -> None:
        files = self.extract(
            {
                "StreamingHistory0.json": b"[]",
                "Userdata.json": b"{}",
                "Playlist1.json": b"{}",
                "README.txt": b"hi",
            }
        )
        self.assertEqual([path.name for path in files], ["0000_StreamingHistory0.json"])

    def test_path_traversal_is_rejected(self) -> None:
        with self.assertRaises(ImportFailure):
            self.extract({"../StreamingHistory0.json": b"[]"})

    def test_absolute_path_is_rejected(self) -> None:
        with self.assertRaises(ImportFailure):
            self.extract({"/tmp/StreamingHistory0.json": b"[]"})

    def test_windows_style_path_is_rejected(self) -> None:
        with self.assertRaises(ImportFailure):
            self.extract({"..\\StreamingHistory0.json": b"[]"})

    def test_drive_letter_is_rejected(self) -> None:
        with self.assertRaises(ImportFailure):
            self.extract({"C:/StreamingHistory0.json": b"[]"})

    def test_symlink_entry_is_rejected(self) -> None:
        archive = self.root / "link.zip"
        info = zipfile.ZipInfo("StreamingHistory0.json")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr(info, b"[]")
        with self.assertRaises(ImportFailure):
            extract_history_archive(archive, self.root / "out")

    def test_encrypted_entry_is_rejected(self) -> None:
        # zipfile clears flag_bits on write, so flip the "encrypted" bit in the
        # local header and central directory by hand.
        archive = self.root / "secret.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("StreamingHistory0.json", b"[]")
        data = bytearray(archive.read_bytes())
        data[6:8] = (1).to_bytes(2, "little")
        central = data.find(b"PK\x01\x02")
        data[central + 8 : central + 10] = (1).to_bytes(2, "little")
        archive.write_bytes(data)
        with self.assertRaises(ImportFailure):
            extract_history_archive(archive, self.root / "out")

    def test_too_many_entries_is_rejected(self) -> None:
        archive = self.make_zip(
            {f"file{i}.txt": b"x" for i in range(5)}
        )
        with self.assertRaises(ImportFailure):
            extract_history_archive(archive, self.root / "out", max_files=3)

    def test_extracted_size_limit_is_enforced(self) -> None:
        with self.assertRaises(ImportFailure):
            self.extract(
                {"StreamingHistory0.json": b"x" * 2048}, max_bytes=1024
            )

    def test_not_a_zip_fails_cleanly(self) -> None:
        path = self.root / "fake.zip"
        path.write_bytes(b"this is not a zip")
        with session_scope(self.factory) as session:
            job, report = import_archive(session, self.user_id, path)
        self.assertEqual(report.status, "failed")
        self.assertEqual(job.status, "failed")
        self.assertIn("valid ZIP", report.error or "")

    def test_zip_without_history_fails_cleanly(self) -> None:
        archive = self.make_zip({"Userdata.json": b"{}"})
        with session_scope(self.factory) as session:
            job, report = import_archive(session, self.user_id, source=archive)
        self.assertEqual(report.status, "failed")
        self.assertEqual(job.status, "failed")
        self.assertIn("No Spotify listening history", report.error or "")

    def test_unsupported_extension_fails_cleanly(self) -> None:
        path = self.root / "export.rar"
        path.write_bytes(b"nope")
        with session_scope(self.factory) as session:
            job, report = import_archive(session, self.user_id, path)
        self.assertEqual(report.status, "failed")
        self.assertEqual(job.status, "failed")

    def test_missing_source_fails_cleanly(self) -> None:
        with session_scope(self.factory) as session:
            job, report = import_archive(
                session, self.user_id, self.root / "missing.zip"
            )
        self.assertEqual(report.status, "failed")
        self.assertEqual(job.status, "failed")


if __name__ == "__main__":
    unittest.main()
