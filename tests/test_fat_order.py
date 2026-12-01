"""FAT32 raw-directory-order safeguards in the USB exporter."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models.track import Track
from app.services import usb_exporter
from app.services.file_scanner import SUPPORTED_AUDIO_EXTENSIONS
from app.services.usb_exporter import (
    CancellationToken,
    ExportStatus,
    build_export_plan,
    choose_temp_name,
    copy_sequentially,
    raw_order_matches,
    recreate_if_empty,
    temp_name_candidates,
    used_folder_warning,
)


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


NAMES = [
    "001 A-Lin - 给我一个理由忘记.mp3",
    "477 莊心妍 - 再遇不到你這樣的人 - Copy - Copy.mp3",
    "abc.mp3",
    "A.MP3",
    "Song.Mp3",
    "123456789.flac",
    "周杰倫 - 稻香.FLAC",
    "x" * 21 + ".wav",
    "长" * 35 + ".m4a",
    "track.aac",
    "noextension",
    "emoji 🎵.mp3",
]


# --- temporary name ------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_every_temp_candidate_has_exact_utf16_length(name: str) -> None:
    candidates = list(temp_name_candidates(name))
    assert len(candidates) >= 10
    assert len({c.casefold() for c in candidates}) == len(candidates)
    for candidate in candidates:
        assert utf16_len(candidate) == utf16_len(name)
        assert candidate.casefold() != name.casefold()


@pytest.mark.parametrize("extension", sorted(SUPPORTED_AUDIO_EXTENSIONS))
def test_supported_extensions_keep_stem_and_length(extension: str) -> None:
    for case in (str.lower, str.upper):
        name = "042 周杰倫 - 晴天" + case(extension)
        temp = next(temp_name_candidates(name))
        assert temp.startswith("042 周杰倫 - 晴天.")
        assert utf16_len(temp) == utf16_len(name)
        assert os.path.splitext(temp)[1].lower() not in SUPPORTED_AUDIO_EXTENSIONS
        # Same letter case keeps the 8.3 short-name requirement unchanged.
        assert os.path.splitext(temp)[1] == case(os.path.splitext(temp)[1])


def test_temp_name_examples() -> None:
    assert next(temp_name_candidates("a.mp3")) == "a.tmp"
    assert next(temp_name_candidates("A.MP3")) == "A.TMP"
    assert next(temp_name_candidates("a.flac")) == "a.tmp~"
    assert next(temp_name_candidates("Song.Mp3")) == "Song.Tmp"


def test_uniqueness_retry_skips_existing_and_reserved(tmp_path: Path) -> None:
    (tmp_path / "a.tmp").write_bytes(b"x")
    assert choose_temp_name(tmp_path, "a.mp3") == "a.prt"
    assert choose_temp_name(tmp_path, "a.mp3", frozenset({"a.prt"})) == "a.wip"


def test_no_free_temp_name_raises(tmp_path: Path) -> None:
    for candidate in temp_name_candidates("a.mp3"):
        (tmp_path / candidate).write_bytes(b"x")
    with pytest.raises(OSError, match="No free temporary name"):
        choose_temp_name(tmp_path, "a.mp3")


# --- destination folder --------------------------------------------------------


def test_empty_destination_is_recreated(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "中"
    folder.mkdir()
    calls: list[str] = []
    real_rmdir, real_mkdir = os.rmdir, os.mkdir
    monkeypatch.setattr(os, "rmdir", lambda p: (calls.append("rmdir"), real_rmdir(p))[1])
    monkeypatch.setattr(os, "mkdir", lambda p: (calls.append("mkdir"), real_mkdir(p))[1])
    assert recreate_if_empty(folder) is True
    assert calls == ["rmdir", "mkdir"]
    assert folder.is_dir()
    assert used_folder_warning(folder) is None


def test_non_empty_destination_is_kept_and_needs_confirm(tmp_path: Path) -> None:
    folder = tmp_path / "Music"
    folder.mkdir()
    (folder / "song.mp3").write_bytes(b"keep")
    (folder / "other.mp3").write_bytes(b"keep")
    assert recreate_if_empty(folder) is False
    assert (folder / "song.mp3").read_bytes() == b"keep"
    warning = used_folder_warning(folder)
    assert warning is not None
    assert warning.startswith("This folder already has 2 files.")
    assert "Delete the folder itself in Explorer first" in warning


def test_drive_root_is_never_removed_or_confirmed(tmp_path: Path, monkeypatch) -> None:
    root = Path(Path(tmp_path).anchor)
    monkeypatch.setattr(os, "rmdir", lambda _p: pytest.fail("rmdir on a drive root"))
    assert usb_exporter.is_drive_root(root)
    assert recreate_if_empty(root) is False
    assert used_folder_warning(root) is None


def test_recreate_retries_mkdir_then_reports(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "pending"
    folder.mkdir()
    attempts: list[int] = []

    def refuse(_path) -> None:
        attempts.append(1)
        raise PermissionError("delete pending")

    monkeypatch.setattr(os, "mkdir", refuse)
    with pytest.raises(OSError, match="could not be created again"):
        recreate_if_empty(folder, attempts=3, delay=0)
    assert len(attempts) == 3


def test_export_recreates_empty_destination_before_writing(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "usb" / "中"
    source.mkdir()
    destination.mkdir(parents=True)
    (source / "a.mp3").write_bytes(b"1")
    plan = build_export_plan([Track.from_path(source / "a.mp3")], destination, available_bytes=10)
    events: list[str] = []
    real_rmdir = os.rmdir
    monkeypatch.setattr(os, "rmdir", lambda p: (events.append("rmdir"), real_rmdir(p))[1])

    def copy(src: Path, target: Path) -> None:
        events.append("write")
        target.write_bytes(src.read_bytes())

    result = copy_sequentially(plan, CancellationToken(), copy_file=copy)
    assert result.status == ExportStatus.COMPLETED
    assert events == ["rmdir", "write"]
    assert result.order_matches is True


# --- raw order check -----------------------------------------------------------


def fake_scandir(names: list[str]):
    return lambda _path: iter([SimpleNamespace(name=name) for name in names])


def test_order_check_matches_and_ignores_other_files() -> None:
    expected = ["001 a.mp3", "002 b.mp3", "003 c.mp3"]
    raw = ["notes.txt", "001 A.mp3", "002 b.mp3", "other.mp3", "003 c.mp3"]
    assert raw_order_matches("X", expected, scandir=fake_scandir(raw)) is True


def test_order_check_detects_moved_block_and_swaps_and_missing() -> None:
    expected = [f"{i:03d}.mp3" for i in range(1, 6)]
    moved = expected[2:] + expected[:2]
    swapped = ["001.mp3", "003.mp3", "002.mp3", "004.mp3", "005.mp3"]
    for raw in (moved, swapped, expected[:-1]):
        assert raw_order_matches("X", expected, scandir=fake_scandir(raw)) is False


def test_export_reports_order_mismatch(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "usb"
    source.mkdir()
    destination.mkdir()
    tracks = []
    for name in ("001.mp3", "002.mp3"):
        (source / name).write_bytes(b"x")
        tracks.append(Track.from_path(source / name))
    plan = build_export_plan(tracks, destination, available_bytes=10)
    real_scandir = os.scandir

    def reversed_scandir(path):
        with real_scandir(path) as entries:
            return iter(list(entries)[::-1])

    monkeypatch.setattr(
        usb_exporter, "raw_order_matches",
        lambda p, e: raw_order_matches(p, e, scandir=reversed_scandir),
    )
    result = copy_sequentially(plan, CancellationToken())
    assert result.status == ExportStatus.COMPLETED
    assert result.order_matches is False


# --- cancel / error cleanup ----------------------------------------------------


def test_cancel_removes_only_the_tracked_temp_file(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "usb"
    source.mkdir()
    destination.mkdir()
    (source / "a.mp3").write_bytes(b"1")
    (destination / "a.tmp").write_bytes(b"stale-unrelated")
    (destination / "keep.mp3.part").write_bytes(b"old-version-leftover")
    plan = build_export_plan([Track.from_path(source / "a.mp3")], destination, available_bytes=10)
    token = CancellationToken()
    used: list[str] = []

    def copy_then_cancel(_src: Path, target: Path) -> None:
        used.append(target.name)
        target.write_bytes(b"half")
        token.cancel()
        raise usb_exporter._Cancelled

    result = copy_sequentially(plan, token, copy_file=copy_then_cancel)
    assert result.status == ExportStatus.CANCELLED
    assert used == ["a.prt"]
    assert sorted(p.name for p in destination.iterdir()) == ["a.tmp", "keep.mp3.part"]


def test_temp_that_appears_during_exclusive_create_is_not_removed(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "usb"
    source.mkdir()
    destination.mkdir()
    (source / "a.mp3").write_bytes(b"1")
    plan = build_export_plan([Track.from_path(source / "a.mp3")], destination, available_bytes=10)

    def raced(_src: Path, target: Path) -> None:
        target.write_bytes(b"someone else")
        raise FileExistsError(target)

    result = copy_sequentially(plan, CancellationToken(), copy_file=raced)
    assert result.status == ExportStatus.FAILED
    assert (destination / "a.tmp").read_bytes() == b"someone else"
