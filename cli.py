#!/usr/bin/env python3
"""Command-line interface for NCM Tag Extractor (headless, AI & script friendly)."""
from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import struct
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from mutagen.flac import FLAC
from mutagen.id3 import ID3, ID3NoHeaderError

from core.config import (
    format_config_mtime,
    get_default_config_path,
    load_config,
    parse_config_mtime,
    save_config,
)
from core.decoder import MODIFY_KEY, NCM_MAGIC, aes_ecb_decrypt
from core.metadata import extract_artists, get_audio_comments
from core.processor import BatchProcessor, iter_media_files
from core.replaygain import (
    SUPPORTED_AUDIO_EXTS,
    process_replaygain_for_outputs,
    read_replaygain_tags,
)

APP_VERSION = "1.1.2"

CLI_SUBCOMMANDS = {"convert", "replaygain", "rg", "inspect"}
CLI_TOP_FLAGS = {"-h", "--help", "-V", "--version"}


def _configure_stdio() -> None:
    """Ensure UTF-8 output on Windows and non-UTF8 terminals."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def should_use_cli(argv: Sequence[str] | None = None) -> bool:
    """Return True if argv invokes a CLI subcommand or top-level CLI flag."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return False
    first = args[0]
    return first in CLI_SUBCOMMANDS or first in CLI_TOP_FLAGS


def _read_ncm_header_meta(path: Path) -> dict[str, Any]:
    """Read embedded JSON metadata from an NCM file without decrypting audio payload."""
    with path.open("rb") as f:
        magic = f.read(8)
        if magic != NCM_MAGIC:
            raise ValueError("不是有效的 NCM 文件")
        f.seek(2, 1)
        key_len_raw = f.read(4)
        if len(key_len_raw) < 4:
            return {}
        key_len = struct.unpack("<I", key_len_raw)[0]
        f.seek(key_len, 1)
        meta_len_raw = f.read(4)
        if len(meta_len_raw) < 4:
            return {}
        meta_len = struct.unpack("<I", meta_len_raw)[0]
        if meta_len == 0:
            return {}
        raw_meta = f.read(meta_len)

    meta_data = bytes(b ^ 0x63 for b in raw_meta)
    payload = base64.b64decode(meta_data[22:])
    text = aes_ecb_decrypt(payload, MODIFY_KEY).decode("utf-8", errors="replace")
    prefix, _, body = text.partition(":")
    obj = json.loads(body) if body else {}
    if prefix == "dj" and isinstance(obj, dict):
        obj = obj.get("mainMusic", {})
    return obj if isinstance(obj, dict) else {}


