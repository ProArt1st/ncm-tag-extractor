"""EBU R128 (ReplayGain 2.0) loudness and True Peak calculation & tagging.

Uses libsndfile (via ctypes, no NumPy required) for FLAC/MP3 decoding and
pyebur128 (libebur128, the same C engine as rsgain) for ITU-R BS.1770-4
loudness and 4x oversampled True Peak measurement.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import pyebur128
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TXXX, ID3NoHeaderError

from core.metadata import split_artist_value

REFERENCE_LOUDNESS_LUFS = -18.0
SUPPORTED_AUDIO_EXTS = {".flac", ".mp3"}

TAG_TRACK_GAIN = "REPLAYGAIN_TRACK_GAIN"
TAG_TRACK_PEAK = "REPLAYGAIN_TRACK_PEAK"
TAG_ALBUM_GAIN = "REPLAYGAIN_ALBUM_GAIN"
TAG_ALBUM_PEAK = "REPLAYGAIN_ALBUM_PEAK"

_SFM_READ = 0x10
_READ_CHUNK_FRAMES = 65536


class _SFInfo(ctypes.Structure):
    _fields_ = [
        ("frames", ctypes.c_int64),
        ("samplerate", ctypes.c_int),
        ("channels", ctypes.c_int),
        ("format", ctypes.c_int),
        ("sections", ctypes.c_int),
        ("seekable", ctypes.c_int),
    ]


_SNDFILE_LIB: ctypes.CDLL | None = None


def _find_libsndfile_paths() -> list[Path]:
    """Locate bundled libsndfile shared library across source & PyInstaller modes."""
    search_dirs: list[Path] = []

    try:
        import _soundfile_data  # type: ignore[import-not-found]

        for p in getattr(_soundfile_data, "__path__", []):
            search_dirs.append(Path(p))
    except Exception:
        pass

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        search_dirs.append(Path(meipass) / "_soundfile_data")

    if sys.platform == "win32":
        exts = (".dll",)
    elif sys.platform == "darwin":
        exts = (".dylib",)
    else:
        exts = (".so",)

    candidates: list[Path] = []
    seen: set[Path] = set()
    for d in search_dirs:
        if not d.is_dir():
            continue
        for entry in sorted(d.iterdir()):
            if not entry.is_file():
                continue
            name_low = entry.name.lower()
            if "sndfile" in name_low and any(ext in name_low for ext in exts):
                rp = entry.resolve()
                if rp not in seen:
                    seen.add(rp)
                    candidates.append(rp)
    return candidates


def _get_libsndfile() -> ctypes.CDLL:
    """Load and configure libsndfile via ctypes (cached singleton)."""
    global _SNDFILE_LIB
    if _SNDFILE_LIB is not None:
        return _SNDFILE_LIB

    lib: ctypes.CDLL | None = None
    last_err: Exception | None = None

    for candidate in _find_libsndfile_paths():
        try:
            lib = ctypes.CDLL(str(candidate))
            break
        except OSError as exc:
            last_err = exc

    if lib is None:
        sys_lib = ctypes.util.find_library("sndfile")
        if sys_lib:
            try:
                lib = ctypes.CDLL(sys_lib)
            except OSError as exc:
                last_err = exc

    if lib is None:
        detail = f" ({last_err})" if last_err else ""
        raise RuntimeError(f"无法加载 libsndfile 音频解码库{detail}，请确认已安装 soundfile 依赖。")

    lib.sf_open.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(_SFInfo)]
    lib.sf_open.restype = ctypes.c_void_p
    if hasattr(lib, "sf_wchar_open"):
        lib.sf_wchar_open.argtypes = [ctypes.c_wchar_p, ctypes.c_int, ctypes.POINTER(_SFInfo)]
        lib.sf_wchar_open.restype = ctypes.c_void_p
    lib.sf_readf_double.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_double), ctypes.c_int64]
    lib.sf_readf_double.restype = ctypes.c_int64
    lib.sf_close.argtypes = [ctypes.c_void_p]
    lib.sf_close.restype = ctypes.c_int
    if hasattr(lib, "sf_strerror"):
        lib.sf_strerror.argtypes = [ctypes.c_void_p]
        lib.sf_strerror.restype = ctypes.c_char_p

    _SNDFILE_LIB = lib
    return lib


@dataclass
class TrackAnalysis:
    """Single-track EBU R128 measurement result."""

    path: Path
    loudness_lufs: float | None
    track_gain_db: float
    track_peak: float
    ebur128_state: pyebur128.R128State


def format_gain(gain_db: float) -> str:
    """Format ReplayGain value matching rsgain (e.g. '-14.17 dB', '+1.25 dB')."""
    if abs(gain_db) < 0.005:
        gain_db = 0.0
    return f"{gain_db:+.2f} dB"


def format_peak(peak: float) -> str:
    """Format linear peak value matching rsgain (6 decimal places, e.g. '1.176041')."""
    return f"{max(0.0, peak):.6f}"


def _clean_loudness(value: float) -> float | None:
    """Return finite loudness in LUFS, or None for silent / ungated audio."""
    if not math.isfinite(value) or value <= -70.0:
        return None
    return value


def analyze_track(path: Path) -> TrackAnalysis:
    """Decode an audio file once with libsndfile and measure EBU R128 + True Peak."""
    lib = _get_libsndfile()
    info = _SFInfo()

    if sys.platform == "win32" and hasattr(lib, "sf_wchar_open"):
        handle = lib.sf_wchar_open(str(path), _SFM_READ, ctypes.byref(info))
    else:
        handle = lib.sf_open(os.fsencode(path), _SFM_READ, ctypes.byref(info))

    if not handle:
        err_detail = ""
        if hasattr(lib, "sf_strerror"):
            raw_msg = lib.sf_strerror(None)
            if raw_msg:
                err_detail = f": {raw_msg.decode('utf-8', errors='replace')}"
        raise ValueError(f"无法解码音频文件 {path.name}{err_detail}")

    try:
        if info.channels <= 0 or info.samplerate <= 0:
            raise ValueError(f"无效音频参数 (ch={info.channels}, sr={info.samplerate}): {path.name}")

        mode = pyebur128.MeasurementMode.MODE_I | pyebur128.MeasurementMode.MODE_TRUE_PEAK
        state = pyebur128.R128State(info.channels, info.samplerate, mode)

        buf = (ctypes.c_double * (_READ_CHUNK_FRAMES * info.channels))()
        mv = memoryview(buf)

        while True:
            read_frames = lib.sf_readf_double(handle, buf, _READ_CHUNK_FRAMES)
            if read_frames <= 0:
                break
            state.add_frames(mv[: read_frames * info.channels], read_frames)
    finally:
        lib.sf_close(handle)

    raw_loudness = float(pyebur128.get_loudness_global(state))
    loudness = _clean_loudness(raw_loudness)
    track_gain_db = (REFERENCE_LOUDNESS_LUFS - loudness) if loudness is not None else 0.0
    track_peak = max(float(pyebur128.get_true_peak(state, ch)) for ch in range(info.channels))
    if not math.isfinite(track_peak) or track_peak < 0.0:
        track_peak = 0.0

    return TrackAnalysis(
        path=path,
        loudness_lufs=loudness,
        track_gain_db=track_gain_db,
        track_peak=track_peak,
        ebur128_state=state,
    )


def _normalize_artist_list(values: Sequence[str]) -> tuple[str, str]:
    """Normalize artist list to (display_text, normalized_key)."""
    parts: list[str] = []
    for raw in values:
        for piece in split_artist_value(raw):
            if piece:
                parts.append(piece)
    if not parts:
        return "", ""
    display = "; ".join(parts)
    norm = ";".join(p.strip().casefold() for p in parts)
    return display, norm


def read_album_group_info(path: Path) -> tuple[tuple[str, str] | None, str, str]:
    """Fast header-only metadata read to determine (album_key, display_artist, display_album).

    album_key is (normalized_album_artist, normalized_album) when album is present,
    or None if the file has no ALBUM tag (track-only ReplayGain).
    """
    ext = path.suffix.lower()
    album_vals: list[str] = []
    album_artist_vals: list[str] = []
    artist_vals: list[str] = []

    try:
        if ext == ".flac":
            audio = FLAC(path)
            for k, v_list in audio.items():
                ku = k.upper()
                if ku == "ALBUM":
                    album_vals.extend(str(v).strip() for v in v_list if str(v).strip())
                elif ku == "ALBUMARTIST":
                    album_artist_vals.extend(str(v).strip() for v in v_list if str(v).strip())
                elif ku == "ARTIST":
                    artist_vals.extend(str(v).strip() for v in v_list if str(v).strip())
        elif ext == ".mp3":
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                return None, "", ""
            for frame in tags.values():
                fid = frame.FrameID
                if fid not in {"TALB", "TPE2", "TPE1"}:
                    continue
                texts = (
                    [str(v).strip() for v in frame.text if str(v).strip()]
                    if hasattr(frame, "text") and isinstance(frame.text, list)
                    else ([str(frame.text).strip()] if getattr(frame, "text", None) else [])
                )
                if fid == "TALB":
                    album_vals.extend(texts)
                elif fid == "TPE2":
                    album_artist_vals.extend(texts)
                elif fid == "TPE1":
                    artist_vals.extend(texts)
        else:
            return None, "", ""
    except Exception:
        return None, "", ""

    album_display = " ".join(album_vals).strip()
    if not album_display:
        return None, "", ""

    artist_source = album_artist_vals if album_artist_vals else artist_vals
    artist_display, artist_norm = _normalize_artist_list(artist_source)
    album_norm = " ".join(album_display.split()).casefold()

    return (artist_norm, album_norm), artist_display, album_display


def write_replaygain_tags(
    path: Path,
    track_gain_db: float,
    track_peak: float,
    album_gain_db: float | None = None,
    album_peak: float | None = None,
    preserve_mtime: bool = False,
) -> None:
    """Write standard ReplayGain 2.0 tags in-place without disturbing other metadata."""
    st = path.stat() if preserve_mtime else None

    tags_to_write: dict[str, str] = {
        TAG_TRACK_GAIN: format_gain(track_gain_db),
        TAG_TRACK_PEAK: format_peak(track_peak),
    }
    if album_gain_db is not None and album_peak is not None:
        tags_to_write[TAG_ALBUM_GAIN] = format_gain(album_gain_db)
        tags_to_write[TAG_ALBUM_PEAK] = format_peak(album_peak)

    ext = path.suffix.lower()
    if ext == ".flac":
        audio = FLAC(path)
        target_upper = set(tags_to_write.keys())
        for existing_key in list(audio.keys()):
            if existing_key.upper() in target_upper:
                del audio[existing_key]
        for k, v in tags_to_write.items():
            audio[k] = [v]
        audio.save()
    elif ext == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()

        target_upper = set(tags_to_write.keys())
        for frame_key in list(tags.keys()):
            if frame_key.startswith("TXXX:"):
                frame = tags[frame_key]
                desc = getattr(frame, "desc", "")
                if str(desc).upper() in target_upper:
                    del tags[frame_key]

        for k, v in tags_to_write.items():
            tags.add(TXXX(encoding=3, desc=k, text=[v]))

        tags.save(path, v2_version=4)
    else:
        raise ValueError(f"不支持写入 ReplayGain 标签的格式: {path.suffix}")

    if st is not None:
        try:
            os.utime(path, (st.st_atime, st.st_mtime))
        except OSError:
            pass


def read_replaygain_tags(path: Path) -> dict[str, str]:
    """Read standard ReplayGain 2.0 tags from a FLAC or MP3 file header."""
    wanted = {TAG_TRACK_GAIN, TAG_TRACK_PEAK, TAG_ALBUM_GAIN, TAG_ALBUM_PEAK}
    found: dict[str, str] = {}
    ext = path.suffix.lower()
    try:
        if ext == ".flac":
            audio = FLAC(path)
            for k, v_list in audio.items():
                ku = k.upper()
                if ku in wanted and v_list:
                    found[ku] = str(v_list[0]).strip()
        elif ext == ".mp3":
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                return found
            for frame_key, frame in tags.items():
                if frame_key.startswith("TXXX:"):
                    desc = str(getattr(frame, "desc", "")).upper()
                    if desc in wanted and getattr(frame, "text", None):
                        found[desc] = str(frame.text[0]).strip()
    except Exception:
        pass
    return found


def process_replaygain_for_outputs(
    converted_outputs: Sequence[Path],
    cancel_check: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
    log_cb: Callable[[str, str], None] | None = None,
    preserve_all_mtime: bool = False,
    details_out: dict[str, Any] | None = None,
) -> tuple[int, int]:
    """Scan output directories for matching albums and compute/write ReplayGain 2.0 tags.

    Returns (updated_files_count, error_count).
    """

    def _log(msg: str, level: str = "info") -> None:
        if log_cb:
            log_cb(msg, level)

    def _is_cancelled() -> bool:
        return bool(cancel_check and cancel_check())

    # Deduplicate valid converted output files (.flac / .mp3)
    newly_converted: set[Path] = set()
    valid_outputs: list[Path] = []
    for p in converted_outputs:
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        if rp in newly_converted:
            continue
        if rp.is_file() and rp.suffix.lower() in SUPPORTED_AUDIO_EXTS:
            newly_converted.add(rp)
            valid_outputs.append(rp)

    if not valid_outputs:
        return 0, 0

    # Group newly converted files by output directory and (album_artist, album)
    target_albums_by_dir: dict[Path, set[tuple[str, str]]] = {}
    album_display_names: dict[tuple[Path, tuple[str, str]], tuple[str, str]] = {}
    standalone_tracks: list[Path] = []

    for out_path in valid_outputs:
        if _is_cancelled():
            return 0, 0
        key, artist_disp, album_disp = read_album_group_info(out_path)
        if key is None:
            standalone_tracks.append(out_path)
        else:
            out_dir = out_path.parent
            target_albums_by_dir.setdefault(out_dir, set()).add(key)
            album_display_names[(out_dir, key)] = (artist_disp, album_disp)

    # Flat scan (current directory level only) of each touched output directory
    album_groups: dict[tuple[Path, tuple[str, str]], list[Path]] = {}
    for out_dir, wanted_keys in target_albums_by_dir.items():
        if _is_cancelled():
            return 0, 0
        try:
            entries = sorted(out_dir.iterdir(), key=lambda x: x.name.casefold())
        except OSError as exc:
            _log(f"[ReplayGain] 扫描输出目录失败 ({out_dir}): {exc}", "warning")
            continue

        for entry in entries:
            if _is_cancelled():
                return 0, 0
            if not entry.is_file() or entry.suffix.lower() not in SUPPORTED_AUDIO_EXTS:
                continue
            key, artist_disp, album_disp = read_album_group_info(entry)
            if key is not None and key in wanted_keys:
                resolved_entry = entry.resolve()
                group_id = (out_dir, key)
                album_groups.setdefault(group_id, []).append(resolved_entry)
                if group_id not in album_display_names:
                    album_display_names[group_id] = (artist_disp, album_disp)

    total_tracks_to_analyze = sum(len(files) for files in album_groups.values()) + len(standalone_tracks)
    if total_tracks_to_analyze == 0:
        return 0, 0

    _log(
        f"[ReplayGain] 开始计算 EBU R128 响度增益 (True Peak): "
        f"共 {len(album_groups)} 个专辑 + {len(standalone_tracks)} 首无专辑单曲，合计 {total_tracks_to_analyze} 首",
        "info",
    )

    analyzed_count = 0
    updated_count = 0
    error_count = 0
    album_records: list[dict[str, Any]] = []
    standalone_records: list[dict[str, Any]] = []

    if progress_cb:
        progress_cb(0, total_tracks_to_analyze, "计算 ReplayGain 中...")

    # 1. Process matched albums (includes past files in the same output dir)
    for (out_dir, album_key), files in album_groups.items():
        if _is_cancelled():
            _log("[ReplayGain] 用户已取消响度计算", "warning")
            break

        artist_disp, album_disp = album_display_names.get((out_dir, album_key), ("", ""))
        label = f"{artist_disp} - {album_disp}" if artist_disp else album_disp

        # Deduplicate while preserving order
        seen_f: set[Path] = set()
        unique_files: list[Path] = []
        for f in files:
            if f not in seen_f:
                seen_f.add(f)
                unique_files.append(f)

        existing_count = sum(1 for f in unique_files if f not in newly_converted)
        extra_hint = f"，含目录已有 {existing_count} 首" if existing_count > 0 else ""

        analyses: list[TrackAnalysis] = []
        for f in unique_files:
            if _is_cancelled():
                break
            try:
                analysis = analyze_track(f)
                analyses.append(analysis)
            except Exception as exc:
                error_count += 1
                _log(f"[ReplayGain] 分析失败: {f.name} ({exc})", "warning")
            analyzed_count += 1
            if progress_cb:
                progress_cb(
                    analyzed_count,
                    total_tracks_to_analyze,
                    f"计算 ReplayGain ({analyzed_count}/{total_tracks_to_analyze}): {f.name}",
                )

        if _is_cancelled() or not analyses:
            continue

        # Compute EBU R128 Album Loudness using native libebur128 global_multiple
        if len(analyses) == 1:
            album_gain_db = analyses[0].track_gain_db
            album_peak = analyses[0].track_peak
        else:
            raw_album_loudness = float(
                pyebur128.get_loudness_global_multiple([a.ebur128_state for a in analyses])
            )
            album_loudness = _clean_loudness(raw_album_loudness)
            album_gain_db = (
                (REFERENCE_LOUDNESS_LUFS - album_loudness) if album_loudness is not None else 0.0
            )
            album_peak = max(a.track_peak for a in analyses)

        album_written = 0
        album_tracks_info: list[dict[str, Any]] = []
        for a in analyses:
            is_past_file = a.path not in newly_converted
            try:
                write_replaygain_tags(
                    a.path,
                    track_gain_db=a.track_gain_db,
                    track_peak=a.track_peak,
                    album_gain_db=album_gain_db,
                    album_peak=album_peak,
                    preserve_mtime=(preserve_all_mtime or is_past_file),
                )
                album_written += 1
                updated_count += 1
                album_tracks_info.append({
                    "path": str(a.path),
                    "name": a.path.name,
                    "existing_in_output_dir": is_past_file,
                    "track_gain": format_gain(a.track_gain_db),
                    "track_peak": format_peak(a.track_peak),
                })
                past_tag = " [目录已有]" if is_past_file else ""
                _log(
                    f"  [ReplayGain] {a.path.name}{past_tag} -> "
                    f"单曲 {format_gain(a.track_gain_db)} (峰值 {format_peak(a.track_peak)})",
                    "info",
                )
            except Exception as exc:
                error_count += 1
                _log(f"[ReplayGain] 写入标签失败: {a.path.name} ({exc})", "warning")

        album_records.append({
            "output_dir": str(out_dir),
            "album_artist": artist_disp,
            "album": album_disp,
            "track_count": len(unique_files),
            "existing_count": existing_count,
            "album_gain": format_gain(album_gain_db),
            "album_peak": format_peak(album_peak),
            "tracks": album_tracks_info,
        })

        _log(
            f"[ReplayGain] 专辑「{label}」({album_written}/{len(unique_files)} 首{extra_hint}) -> "
            f"专辑增益 {format_gain(album_gain_db)} (峰值 {format_peak(album_peak)})",
            "success",
        )

    # 2. Process standalone tracks without an ALBUM tag (Track Gain only)
    for f in standalone_tracks:
        if _is_cancelled():
            _log("[ReplayGain] 用户已取消响度计算", "warning")
            break
        try:
            a = analyze_track(f)
            write_replaygain_tags(
                a.path,
                track_gain_db=a.track_gain_db,
                track_peak=a.track_peak,
                album_gain_db=None,
                album_peak=None,
                preserve_mtime=preserve_all_mtime,
            )
            updated_count += 1
            standalone_records.append({
                "path": str(a.path),
                "name": a.path.name,
                "track_gain": format_gain(a.track_gain_db),
                "track_peak": format_peak(a.track_peak),
            })
            _log(
                f"[ReplayGain] 单曲(无专辑) {a.path.name} -> "
                f"单曲 {format_gain(a.track_gain_db)} (峰值 {format_peak(a.track_peak)})",
                "success",
            )
        except Exception as exc:
            error_count += 1
            _log(f"[ReplayGain] 处理失败: {f.name} ({exc})", "warning")
        analyzed_count += 1
        if progress_cb:
            progress_cb(
                analyzed_count,
                total_tracks_to_analyze,
                f"计算 ReplayGain ({analyzed_count}/{total_tracks_to_analyze}): {f.name}",
            )

    if details_out is not None:
        details_out["albums"] = album_records
        details_out["standalone_tracks"] = standalone_records
        details_out["updated"] = updated_count
        details_out["errors"] = error_count

    return updated_count, error_count
