from __future__ import annotations

import re
import sys
import time
from collections import defaultdict
from datetime import datetime
from typing import Any

import httpx

from urllib.parse import quote

NETEASE_TAGS_CACHE: dict[int | str, dict[str, str]] = {}
NETEASE_ALBUM_CACHE: dict[int | str, dict[str, Any]] = {}
COVER_IMAGE_CACHE: dict[str, bytes | None] = {}

HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}


def merge_bilingual_lyrics(lyric_text: str, tlyric_text: str) -> str:
    """Merge original and translated lyrics by millisecond timestamps, filtering empty lines."""
    if not lyric_text:
        return ""
    if not tlyric_text:
        return lyric_text

    pattern = re.compile(r"^\[(\d+):(\d+(?:\.\d+)?)]")

    def parse_lyric_lines(text: str) -> list[tuple[str, int, str]]:
        lines = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            match = pattern.match(line)
            if match:
                m = int(match.group(1))
                s_val = match.group(2)
                s_part, _, ms_part = s_val.partition(".")
                s = int(s_part)
                ms = int(ms_part[:3].ljust(3, "0")) if ms_part else 0
                time_ms = (m * 60 + s) * 1000 + ms
                content = line[match.end() :].strip()
                if not content:
                    continue
                timestamp_str = line[: match.end()]
                lines.append((timestamp_str, time_ms, content))
            else:
                tag_match = re.match(r"^\[([a-zA-Z]+):(.*)]", line)
                if tag_match:
                    lines.append((line, -1, ""))
                else:
                    lines.append(("", -2, line))
        return lines

    original_lines = parse_lyric_lines(lyric_text)
    translation_lines = parse_lyric_lines(tlyric_text)

    trans_map = defaultdict(list)
    for _, time_ms, content in translation_lines:
        if time_ms >= 0 and content:
            trans_map[time_ms].append(content)

    merged_lines = []
    for timestamp_str, time_ms, content in original_lines:
        if time_ms < 0:
            merged_lines.append(timestamp_str)
        elif time_ms == -2:
            merged_lines.append(content)
        else:
            merged_lines.append(f"{timestamp_str}{content}")
            if time_ms in trans_map:
                for trans_content in trans_map[time_ms]:
                    merged_lines.append(f"{timestamp_str}{trans_content}")
                del trans_map[time_ms]

    if trans_map:
        leftovers = sorted(
            [(t_str, t_ms, c) for t_str, t_ms, c in translation_lines if t_ms in trans_map],
            key=lambda x: x[1],
        )
        for t_str, t_ms, c in leftovers:
            merged_lines.append(f"{t_str}{c}")

    return "\n".join(merged_lines)


