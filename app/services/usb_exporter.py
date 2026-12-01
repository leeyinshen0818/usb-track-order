"""Immutable USB export planning and strictly sequential file writing.

Per-track loudness gain is prepared in parallel into a local temporary folder,
but files are written to the USB drive one at a time in list order (FAT32
directory order matters to car stereos). Each file is written under a
temporary name with exactly the same UTF-16 length as its final name (only the
extension letters change), with exclusive creation, verified, then renamed.

Why the same length: on FAT32 a long name takes one directory slot per 13
UTF-16 characters. Renaming to a name that needs fewer slots makes Windows move
the entry and leave a gap that a later file fills, so car players (which play
in raw directory order) play it out of order. For the same reason an emptied
destination folder is removed and created again before writing: a folder whose
files were deleted keeps the deleted entries, and Windows reuses them after
filling the never-used space, which moves a whole block of songs to the end.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from app.models.track import Track
from app.services.loudness import (
    CancellationToken,
    CommandRunner,
    LoudnessCache,
    LoudnessMeasurement,
    compute_gain_db,
    discover_ffmpeg,
    failure_reason,
    fingerprint_file,
    gain_command,
    run_command,
)

__all__ = [
    "CancellationToken",
    "ExportPlan",
    "ExportProgress",
    "ExportResult",
    "ExportStatus",
    "ExportTrack",
    "ExportValidationError",
    "build_export_plan",
    "choose_temp_name",
    "copy_sequentially",
    "count_entries",
    "is_drive_root",
    "raw_order_matches",
    "recreate_if_empty",
    "temp_name_candidates",
    "used_folder_warning",
]

LOGGER = logging.getLogger("usb_track_order.export")

# Replacement letters for the extension, padded/cut to the extension's length.
TEMP_MARKERS = ("tmp", "prt", "wip", "new")
TEMP_FILL = "~"
RECREATE_ATTEMPTS = 30
RECREATE_DELAY_SECONDS = 0.1
PREPARE_WORKERS = 4
MAX_READY_FILES = 8
COPY_CHUNK_BYTES = 1024 * 1024


def _identity(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _name_key(name: str) -> str:
    return name.casefold()


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _match_case(marker: str, original: str) -> str:
    """Keep the extension's letter case so the 8.3 short-name need is unchanged."""

    if original.isupper():
        return marker.upper()
    if original.islower():
        return marker.lower()
    return "".join(
        ch.upper() if index < len(original) and original[index].isupper() else ch
        for index, ch in enumerate(marker)
    )


def temp_name_candidates(filename: str) -> Iterator[str]:
    """Yield temporary names with exactly the UTF-16 length of ``filename``.

    Only the extension letters are replaced (the last character when there is
    no extension), so the FAT long-name slot count never changes on rename.
    """

    stem, ext = os.path.splitext(filename)
    if len(ext) > 1:
        head, tail = stem + ".", ext[1:]
    else:
        head, tail = filename[:-1], filename[-1:]
    width = _utf16_len(tail)
    markers = [
        *TEMP_MARKERS,
        TEMP_FILL * width,
        *(TEMP_FILL * (width - 1) + digit for digit in "0123456789"),
    ]
    seen = {_name_key(tail)}
    for marker in markers:
        candidate = _match_case((marker + TEMP_FILL * width)[:width], tail)
        if _name_key(candidate) in seen:
            continue
        seen.add(_name_key(candidate))
        yield head + candidate


def choose_temp_name(
    destination: Path, filename: str, reserved: Set[str] = frozenset()
) -> str:
    """First same-length temporary name not on the USB and not a planned name."""

    for candidate in temp_name_candidates(filename):
        if _name_key(candidate) in reserved:
            continue
        if not os.path.lexists(destination / candidate):
            return candidate
    raise OSError(f'No free temporary name is available for "{filename}".')


def is_drive_root(path: str | Path) -> bool:
    folder = Path(path)
    return folder == Path(folder.anchor) or os.path.ismount(folder)


def count_entries(path: str | Path) -> int:
    with os.scandir(path) as entries:
        return sum(1 for _ in entries)


def used_folder_warning(path: str | Path) -> str | None:
    """Text for the confirm shown before copying into a non-empty folder."""

    if is_drive_root(path):
        return None
    try:
        count = count_entries(path)
    except OSError:
        return None
    if not count:
        return None
    noun = "file" if count == 1 else "files"
    return (
        f"This folder already has {count} {noun}. Copying into a used folder can "
        "make car players play songs in the wrong order. Delete the folder itself "
        "in Explorer first, or choose another folder."
    )