def _inspect_single_file(path: Path) -> dict[str, Any]:
    """Inspect metadata and ReplayGain tags for a single .ncm / .flac / .mp3 file."""
    rp = path.resolve()
    ext = rp.suffix.lower().lstrip(".")
    info: dict[str, Any] = {
        "path": str(rp),
        "name": rp.name,
        "ext": ext,
        "size_bytes": rp.stat().st_size,
        "mtime": format_config_mtime(rp.stat().st_mtime),
    }

    if ext == "ncm":
        meta = _read_ncm_header_meta(rp)
        info.update({
            "format": str(meta.get("format") or "").lower() or None,
            "music_id": meta.get("musicId"),
            "title": str(meta.get("musicName") or "") or None,
            "artists": extract_artists(meta),
            "album": str(meta.get("album") or "") or None,
            "replaygain": {},
        })
        return info

    if ext == "flac":
        audio = FLAC(rp)
        tags: dict[str, list[str]] = {}
        for k, v_list in audio.items():
            tags.setdefault(k.upper(), []).extend(str(v) for v in v_list)
        lyrics_vals = tags.get("LYRICS", [])
        info.update({
            "title": (tags.get("TITLE") or [None])[0],
            "artists": tags.get("ARTIST", []),
            "album_artists": tags.get("ALBUMARTIST", []),
            "album": (tags.get("ALBUM") or [None])[0],
            "date": (tags.get("DATE") or [None])[0],
            "track_number": (tags.get("TRACKNUMBER") or [None])[0],
            "track_total": (tags.get("TRACKTOTAL") or [None])[0],
            "disc_number": (tags.get("DISCNUMBER") or [None])[0],
            "disc_total": (tags.get("DISCTOTAL") or [None])[0],
            "organization": (tags.get("ORGANIZATION") or [None])[0],
            "has_lyrics": any(v.strip() for v in lyrics_vals),
            "has_cover": bool(audio.pictures),
            "replaygain": read_replaygain_tags(rp),
        })
        return info

    if ext == "mp3":
        try:
            id3 = ID3(rp)
        except ID3NoHeaderError:
            id3 = ID3()

        def _texts(fid: str) -> list[str]:
            vals: list[str] = []
            for frame in id3.getall(fid):
                t = getattr(frame, "text", None)
                if isinstance(t, list):
                    vals.extend(str(x) for x in t if str(x).strip())
                elif t is not None and str(t).strip():
                    vals.append(str(t))
            return vals

        trck = (_texts("TRCK") or [""])[0]
        t_no, _, t_tot = trck.partition("/")
        tpos = (_texts("TPOS") or [""])[0]
        d_no, _, d_tot = tpos.partition("/")
        uslt_frames = id3.getall("USLT")
        apic_frames = id3.getall("APIC")

        info.update({
            "title": (_texts("TIT2") or [None])[0],
            "artists": _texts("TPE1"),
            "album_artists": _texts("TPE2"),
            "album": (_texts("TALB") or [None])[0],
            "date": (_texts("TDRC") or _texts("TYER") or [None])[0],
            "track_number": t_no.strip() or None,
            "track_total": t_tot.strip() or None,
            "disc_number": d_no.strip() or None,
            "disc_total": d_tot.strip() or None,
            "organization": (_texts("TPUB") or [None])[0],
            "has_lyrics": any(str(getattr(fr, "text", "")).strip() for fr in uslt_frames),
            "has_cover": bool(apic_frames),
            "replaygain": read_replaygain_tags(rp),
        })
        return info

    raise ValueError(f"不支持查看的格式: .{ext}")


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _make_logger(as_json: bool, quiet: bool):
    """Return a log function that writes to stderr in --json mode, stdout otherwise."""
    stream = sys.stderr if as_json else sys.stdout

    def _log(msg: str, level: str = "info") -> None:
        if quiet and level not in {"error"}:
            return
        target = sys.stderr if (as_json or level in {"warning", "error"}) else stream
        prefix = {
            "info": "[信息]",
            "success": "[成功]",
            "warning": "[警告]",
            "error": "[错误]",
        }.get(level, "[信息]")
        print(f"{prefix} {msg}", file=target, flush=True)

    return _log


