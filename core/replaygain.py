"""EBU R128 (ReplayGain 2.0) loudness and True Peak calculation & tagging."""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import av
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TXXX, ID3NoHeaderError

from core.metadata import split_artist_value

REFERENCE_LOUDNESS_LUFS = -18.0
SUPPORTED_AUDIO_EXTS = {".flac", ".mp3"}

TAG_TRACK_GAIN = "REPLAYGAIN_TRACK_GAIN"
TAG_TRACK_PEAK = "REPLAYGAIN_TRACK_PEAK"
TAG_ALBUM_GAIN = "REPLAYGAIN_ALBUM_GAIN"
TAG_ALBUM_PEAK = "REPLAYGAIN_ALBUM_PEAK"


@dataclass
class TrackAnalysis:
    """Single-track EBU R128 measurement result."""

    path: Path
    loudness_lufs: float | None
    track_gain_db: float
    track_peak: float
    momentary_blocks: list[float]


def compute_integrated_loudness(momentary_blocks: Sequence[float]) -> float | None:
    """Compute ITU-R BS.1770-4 / EBU R128 integrated loudness from 400ms momentary blocks.

    Can be applied to a single track's blocks or the concatenation of all tracks'
    blocks in an album to obtain standard EBU R128 album loudness.
    """
    # Stage 1: Absolute gate (> -70.0 LUFS)
    abs_blocks = [m for m in momentary_blocks if m > -70.0]
    if not abs_blocks:
        return None

    z_abs = sum(10.0 ** ((m + 0.691) / 10.0) for m in abs_blocks) / len(abs_blocks)
    if z_abs <= 0.0:
        return None

    # Stage 2: Relative gate (-10.0 LU below Stage 1 loudness)
    gamma_r = -0.691 + 10.0 * math.log10(z_abs) - 10.0
    rel_blocks = [m for m in abs_blocks if m > gamma_r]
    if not rel_blocks:
        return None

    z_rel = sum(10.0 ** ((m + 0.691) / 10.0) for m in rel_blocks) / len(rel_blocks)
    if z_rel <= 0.0:
        return None

    return -0.691 + 10.0 * math.log10(z_rel)


def format_gain(gain_db: float) -> str:
    """Format ReplayGain value matching rsgain (e.g. '-14.17 dB', '+1.25 dB')."""
    if abs(gain_db) < 0.005:
        gain_db = 0.0
    return f"{gain_db:+.2f} dB"


def format_peak(peak: float) -> str:
    """Format linear peak value matching rsgain (6 decimal places, e.g. '1.176041')."""
    return f"{max(0.0, peak):.6f}"


def analyze_track(path: Path) -> TrackAnalysis:
    """Decode an audio file once with PyAV and compute EBU R128 loudness & 4x True Peak."""
    graph = av.filter.Graph()
    momentary_blocks: list[float] = []
    last_peak_db = -math.inf

    with av.open(str(path)) as container:
        if not container.streams.audio:
            raise ValueError(f"未找到音频流: {path.name}")

        stream = container.streams.audio[0]
        sr = stream.codec_context.sample_rate or 48000
        # ITU-R BS.1770-4 True Peak requires at least 4x oversampling (>= 192 kHz)
        tp_sr = sr * 4 if sr < 192000 else sr

        abuf = graph.add_abuffer(template=stream)
        asplit = graph.add("asplit", "2")

        # Branch 0: EBU R128 loudness (400ms momentary blocks emitted every 100ms)
        ebur = graph.add("ebur128", "metadata=1")
        sink_ebur = graph.add("abuffersink")

        # Branch 1: Unclipped float 4x oversampling -> exact 6-decimal True Peak
        aformat = graph.add("aformat", "sample_fmts=fltp")
        aresamp = graph.add("aresample", f"osr={tp_sr}:filter_size=48")
        astats = graph.add(
            "astats",
            "metadata=1:reset=0:measure_perchannel=none:measure_overall=Peak_level",
        )
        sink_peak = graph.add("abuffersink")

        abuf.link_to(asplit)
        asplit.link_to(ebur, 0, 0)
        ebur.link_to(sink_ebur)

        asplit.link_to(aformat, 1, 0)
        aformat.link_to(aresamp)
        aresamp.link_to(astats)
        astats.link_to(sink_peak)

        graph.configure()

        def drain() -> None:
            nonlocal last_peak_db
            while True:
                try:
                    out_frame = sink_ebur.pull()
                    md = out_frame.metadata
                    if md:
                        mv = md.get("lavfi.r128.M")
                        if mv is not None:
                            m = float(mv)
                            if not math.isnan(m) and not math.isinf(m):
                                momentary_blocks.append(m)
                except (av.BlockingIOError, av.EOFError):
                    break

            while True:
                try:
                    out_frame = sink_peak.pull()
                    md = out_frame.metadata
                    if md:
                        pv = md.get("lavfi.astats.Overall.Peak_level")
                        if pv is not None and pv != "-inf":
                            val = float(pv)
                            if not math.isnan(val) and not math.isinf(val):
                                last_peak_db = val
                except (av.BlockingIOError, av.EOFError):
                    break

        for frame in container.decode(stream):
            abuf.push(frame)
            drain()

        abuf.push(None)
        drain()

    loudness = compute_integrated_loudness(momentary_blocks)
    track_gain_db = (REFERENCE_LOUDNESS_LUFS - loudness) if loudness is not None else 0.0
    track_peak = (10.0 ** (last_peak_db / 20.0)) if last_peak_db > -math.inf else 0.0

    return TrackAnalysis(
        path=path,
        loudness_lufs=loudness,
        track_gain_db=track_gain_db,
        track_peak=track_peak,
        momentary_blocks=momentary_blocks,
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

        # Compute EBU R128 Album Loudness by combining all tracks' 400ms momentary blocks
        if len(analyses) == 1:
            album_gain_db = analyses[0].track_gain_db
            album_peak = analyses[0].track_peak
        else:
            combined_blocks: list[float] = []
            for a in analyses:
                combined_blocks.extend(a.momentary_blocks)
            album_loudness = compute_integrated_loudness(combined_blocks)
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