def recreate_if_empty(
    path: str | Path,
    *,
    attempts: int = RECREATE_ATTEMPTS,
    delay: float = RECREATE_DELAY_SECONDS,
) -> bool:
    """Remove an empty, non-root folder (rmdir only) and create it again.

    Returns True when the folder was recreated. Never deletes files: rmdir
    refuses a folder that is not empty. Raises OSError only when the folder was
    removed but could not be created again.
    """

    folder = Path(path)
    if is_drive_root(folder):
        return False
    try:
        if count_entries(folder):
            return False
        os.rmdir(folder)
    except OSError:
        return False  # in use or no longer empty: keep it as it is
    last_error: OSError | None = None
    for attempt in range(max(1, attempts)):
        try:
            os.mkdir(folder)
            LOGGER.info("Recreated empty destination folder %s", folder)
            return True
        except FileExistsError:
            return True
        except OSError as exc:  # e.g. delete still pending while Explorer looks
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(delay)
    raise OSError(
        "The empty destination folder was removed to reset its file order but "
        f"could not be created again:\n{folder}\n\nCreate it again in Explorer "
        "and retry."
    ) from last_error


def raw_order_matches(
    path: str | Path,
    expected: Sequence[str],
    *,
    scandir: Callable[[str | Path], Iterable[os.DirEntry[str]]] = os.scandir,
) -> bool:
    """True when the exported files appear in raw directory order as listed.

    Other files in the folder are ignored; only the presence and relative
    order of the exported names are compared.
    """

    wanted = [_name_key(name) for name in expected]
    wanted_set = set(wanted)
    iterator = scandir(path)
    try:
        found = [
            _name_key(entry.name)
            for entry in iterator
            if _name_key(entry.name) in wanted_set
        ]
    finally:
        close = getattr(iterator, "close", None)
        if close is not None:
            close()
    return found == wanted


class ExportValidationError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        required_bytes: int | None = None,
        available_bytes: int | None = None,
        collisions: Sequence[str] = (),
        missing_analysis: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.required_bytes = required_bytes
        self.available_bytes = available_bytes
        self.collisions = tuple(collisions)
        self.missing_analysis = tuple(missing_analysis)


@dataclass(frozen=True, slots=True)
class ExportTrack:
    source: Path
    filename: str
    size_bytes: int
    file_identity: tuple[int, int, int, int]
    source_key: str | None = None
    measurement: LoudnessMeasurement | None = None
    gain_db: float | None = None  # None = plain byte copy


@dataclass(frozen=True, slots=True)
class ExportPlan:
    destination: Path
    tracks: tuple[ExportTrack, ...]
    total_bytes: int
    target_lufs: float | None = None
    ffmpeg_path: str | None = None
    state_cache: LoudnessCache | None = None
    # "<filename> — <reason>" for tracks copied at original volume because
    # they have no measurement (only with allow_unmeasured=True).
    unmeasured: tuple[str, ...] = ()

    @property
    def normalized_count(self) -> int:
        return sum(1 for track in self.tracks if track.gain_db is not None)