def _cmd_convert(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    quiet = bool(args.quiet)
    log = _make_logger(as_json=as_json, quiet=quiet)

    config_path = Path(args.config).expanduser().resolve() if args.config else get_default_config_path()
    cfg: dict[str, Any] = load_config(config_path) if args.use_config else {}

    # Resolve options (explicit CLI flags override config.json)
    enrich_netease = (
        False
        if args.offline
        else (bool(cfg.get("enrich_netease", True)) if args.use_config else True)
    )
    enable_replaygain = (
        False
        if args.no_replaygain
        else (bool(cfg.get("enable_replaygain", True)) if args.use_config else True)
    )
    recursive = (
        False
        if args.no_recursive
        else (bool(cfg.get("recursive", True)) if args.use_config else True)
    )
    sort_by = args.sort or (str(cfg.get("sort_by") or "name") if args.use_config else "name")
    tz_mode = args.tz or (str(cfg.get("mtime_tz") or "local") if args.use_config else "local")
    is_utc = tz_mode == "utc"
    only_failed = bool(args.only_failed) or (
        bool(cfg.get("only_process_failed", False)) if (args.use_config and not args.paths) else False
    )
    auto_update_mtime = bool(args.update_mtime) or (
        bool(cfg.get("auto_update_mtime", False)) if args.use_config else False
    )

    output_dir_str = args.output
    if output_dir_str is None and args.use_config:
        cfg_out = str(cfg.get("output_dir") or "").strip()
        output_dir_str = cfg_out or None
    output_dir = Path(output_dir_str).expanduser().resolve() if output_dir_str else None

    after_str = args.after
    if after_str is None and args.use_config and bool(cfg.get("enable_mtime_filter", False)):
        cfg_after = str(cfg.get("process_after_mtime") or "").strip()
        after_str = cfg_after or None

    cutoff_ts: float | None = None
    if after_str:
        try:
            cutoff_ts = parse_config_mtime(after_str, is_utc=is_utc)
        except ValueError as exc:
            log(f"时间参数无效: {exc}", "error")
            if as_json:
                _emit_json({"command": "convert", "error": str(exc)})
            return 2

    # Collect target files
    files: list[Path] = []
    fail_file = config_path.parent / "fail.json"

    if only_failed:
        if not fail_file.is_file():
            msg = f"未找到失败记录文件: {fail_file}"
            log(msg, "error")
            if as_json:
                _emit_json({"command": "convert", "error": msg, "total": 0})
            return 2
        try:
            raw_fail = json.loads(fail_file.read_text(encoding="utf-8"))
            if isinstance(raw_fail, list):
                for entry in raw_fail:
                    if isinstance(entry, dict) and entry.get("path"):
                        p = Path(entry["path"]).resolve()
                        if p.is_file():
                            files.append(p)
        except Exception as exc:
            msg = f"读取 {fail_file.name} 失败: {exc}"
            log(msg, "error")
            if as_json:
                _emit_json({"command": "convert", "error": msg, "total": 0})
            return 2

        if sort_by == "mtime":
            files.sort(key=lambda f: (f.stat().st_mtime, str(f).casefold()))
        elif sort_by == "mtime_desc":
            files.sort(key=lambda f: (-f.stat().st_mtime, str(f).casefold()))
        else:
            files.sort(key=lambda f: str(f).casefold())
    else:
        raw_inputs = list(args.paths or [])
        if not raw_inputs and args.use_config:
            raw_inputs = [str(p).strip() for p in cfg.get("input_dirs", []) if str(p).strip()]

        if not raw_inputs:
            msg = "请提供至少一个输入文件或文件夹路径（或搭配 --use-config / --only-failed 使用）。"
            log(msg, "error")
            if as_json:
                _emit_json({"command": "convert", "error": msg, "total": 0})
            return 2

        input_paths: list[Path] = []
        for raw_p in raw_inputs:
            p = Path(raw_p).expanduser().resolve()
            if not p.exists():
                msg = f"输入路径不存在: {raw_p}"
                log(msg, "error")
                if as_json:
                    _emit_json({"command": "convert", "error": msg, "total": 0})
                return 2
            input_paths.append(p)

        extensions = {".ncm", ".flac", ".mp3"} if enrich_netease else {".ncm"}
        files = iter_media_files(input_paths, recursive=recursive, extensions=extensions, sort_by=sort_by)

        if cutoff_ts is not None:
            files = [f for f in files if f.stat().st_mtime >= cutoff_ts]

    if not files:
        msg = "未找到符合条件的待处理文件。"
        log(msg, "warning")
        if as_json:
            _emit_json({
                "command": "convert",
                "dry_run": bool(args.dry_run),
                "total": 0,
                "success": 0,
                "failed": 0,
                "items": [],
                "failed_items": [],
            })
        return 2

    # Dry-run / precheck mode
    if args.dry_run:
        preview_items = [
            {
                "index": idx,
                "path": str(f.resolve()),
                "name": f.name,
                "ext": f.suffix.lower().lstrip("."),
                "mtime": format_config_mtime(f.stat().st_mtime, is_utc=is_utc),
                "size_bytes": f.stat().st_size,
            }
            for idx, f in enumerate(files, start=1)
        ]
        if as_json:
            _emit_json({
                "command": "convert",
                "dry_run": True,
                "total": len(preview_items),
                "output_dir": str(output_dir) if output_dir else None,
                "enrich_netease": enrich_netease,
                "enable_replaygain": enable_replaygain,
                "items": preview_items,
            })
        else:
            log(f"预检完成，共匹配 {len(preview_items)} 个文件:", "info")
            for item in preview_items:
                print(f"  {item['index']:>3}. [{item['ext'].upper():<4}] {item['mtime']}  {item['path']}")
        return 0

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)

    total_count = len(files)
    log(
        f"开始批量处理，共 {total_count} 个文件 "
        f"(联网补全: {'开' if enrich_netease else '关'}，ReplayGain: {'开' if enable_replaygain else '关'})",
        "info",
    )

    processor = BatchProcessor()
    processed_albums: dict[tuple[str, str], list[tuple[Path, int]]] = {}
    converted_outputs: list[Path] = []
    result_items: list[dict[str, Any]] = []
    failed_items: list[dict[str, Any]] = []
    checkpoint_mtime: float | None = None
    completed_count = 0

    for idx, file in enumerate(files, start=1):
        target_out_dir = output_dir if output_dir is not None else file.parent
        item_record: dict[str, Any] = {
            "index": idx,
            "source": str(file.resolve()),
            "name": file.name,
            "ext": file.suffix.lower().lstrip("."),
            "output": None,
            "status": "failed",
            "title": None,
            "artist": None,
            "album_artist": None,
            "album": None,
            "error": None,
        }

        try:
            ctx = contextlib.redirect_stdout(sys.stderr) if (as_json or quiet) else contextlib.nullcontext()
            with ctx:
                if file.suffix.lower() == ".ncm":
                    result = processor.decode_file(file, target_out_dir, enrich_netease)
                else:
                    result = processor.process_audio_file(file, target_out_dir, enrich_netease)

            tags = dict(result.netease_tags or {})
            if not tags and result.output.is_file():
                try:
                    file_tags = get_audio_comments(result.output.read_bytes(), result.ext)
                    for k, v in file_tags.items():
                        if k not in tags or not tags[k]:
                            tags[k] = v
                except Exception:
                    pass

            item_record["output"] = str(result.output.resolve())
            item_record["title"] = result.title or tags.get("TITLE") or None
            item_record["artist"] = result.artist or tags.get("ARTIST") or None
            item_record["album_artist"] = tags.get("ALBUMARTIST") or item_record["artist"]
            item_record["album"] = result.album or tags.get("ALBUM") or None

            if result.netease_attempted and result.netease_missing:
                missing_str = ", ".join(result.netease_missing)
                err_msg = f"网易云信息不全: {missing_str}"
                item_record["status"] = "failed"
                item_record["error"] = err_msg
                failed_items.append({
                    "path": str(file.resolve()),
                    "name": file.name,
                    "reason": err_msg,
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
                log(f"[{idx}/{total_count}] 元数据不全: {file.name} (缺失: {missing_str})", "warning")
            else:
                item_record["status"] = "success"
                completed_count += 1
                converted_outputs.append(result.output)

                file_mtime = file.stat().st_mtime
                checkpoint_mtime = file_mtime if checkpoint_mtime is None else max(checkpoint_mtime, file_mtime)

                album_name = result.album
                album_artist = (
                    result.netease_tags.get("ALBUMARTIST") if result.netease_tags else result.artist
                )
                disc_val = 1
                if result.netease_tags and "DISCNUMBER" in result.netease_tags:
                    try:
                        disc_val = int(result.netease_tags["DISCNUMBER"])
                    except Exception:
                        pass
                if album_name and album_artist:
                    album_key = (album_name.strip().upper(), album_artist.strip().upper())
                    processed_albums.setdefault(album_key, []).append((result.output, disc_val))

                log(f"[{idx}/{total_count}] 成功: {file.name} -> {result.output.name}", "success")

        except Exception as exc:
            err_msg = str(exc)
            item_record["status"] = "failed"
            item_record["error"] = err_msg
            failed_items.append({
                "path": str(file.resolve()),
                "name": file.name,
                "reason": err_msg,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
            log(f"[{idx}/{total_count}] 失败: {file.name} ({err_msg})", "error")

        result_items.append(item_record)

    # Multi-disc DISCTOTAL post-processing
    if processed_albums:
        log("正在校验与修正多碟片专辑 DISCTOTAL...", "info")
        try:
            if as_json or quiet:
                with contextlib.redirect_stdout(sys.stderr):
                    processor.post_process_albums(processed_albums)
            else:
                processor.post_process_albums(processed_albums)
        except Exception as exc:
            log(f"多碟片专辑修正异常: {exc}", "warning")

    # ReplayGain 2.0 post-processing
    rg_details: dict[str, Any] = {
        "enabled": enable_replaygain,
        "updated": 0,
        "errors": 0,
        "albums": [],
        "standalone_tracks": [],
    }
    if enable_replaygain and converted_outputs:
        try:
            rg_updated, rg_errors = process_replaygain_for_outputs(
                converted_outputs=converted_outputs,
                log_cb=log,
                details_out=rg_details,
            )
            log(
                f"[ReplayGain] 响度增益处理完成: 更新 {rg_updated} 首"
                + (f"，异常 {rg_errors} 首" if rg_errors > 0 else ""),
                "warning" if rg_errors > 0 else "success",
            )
        except Exception as exc:
            rg_details["errors"] = 1
            rg_details["error"] = str(exc)
            log(f"[ReplayGain] 响度计算异常: {exc}", "warning")

    # Manage fail.json unless --no-fail-file
    if not args.no_fail_file:
        if failed_items:
            try:
                fail_file.write_text(
                    json.dumps(failed_items, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                log(f"已保存 {len(failed_items)} 个失败项至 {fail_file}", "warning")
            except Exception as exc:
                log(f"保存 {fail_file.name} 失败: {exc}", "error")
        elif fail_file.is_file():
            try:
                fail_file.unlink()
                log("所有文件均处理成功，已自动清除 fail.json", "success")
            except Exception:
                pass

    # Update process_after_mtime checkpoint if requested
    updated_mtime_str: str | None = None
    if auto_update_mtime and checkpoint_mtime is not None:
        try:
            current_cfg = load_config(config_path)
            updated_mtime_str = format_config_mtime(checkpoint_mtime, is_utc=is_utc)
            current_cfg["process_after_mtime"] = updated_mtime_str
            save_config(config_path, current_cfg)
            log(f"已更新时间节点配置: {updated_mtime_str}", "info")
        except Exception as exc:
            log(f"更新时间节点失败: {exc}", "warning")

    log(
        f"任务完成。总计: {total_count}，成功: {completed_count}，失败: {len(failed_items)}",
        "success" if not failed_items else "warning",
    )

    if as_json:
        _emit_json({
            "command": "convert",
            "dry_run": False,
            "total": total_count,
            "success": completed_count,
            "failed": len(failed_items),
            "updated_mtime": updated_mtime_str,
            "replaygain": rg_details,
            "items": result_items,
            "failed_items": failed_items,
        })

    return 0 if (not failed_items and rg_details.get("errors", 0) == 0) else 1


def _cmd_replaygain(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    quiet = bool(args.quiet)
    log = _make_logger(as_json=as_json, quiet=quiet)

    input_paths: list[Path] = []
    for raw_p in args.paths:
        p = Path(raw_p).expanduser().resolve()
        if not p.exists():
            msg = f"输入路径不存在: {raw_p}"
            log(msg, "error")
            if as_json:
                _emit_json({"command": "replaygain", "error": msg, "input_count": 0})
            return 2
        input_paths.append(p)

    recursive = not bool(args.no_recursive)
    files = iter_media_files(input_paths, recursive=recursive, extensions=SUPPORTED_AUDIO_EXTS, sort_by="name")
    if not files:
        msg = "未找到任何 .flac 或 .mp3 文件。"
        log(msg, "warning")
        if as_json:
            _emit_json({"command": "replaygain", "input_count": 0, "updated": 0, "errors": 0, "albums": [], "standalone_tracks": []})
        return 2

    details: dict[str, Any] = {}
    updated, errors = process_replaygain_for_outputs(
        converted_outputs=files,
        log_cb=log,
        preserve_all_mtime=bool(args.preserve_mtime),
        details_out=details,
    )

    log(
        f"ReplayGain 处理完成: 更新 {updated} 首" + (f"，异常 {errors} 首" if errors > 0 else ""),
        "success" if errors == 0 else "warning",
    )

    if as_json:
        _emit_json({
            "command": "replaygain",
            "input_count": len(files),
            "updated": updated,
            "errors": errors,
            "albums": details.get("albums", []),
            "standalone_tracks": details.get("standalone_tracks", []),
        })

    return 0 if errors == 0 else 1


def _cmd_inspect(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    log = _make_logger(as_json=as_json, quiet=False)

    input_paths: list[Path] = []
    for raw_p in args.paths:
        p = Path(raw_p).expanduser().resolve()
        if not p.exists():
            msg = f"输入路径不存在: {raw_p}"
            log(msg, "error")
            if as_json:
                _emit_json({"command": "inspect", "error": msg, "count": 0, "files": []})
            return 2
        input_paths.append(p)

    recursive = not bool(args.no_recursive)
    files = iter_media_files(
        input_paths, recursive=recursive, extensions={".ncm", ".flac", ".mp3"}, sort_by="name"
    )
    if not files:
        msg = "未找到任何 .ncm / .flac / .mp3 文件。"
        log(msg, "warning")
        if as_json:
            _emit_json({"command": "inspect", "count": 0, "files": []})
        return 2

    results: list[dict[str, Any]] = []
    errors = 0
    for f in files:
        try:
            results.append(_inspect_single_file(f))
        except Exception as exc:
            errors += 1
            results.append({
                "path": str(f.resolve()),
                "name": f.name,
                "ext": f.suffix.lower().lstrip("."),
                "error": str(exc),
            })

    if as_json:
        _emit_json({
            "command": "inspect",
            "count": len(results),
            "errors": errors,
            "files": results,
        })
    else:
        for item in results:
            if item.get("error"):
                print(f"[错误] {item['name']}: {item['error']}", file=sys.stderr)
                continue
            artists = ", ".join(item.get("artists") or []) or "-"
            album_artists = ", ".join(item.get("album_artists") or []) or "-"
            album = item.get("album") or "-"
            title = item.get("title") or "-"
            rg = item.get("replaygain") or {}
            tg = rg.get("REPLAYGAIN_TRACK_GAIN", "-")
            tp = rg.get("REPLAYGAIN_TRACK_PEAK", "-")
            ag = rg.get("REPLAYGAIN_ALBUM_GAIN", "-")
            ap = rg.get("REPLAYGAIN_ALBUM_PEAK", "-")
            print(f"{item['name']} [{item['ext'].upper()}]")
            print(f"  曲名: {title} | 艺术家: {artists}")
            print(f"  专辑艺术家: {album_artists} | 专辑: {album}")
            if item["ext"] != "ncm":
                track_s = item.get("track_number") or "-"
                if item.get("track_total"):
                    track_s += f"/{item['track_total']}"
                disc_s = item.get("disc_number") or "-"
                if item.get("disc_total"):
                    disc_s += f"/{item['disc_total']}"
                lrc_s = "有" if item.get("has_lyrics") else "无"
                cov_s = "有" if item.get("has_cover") else "无"
                print(f"  音轨: {track_s} | 碟片: {disc_s} | 歌词: {lrc_s} | 封面: {cov_s}")
                print(f"  ReplayGain: 单曲 {tg} (峰值 {tp}) | 专辑 {ag} (峰值 {ap})")
            elif item.get("music_id"):
                print(f"  musicId: {item['music_id']} | 内嵌格式: {item.get('format') or '-'}")

    return 0 if errors == 0 else 1


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser with complete Chinese help."""
    epilog = """常用示例:
  # 转换目录中的 NCM 并补全网易云元数据 + ReplayGain 2.0 (输出 JSON 方便 AI 解析)
  %(prog)s convert ./tests -o ./output --json

  # 纯离线解密（不联网），且仅预检不修改文件
  %(prog)s convert ./tests --offline --dry-run

  # 按时间节点做增量转换，完成后自动更新 config.json 时间戳
  %(prog)s convert ./CloudMusic -o ./Music --after "2026-06-02 00:00:00" --update-mtime

  # 复用 config.json 里的设置执行转换
  %(prog)s convert --use-config

  # 单独为已有 FLAC/MP3 目录补算 ReplayGain 2.0（自动匹配同目录同专辑）
  %(prog)s replaygain ./output --json

  # 查看音频文件当前元数据与 ReplayGain 标签
  %(prog)s inspect ./output --json

提示:
  在 Linux 单文件 AppImage 或源码 main.py 中，不传子命令直接运行将启动图形界面 (GUI)。
  在 Windows 打包版中，双击主程序启动 GUI，终端/脚本/AI 请运行配套的 CLI 可执行文件。
"""
    parser = argparse.ArgumentParser(
        prog=prog,
        description="NCM Tag Extractor — 网易云 .ncm 音频解密、元数据补全与 ReplayGain 2.0 (EBU R128 + True Peak) 命令行工具",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-V", "--version",
        action="version",
        version=f"NCM Tag Extractor {APP_VERSION}",
        help="显示版本号并退出",
    )

    subparsers = parser.add_subparsers(
        title="可用子命令",
        dest="command",
        metavar="{convert,replaygain,inspect}",
    )

    # ---- convert ----
    p_convert = subparsers.add_parser(
        "convert",
        help="解密 .ncm / 补全 .flac .mp3 元数据，并自动计算 ReplayGain 2.0 响度增益",
        description=(
            "批量转换 .ncm 为 .flac/.mp3 并补全元数据（封面、歌词、艺术家、专辑等），\n"
            "完成后自动扫描输出目录当前层级匹配同“专辑艺术家 + 专辑”的历史曲目，\n"
            "使用 EBU R128 (-18 LUFS) 与 4x True Peak 计算单曲与专辑增益。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_convert.add_argument(
        "paths",
        nargs="*",
        help="待处理的文件或文件夹路径（可传多个；配合 --use-config 或 --only-failed 时可省略）",
    )
    p_convert.add_argument("-o", "--output", default=None, help="输出目录（省略则保存到源文件同目录）")
    p_convert.add_argument("--offline", action="store_true", help="纯离线解密（不联网补全网易云元数据；默认联网）")
    p_convert.add_argument("--no-replaygain", action="store_true", help="关闭 ReplayGain 2.0 响度计算（默认开启）")
    p_convert.add_argument("--no-recursive", action="store_true", help="不递归扫描子目录（默认递归）")
    p_convert.add_argument(
        "--sort",
        choices=["name", "mtime", "mtime_desc"],
        default=None,
        help="文件处理排序方式: name(文件名升序) / mtime(时间旧到新) / mtime_desc(时间新到旧)",
    )
    p_convert.add_argument(
        "--after",
        default=None,
        metavar="DATETIME",
        help='仅处理该时间及之后修改的文件，如 "2026-06-02 11:30:00"',
    )
    p_convert.add_argument(
        "--tz",
        choices=["local", "utc"],
        default=None,
        help="--after 的时间基准: local(本地时间) 或 utc(UTC时间)，默认 local",
    )
    p_convert.add_argument(
        "--update-mtime",
        action="store_true",
        help="转换完成后将最新文件修改时间自动回写到 config.json 的 process_after_mtime",
    )
    p_convert.add_argument("--only-failed", action="store_true", help="仅重试 fail.json 中记录的失败项")
    p_convert.add_argument(
        "--use-config",
        action="store_true",
        help="读取 config.json 作为默认参数（命令行显式传入的参数优先级更高）",
    )
    p_convert.add_argument("--config", default=None, help="指定 config.json 路径（默认程序同目录）")
    p_convert.add_argument("--no-fail-file", action="store_true", help="不读写或清理 fail.json")
    p_convert.add_argument("--dry-run", action="store_true", help="仅预检列出待处理文件，不实际执行转换")
    p_convert.add_argument(
        "--json",
        action="store_true",
        help="以结构化 JSON 输出最终结果至 stdout（进度日志输出至 stderr），适合脚本和 AI 解析",
    )
    p_convert.add_argument("-q", "--quiet", action="store_true", help="静默常规日志，仅输出错误与最终结果")
    p_convert.set_defaults(func=_cmd_convert)

    # ---- replaygain (alias: rg) ----
    p_rg = subparsers.add_parser(
        "replaygain",
        aliases=["rg"],
        help="单独为已有 .flac / .mp3 计算并写入 ReplayGain 2.0 (EBU R128 + True Peak) 标签",
        description=(
            "对指定的 .flac / .mp3 文件或目录计算标准 ReplayGain 2.0 响度增益（-18 LUFS + 4x True Peak），\n"
            "自动扫描文件所在输出目录当前层级，将同“专辑艺术家 + 专辑”的曲目合并计算专辑增益。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_rg.add_argument("paths", nargs="+", help="待计算的音频文件或文件夹路径（可传多个）")
    p_rg.add_argument("--no-recursive", action="store_true", help="不递归扫描输入子目录（默认递归）")
    p_rg.add_argument("--preserve-mtime", action="store_true", help="写入标签后保留所有音频文件的原修改时间")
    p_rg.add_argument("--json", action="store_true", help="以结构化 JSON 输出结果至 stdout（日志输出至 stderr）")
    p_rg.add_argument("-q", "--quiet", action="store_true", help="静默常规日志")
    p_rg.set_defaults(func=_cmd_replaygain)

    # ---- inspect ----
    p_inspect = subparsers.add_parser(
        "inspect",
        help="查看 .ncm / .flac / .mp3 的元数据与 ReplayGain 标签状态",
        description="快速读取文件头元数据（不解码音频流），输出曲名、艺术家、专辑、歌词/封面状态及 ReplayGain 标签。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_inspect.add_argument("paths", nargs="+", help="待查看的音频文件或文件夹路径（可传多个）")
    p_inspect.add_argument("--no-recursive", action="store_true", help="不递归扫描子目录（默认递归）")
    p_inspect.add_argument("--json", action="store_true", help="以结构化 JSON 输出结果至 stdout")
    p_inspect.set_defaults(func=_cmd_inspect)

    return parser


def main(argv: Sequence[str] | None = None, prog: str | None = None) -> int:
    _configure_stdio()
    if prog is None:
        appimage_path = os.environ.get("APPIMAGE")
        if appimage_path:
            prog = Path(appimage_path).name
    parser = build_parser(prog=prog)
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