class NetEaseClient:
    """HTTP client for NetEase Cloud Music API powered by HTTPX."""

    def __init__(self, retries: int = 3, backoff: float = 1.5) -> None:
        self.retries = retries
        self.backoff = backoff
        self.client = httpx.Client(
            headers=HEADERS,
            timeout=5.0,
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=0, max_connections=10),
        )

    def fetch_json(self, url: str) -> dict[str, Any]:
        delay = self.backoff
        for attempt in range(self.retries):
            try:
                resp = self.client.get(url)
                if resp.status_code == 404:
                    raise httpx.HTTPStatusError("404 Not Found", request=resp.request, response=resp)
                resp.raise_for_status()
                return resp.json()
            except (httpx.HTTPError, OSError) as e:
                if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:
                    raise e
                if attempt == self.retries - 1:
                    raise e
                print(f"  [重试] 网络请求 ({attempt + 1}/{self.retries}): {e}", file=sys.stderr)
                time.sleep(delay)
                delay *= 1.5
        raise RuntimeError("Max retries exceeded")

    def search_music_id(self, title: str, artists: list[str] | None = None) -> int | str | None:
        """Search NetEase Cloud Music API by title and artists to find musicId."""
        if not title:
            return None
        query = title
        if artists:
            clean_artists = [a.strip() for a in artists if a.strip()]
            if clean_artists:
                query += " " + " ".join(clean_artists[:2])
        time.sleep(0.3)  # Anti-scraping delay
        url = f"http://music.163.com/api/search/get/web?s={quote(query)}&type=1&offset=0&limit=1"
        try:
            data = self.fetch_json(url)
            songs = data.get("result", {}).get("songs")
            if isinstance(songs, list) and songs:
                music_id = songs[0].get("id")
                if music_id:
                    print(f"  [网易云] 匹配 ID: {music_id} ({title})")
                    return music_id
        except Exception as e:
            print(f"Warning: NetEase search failed for query '{query}': {e}", file=sys.stderr)
        return None

    def download_image(self, url: str) -> bytes | None:
        if not url:
            return None
        url = url.partition("?")[0].strip()
        if url in COVER_IMAGE_CACHE:
            return COVER_IMAGE_CACHE[url]

        time.sleep(0.3)  # Anti-scraping delay
        delay = self.backoff
        for attempt in range(self.retries):
            try:
                resp = self.client.get(url, timeout=15.0)
                if resp.status_code == 404:
                    break
                resp.raise_for_status()
                data = resp.content
                COVER_IMAGE_CACHE[url] = data
                return data
            except (httpx.HTTPError, OSError) as e:
                if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:
                    break
                if attempt == self.retries - 1:
                    print(f"Warning: Failed to download cover image from {url}: {e}", file=sys.stderr)
                    break
                print(f"  [重试] 封面下载失败 (第 {attempt + 1}/{self.retries} 次尝试): {e}。将在 {delay} 秒后重试...", file=sys.stderr)
                time.sleep(delay)
                delay *= 2

        COVER_IMAGE_CACHE[url] = None
        return None

    def fetch_album_info(self, album_id: int | str) -> dict[str, Any]:
        """Fetch and cache authoritative album metadata (track counts, disc total, etc.)."""
        if not album_id:
            return {}
        if album_id in NETEASE_ALBUM_CACHE:
            return NETEASE_ALBUM_CACHE[album_id]

        time.sleep(0.3)  # Anti-scraping delay
        url = f"http://music.163.com/api/v1/album/{album_id}"
        try:
            data = self.fetch_json(url)
            album = data.get("album") or {}
            songs = data.get("songs") or album.get("songs") or []
            if not isinstance(songs, list):
                songs = []

            per_disc_count: dict[int, int] = defaultdict(int)
            per_disc_max_no: dict[int, int] = defaultdict(int)
            for s in songs:
                if not isinstance(s, dict):
                    continue
                d_val = 1
                raw_d = s.get("disc")
                if raw_d not in (None, ""):
                    try:
                        parsed_d = int(str(raw_d).strip())
                        if parsed_d >= 1:
                            d_val = parsed_d
                    except (ValueError, TypeError):
                        pass
                per_disc_count[d_val] += 1

                raw_no = s.get("no")
                if raw_no not in (None, ""):
                    try:
                        parsed_no = int(str(raw_no).strip())
                        if parsed_no > per_disc_max_no[d_val]:
                            per_disc_max_no[d_val] = parsed_no
                    except (ValueError, TypeError):
                        pass

            raw_size = album.get("size")
            album_size = 0
            if raw_size not in (None, ""):
                try:
                    parsed_size = int(raw_size)
                    if parsed_size > 0:
                        album_size = parsed_size
                except (ValueError, TypeError):
                    pass

            disc_total = max(per_disc_count.keys(), default=1)
            per_disc_tracks: dict[int, int] = {}
            for d_val, cnt in per_disc_count.items():
                per_disc_tracks[d_val] = max(cnt, per_disc_max_no.get(d_val, 0))

            if disc_total == 1:
                best_size = max(album_size, len(songs), per_disc_tracks.get(1, 0))
                if best_size > 0:
                    album_size = best_size
                    per_disc_tracks[1] = best_size
            elif album_size == 0 and songs:
                album_size = len(songs)

            album_artists = []
            for item in album.get("artists") or []:
                if isinstance(item, dict):
                    name = str(item.get("name") or "").strip()
                    if name:
                        album_artists.append(name)

            info: dict[str, Any] = {
                "size": album_size,
                "disc_total": disc_total,
                "per_disc_tracks": per_disc_tracks,
                "album_artists": ";".join(album_artists),
                "publish_time": album.get("publishTime"),
                "company": str(album.get("company") or "").strip(),
                "pic_url": str(album.get("picUrl") or "").strip(),
            }
            NETEASE_ALBUM_CACHE[album_id] = info
            return info
        except Exception as e:
            print(f"Warning: Failed to fetch album detail for album_id {album_id}: {e}", file=sys.stderr)
            NETEASE_ALBUM_CACHE[album_id] = {}
            return {}

    def fetch_tags(self, music_id: int | str, title: str | None = None) -> dict[str, str]:
        if not music_id:
            return {}
        if music_id in NETEASE_TAGS_CACHE:
            return dict(NETEASE_TAGS_CACHE[music_id])

        time.sleep(0.3)  # Anti-scraping delay
        url = f"http://music.163.com/api/song/detail?ids=[{music_id}]"
        try:
            data = self.fetch_json(url)
            songs = data.get("songs")
            if isinstance(songs, list) and songs:
                song = songs[0]
                tags: dict[str, str] = {}

                album = song.get("album") or {}
                album_id = album.get("id")
                album_info = self.fetch_album_info(album_id) if album_id else {}

                # Album Artist
                album_artists = []
                for item in album.get("artists") or []:
                    if isinstance(item, dict):
                        name = str(item.get("name") or "").strip()
                        if name:
                            album_artists.append(name)
                joined_album_artists = ";".join(album_artists) or str(album_info.get("album_artists") or "")
                if joined_album_artists:
                    tags["ALBUMARTIST"] = joined_album_artists

                # Publish Date
                publish_time = album.get("publishTime") or album_info.get("publish_time")
                if publish_time:
                    try:
                        dt = datetime.fromtimestamp(int(publish_time) / 1000.0)
                        tags["DATE"] = dt.strftime("%Y-%m-%d")
                    except (ValueError, TypeError):
                        pass

                # Disc Number (force >=1)
                song_name = song.get("name") or "未知"
                disc = song.get("disc")
                disc_val = 1
                if disc not in (None, ""):
                    try:
                        parsed_val = int(str(disc).strip())
                        if parsed_val < 1:
                            print(f"  [修正] 碟片号 {disc} -> 1 ({song_name})")
                            disc_val = 1
                        else:
                            disc_val = parsed_val
                    except (ValueError, TypeError):
                        pass

                # Track Number (force >=1)
                track_no = song.get("no")
                track_val: int | None = None
                if track_no not in (None, ""):
                    try:
                        parsed_track = int(str(track_no).strip())
                        if parsed_track < 1:
                            print(f"  [修正] 音轨号 {track_no} -> 1 ({song_name})")
                            track_val = 1
                        else:
                            track_val = parsed_track
                        tags["TRACKNUMBER"] = str(track_val)
                    except (ValueError, TypeError):
                        tags["TRACKNUMBER"] = str(track_no)

                # Track Total: prefer authoritative album detail API (fixes dirty album.size=0 in song/detail)
                disc_total = max(disc_val, int(album_info.get("disc_total") or 1))
                per_disc_tracks = album_info.get("per_disc_tracks") or {}
                resolved_total: int | None = None

                if disc_total > 1 and disc_val in per_disc_tracks and per_disc_tracks[disc_val] > 0:
                    resolved_total = int(per_disc_tracks[disc_val])
                elif album_info.get("size") and int(album_info["size"]) > 0:
                    resolved_total = int(album_info["size"])
                else:
                    raw_total = album.get("size")
                    if raw_total not in (None, ""):
                        try:
                            parsed_total = int(raw_total)
                            if parsed_total > 0:
                                resolved_total = parsed_total
                        except (ValueError, TypeError):
                            pass

                if resolved_total is None and (album.get("size") not in (None, "") or track_val is not None):
                    resolved_total = max(1, track_val or 1)
                elif resolved_total is not None and track_val is not None and resolved_total < track_val:
                    resolved_total = track_val

                if resolved_total is not None:
                    raw_song_size = album.get("size")
                    try:
                        if raw_song_size not in (None, "") and int(raw_song_size) != resolved_total:
                            print(f"  [修正] 总音轨数 {raw_song_size} -> {resolved_total} ({song_name})")
                    except (ValueError, TypeError):
                        pass
                    tags["TRACKTOTAL"] = str(resolved_total)

                tags["DISCNUMBER"] = str(disc_val)
                tags["DISCTOTAL"] = str(disc_total)

                # Publisher / Organization
                company = album.get("company") or album_info.get("company")
                if company and str(company).strip():
                    tags["ORGANIZATION"] = str(company).strip()

                # Album Cover URL
                pic_url = album.get("picUrl") or album_info.get("pic_url")
                if pic_url and str(pic_url).strip():
                    tags["COVER_URL"] = str(pic_url).strip()

                # Lyrics
                try:
                    lyric_url = f"http://music.163.com/api/song/lyric?id={music_id}&lv=-1&tv=-1"
                    lyric_data = self.fetch_json(lyric_url)
                    lrc = lyric_data.get("lrc", {}).get("lyric", "")
                    tlyric = lyric_data.get("tlyric", {}).get("lyric", "")
                    merged_lrc = merge_bilingual_lyrics(lrc, tlyric)
                    if merged_lrc:
                        tags["LYRICS"] = merged_lrc
                except Exception as e:
                    print(f"Warning: Failed to fetch lyrics for music_id {music_id}: {e}", file=sys.stderr)

                NETEASE_TAGS_CACHE[music_id] = tags
                return dict(tags)
            else:
                name_str = f"《{title}》" if title else ""
                print(f"  [提示] 歌曲{name_str}(ID: {music_id}) 在网易云已无版权或已下架，无法获取详细元数据。")
        except Exception as e:
            print(f"Error fetching NetEase tags for music_id {music_id}: {e}", file=sys.stderr)

        NETEASE_TAGS_CACHE[music_id] = {}
        return {}