class ExportStatus(Enum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ExportProgress:
    completed_count: int
    total_count: int
    current_filename: str
    copied_bytes: int
    total_bytes: int


@dataclass(frozen=True, slots=True)
class ExportResult:
    status: ExportStatus
    completed_count: int
    total_count: int
    copied_bytes: int
    failed_filename: str | None = None
    reason: str | None = None
    # After COMPLETED: whether the raw directory order matches the list
    # (None when it could not be read).
    order_matches: bool | None = None


def build_export_plan(
    tracks: Sequence[Track],
    destination: str | Path,
    *,
    available_bytes: int | None = None,
    target_lufs: float | None = None,
    state_cache: LoudnessCache | None = None,
    analysis_failures: Mapping[str, str] | None = None,
    ffmpeg_path: str | None = None,
    allow_unmeasured: bool = False,
) -> ExportPlan:
    """Validate sources, loudness data, space, and collisions before any write.

    With ``target_lufs`` set, every track needs a cached measurement. A track
    missing one blocks the export, unless ``allow_unmeasured`` is set: then it
    is a plain copy (original volume, same position) and is listed in
    ``ExportPlan.unmeasured``. Without ``target_lufs`` every track is a plain
    copy and FFmpeg is never looked up.
    """

    root = Path(destination)
    if not root.exists() or not root.is_dir():
        raise ExportValidationError(
            "The selected USB drive is unavailable or has been disconnected."
        )
    if not os.access(root, os.W_OK):
        raise ExportValidationError(
            "The selected USB drive is not writable with the current permissions."
        )
    if not tracks:
        raise ExportValidationError("No tracks are loaded for export.")
    if target_lufs is not None and state_cache is None:
        raise ValueError("A loudness cache is required when target_lufs is set.")

    snapshots: list[ExportTrack] = []
    target_names: set[str] = set()
    missing: list[str] = []
    for track in tracks:
        source = track.original_path
        try:
            current_identity = _identity(source)
        except OSError as exc:
            raise ExportValidationError(
                f'Source file no longer exists or cannot be read:\n{source}\n\n'
                "Reload the folder and try again."
            ) from exc
        if not source.is_file():
            raise ExportValidationError(
                f'Source is no longer a regular file:\n{source}\n\nReload the folder and try again.'
            )
        if not os.access(source, os.R_OK):
            raise ExportValidationError(f'Source file cannot be read:\n{source}')
        if track.file_identity is not None and current_identity != track.file_identity:
            raise ExportValidationError(
                f'Source file changed outside the application:\n{source}\n\n'
                "Reload the folder and try again."
            )
        target_key = _name_key(track.original_filename)
        if target_key in target_names:
            raise ExportValidationError(
                f'Duplicate destination filename in export list: "{track.original_filename}"'
            )
        target_names.add(target_key)

        source_key: str | None = None
        measurement: LoudnessMeasurement | None = None
        gain: float | None = None
        if target_lufs is not None:
            assert state_cache is not None
            try:
                source_key = fingerprint_file(source)
            except OSError as exc:
                raise ExportValidationError(
                    f"Source file cannot be read:\n{source}"
                ) from exc
            measurement = state_cache.get(source_key)
            if measurement is None:
                reason = (analysis_failures or {}).get(source_key, "not analyzed yet")
                missing.append(f"{track.original_filename} — {reason}")
            else:
                gain = compute_gain_db(measurement, target_lufs)
        snapshots.append(
            ExportTrack(
                source=source,
                filename=track.original_filename,
                size_bytes=current_identity[2],
                file_identity=current_identity,
                source_key=source_key,
                measurement=measurement,
                gain_db=gain,
            )
        )

    if missing and not allow_unmeasured:
        shown = "\n".join(missing[:15])
        if len(missing) > 15:
            shown += f"\n… and {len(missing) - 15} more"
        raise ExportValidationError(
            f"{len(missing)} track(s) have no loudness analysis, so they cannot be "
            "copied at the target loudness. Nothing was copied.\n\n"
            f"{shown}\n\n"
            "Wait for analysis to finish, or replace/remove the failing files and "
            "reload the folder.",
            missing_analysis=missing,
        )

    executable = ffmpeg_path
    if any(snapshot.gain_db is not None for snapshot in snapshots):
        executable = executable or discover_ffmpeg()
        if not executable:
            raise ExportValidationError(
                "FFmpeg was not found, so loudness gain cannot be applied."
            )

    try:
        existing = {_name_key(entry.name): entry.name for entry in root.iterdir()}
    except OSError as exc:
        raise ExportValidationError(
            "The selected USB drive could not be inspected. It may have been disconnected."
        ) from exc
    collisions: list[str] = []
    for snapshot in snapshots:
        if _name_key(snapshot.filename) in existing:
            collisions.append(existing[_name_key(snapshot.filename)])
    if collisions:
        shown = ", ".join(collisions[:10])
        if len(collisions) > 10:
            shown += f", and {len(collisions) - 10} more"
        raise ExportValidationError(
            f"Destination files already exist: {shown}", collisions=collisions
        )

    total_bytes = sum(snapshot.size_bytes for snapshot in snapshots)
    if available_bytes is None:
        try:
            available_bytes = shutil.disk_usage(root).free
        except OSError as exc:
            raise ExportValidationError(
                "Unable to read free space from the selected USB drive."
            ) from exc
    if total_bytes > available_bytes:
        raise ExportValidationError(
            "Not enough free space on the USB drive.",
            required_bytes=total_bytes,
            available_bytes=available_bytes,
        )
    return ExportPlan(
        root,
        tuple(snapshots),
        total_bytes,
        target_lufs,
        executable,
        state_cache if target_lufs is not None else None,
        tuple(missing),
    )


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #


class _Cancelled(Exception):
    pass


class _LinkedToken:
    """Cancelled when either the user or the export loop asks to stop."""

    def __init__(self, outer: CancellationToken) -> None:
        self._outer = outer
        self._inner = CancellationToken()

    def cancel(self) -> None:
        self._inner.cancel()

    @property
    def cancelled(self) -> bool:
        return self._outer.cancelled or self._inner.cancelled


@dataclass(frozen=True, slots=True)
class _Prepared:
    path: Path
    size_bytes: int
    output_key: str | None
    output_measurement: LoudnessMeasurement | None
    temporary: bool


def _prepare(
    plan: ExportPlan,
    index: int,
    snapshot: ExportTrack,
    temp_dir: Path | None,
    cancellation: _LinkedToken,
    run: CommandRunner,
) -> _Prepared:
    if snapshot.gain_db is None:
        output_measurement = snapshot.measurement
        return _Prepared(
            snapshot.source,
            snapshot.size_bytes,
            snapshot.source_key,
            output_measurement,
            temporary=False,
        )
    assert temp_dir is not None and plan.ffmpeg_path is not None
    assert snapshot.measurement is not None
    if cancellation.cancelled:
        raise _Cancelled
    if _identity(snapshot.source) != snapshot.file_identity:
        raise OSError("The source file changed or disappeared during export.")
    output = temp_dir / f"{index:05d}{snapshot.source.suffix.lower()}"
    try:
        result = run(
            gain_command(plan.ffmpeg_path, snapshot.source, output, snapshot.gain_db),
            cancellation,  # type: ignore[arg-type]
        )
        if result.cancelled or cancellation.cancelled:
            raise _Cancelled
        if result.returncode != 0:
            raise RuntimeError(
                "Applying loudness gain failed: "
                + failure_reason(result, "FFmpeg reported an error.")
            )
        if not output.is_file() or output.stat().st_size == 0:
            raise RuntimeError("FFmpeg did not create a valid output file.")
        if _identity(snapshot.source) != snapshot.file_identity:
            raise OSError("The source file changed while loudness gain was applied.")
        measured = snapshot.measurement
        output_measurement = LoudnessMeasurement(
            measured.integrated_lufs + snapshot.gain_db,
            measured.true_peak_dbtp + snapshot.gain_db,
        )
        return _Prepared(
            output,
            output.stat().st_size,
            fingerprint_file(output),
            output_measurement,
            temporary=True,
        )
    except BaseException:
        _unlink_quietly(output)
        raise


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _make_default_copy(
    cancellation: CancellationToken,
) -> Callable[[Path, Path], None]:
    def copy(source: Path, target: Path) -> None:
        """Exclusive-create copy that stops between chunks when cancelled."""

        with source.open("rb") as source_stream, target.open("xb") as target_stream:
            while True:
                if cancellation.cancelled:
                    raise _Cancelled
                chunk = source_stream.read(COPY_CHUNK_BYTES)
                if not chunk:
                    break
                target_stream.write(chunk)
            target_stream.flush()
            os.fsync(target_stream.fileno())

    return copy


def copy_sequentially(
    plan: ExportPlan,
    cancellation: CancellationToken,
    *,
    progress: Callable[[ExportProgress], None] | None = None,
    copy_file: Callable[[Path, Path], None] | None = None,
    command_runner: CommandRunner | None = None,
    temp_root: str | Path | None = None,
    max_workers: int = PREPARE_WORKERS,
    max_ready: int = MAX_READY_FILES,
) -> ExportResult:
    """Write one complete file at a time in the immutable snapshot order."""

    copy_operation = copy_file or _make_default_copy(cancellation)
    run = command_runner or run_command
    completed = 0
    copied_bytes = 0
    total_count = len(plan.tracks)
    prep_token = _LinkedToken(cancellation)
    temp_dir: Path | None = None
    if any(track.gain_db is not None for track in plan.tracks):
        temp_dir = Path(
            tempfile.mkdtemp(prefix="usb_track_order_export_", dir=temp_root)
        )
    executor = ThreadPoolExecutor(
        max_workers=max(1, max_workers), thread_name_prefix="export-prepare"
    )
    futures: dict[int, Future[_Prepared]] = {}
    next_submit = 0
    reserved = frozenset(_name_key(track.filename) for track in plan.tracks)

    def top_up(current: int) -> None:
        nonlocal next_submit
        while next_submit < total_count and next_submit < current + max(1, max_ready):
            futures[next_submit] = executor.submit(
                _prepare,
                plan,
                next_submit,
                plan.tracks[next_submit],
                temp_dir,
                prep_token,
                run,
            )
            next_submit += 1

    def await_prepared(index: int) -> _Prepared:
        future = futures.pop(index)
        while True:
            if cancellation.cancelled:
                raise _Cancelled
            try:
                return future.result(timeout=0.1)
            except FutureTimeoutError:
                continue

    def failed(snapshot: ExportTrack, reason: str) -> ExportResult:
        return ExportResult(
            ExportStatus.FAILED,
            completed,
            total_count,
            copied_bytes,
            snapshot.filename,
            reason,
        )

    def cancelled() -> ExportResult:
        return ExportResult(ExportStatus.CANCELLED, completed, total_count, copied_bytes)

    try:
        if plan.tracks:
            try:
                recreate_if_empty(plan.destination)
            except OSError as exc:
                return failed(plan.tracks[0], str(exc))
        for index, snapshot in enumerate(plan.tracks):
            if cancellation.cancelled:
                return cancelled()
            top_up(index)
            if not plan.destination.exists() or not plan.destination.is_dir():
                return failed(
                    snapshot,
                    "The USB destination folder is unavailable. The drive may have been disconnected.",
                )
            try:
                if _identity(snapshot.source) != snapshot.file_identity:
                    raise OSError("The source file changed or disappeared during export.")
            except OSError:
                return failed(
                    snapshot,
                    "The source file changed, disappeared, or can no longer be read.",
                )

            target = plan.destination / snapshot.filename
            if target.exists():
                return failed(
                    snapshot,
                    "A destination file appeared after export validation; it was not overwritten.",
                )
            try:
                temp = plan.destination / choose_temp_name(
                    plan.destination, snapshot.filename, reserved
                )
            except OSError as exc:
                return failed(snapshot, str(exc))
            if progress:
                progress(
                    ExportProgress(
                        completed,
                        total_count,
                        snapshot.filename,
                        copied_bytes,
                        plan.total_bytes,
                    )
                )
            try:
                prepared = await_prepared(index)
            except _Cancelled:
                return cancelled()
            except Exception as exc:
                return failed(snapshot, str(exc) or "The file could not be prepared.")

            try:
                free = shutil.disk_usage(plan.destination).free
            except OSError:
                free = None
            if free is not None and prepared.size_bytes > free:
                return failed(
                    snapshot,
                    "Not enough free space on the USB drive for this file "
                    f"({prepared.size_bytes:,} bytes needed, {free:,} available).",
                )

            copied = False
            try:
                copy_operation(prepared.path, temp)
                copied = True
                if _identity(snapshot.source) != snapshot.file_identity:
                    raise OSError("The source file changed while it was being copied.")
                if not temp.is_file() or temp.stat().st_size != prepared.size_bytes:
                    raise OSError(
                        "Destination file size does not match the source file size."
                    )
                if target.exists():
                    raise OSError(
                        "A destination file appeared during export; it was not overwritten."
                    )
                os.rename(temp, target)
            except _Cancelled:
                _unlink_quietly(temp)
                return cancelled()
            except Exception as exc:
                # FileExistsError from the exclusive create means the temp path
                # belongs to someone else: never remove it.
                if copied or not isinstance(exc, FileExistsError):
                    _unlink_quietly(temp)
                reason = (
                    "The USB destination folder is unavailable. The drive may have been disconnected."
                    if not plan.destination.exists()
                    else str(exc) or "The file could not be copied."
                )
                return failed(snapshot, reason)
            finally:
                if prepared.temporary:
                    _unlink_quietly(prepared.path)

            if (
                plan.state_cache is not None
                and prepared.output_key is not None
                and prepared.output_measurement is not None
            ):
                plan.state_cache.put(prepared.output_key, prepared.output_measurement)

            completed += 1
            copied_bytes += snapshot.size_bytes
            if progress:
                progress(
                    ExportProgress(
                        completed,
                        total_count,
                        snapshot.filename,
                        copied_bytes,
                        plan.total_bytes,
                    )
                )
        try:
            order_ok: bool | None = raw_order_matches(
                plan.destination, [track.filename for track in plan.tracks]
            )
        except OSError:
            order_ok = None
        if order_ok is False:
            LOGGER.warning("Raw directory order differs from the list in %s", plan.destination)
        return ExportResult(
            ExportStatus.COMPLETED,
            completed,
            total_count,
            copied_bytes,
            order_matches=order_ok,
        )
    finally:
        prep_token.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if plan.state_cache is not None:
            plan.state_cache.save()
