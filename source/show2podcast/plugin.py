#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Show2Podcast - Unmanic plugin

Turns the episodes of chosen TV shows into podcast episodes for Audiobookshelf (ABS),
one podcast per show. The video is never touched: the plugin only READS it (library
files are often hardlinked to seeding torrents) and writes a new audio file into the
podcast library.

A show is podcasted when any of these says so (the rest of the library is left alone):
  * Sonarr: the series has the tag "podcast" (Sonarr URL + API key in the settings)
  * a marker file ".podcast" in the show's folder (for libraries without Sonarr)
  * the show list in the settings

For every episode of such a show that has no podcast episode yet:
  * file test : queue it (answers only "yes" or nothing, never "no", so other
                plugins in the flow, like Bitrate Shrink, still get their say)
  * worker    : find the episode's metadata (Sonarr by air date or SxxEyy, else the
                .nfo that matches, which need not be the one beside the file), detect
                segment chapters, and write <podcast root>/<Show>/<date> - <title>.m4a
                with title, description, air date, season/episode, an embedded episode
                cover and chapters. The podcast folder also gets cover.jpg and an ABS
                metadata.json with the show's description (both only if missing).
  * post-proc : if the task changed nothing in the video, Unmanic is told not to copy
                it back over the original (that would break a hardlink).

Chapters, in order of preference (setting "chapter_mode", default auto):
  * chapters already in the video file (YouTube downloads often have them)
  * subtitle cues: "And now this", "our main story tonight" etc. (Last Week Tonight)
  * ad breaks: black frames that coincide with silence (The Daily Show)

Also runs standalone, as a dry run that writes nothing:
  python3 plugin.py "/library/tv/The Daily Show (1996)/Season 31"
  python3 plugin.py --chapters "/library/tv/The Daily Show (1996)/Season 31/<file>.mkv"
  (--sonarr-url / --sonarr-key / --show to say which shows are podcasted)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("Unmanic.Plugin.show2podcast")

JsonDict = Dict[str, Any]
RunnerData = Dict[str, Any]  # the dict Unmanic passes to (and expects back from) each runner
ChapterMode = Literal["auto", "embedded", "subtitles", "breaks", "off"]
AudioFormat = Literal["m4a", "mp3"]

VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm"})
SEASON_DIR = re.compile(r"^(season[\s._-]*\d+|s\d{1,3}|specials?)$", re.IGNORECASE)
YEAR_SUFFIX = re.compile(r"\s*\(\d{4}\)\s*$")
SE_RE = re.compile(r"\bS(\d{1,3})E(\d{1,4})\b", re.IGNORECASE)
ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
COMPACT_DATE_RE = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)")  # 20261201, as YouTube downloaders write
MONTHS: Tuple[str, ...] = ("january", "february", "march", "april", "may", "june", "july", "august",
                           "september", "october", "november", "december")
LONG_DATE_RE = re.compile(r"\b(" + "|".join(MONTHS) + r")\s+(\d{1,2}),?\s+(\d{4})\b", re.IGNORECASE)
RELEASE_TAGS = re.compile(r"\s*\[[^\]]*\]")
QUALITY_SUFFIX = re.compile(r"\s+\d{3,4}p(\s+(h264|h265|hevc|x264|x265|av1|vp9))?\s*$", re.IGNORECASE)
WINDOWS_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
SHOW_COVERS: Tuple[str, ...] = ("folder.jpg", "poster.jpg", "cover.jpg", "show.jpg", "folder.png", "poster.png")
SEASON_POSTER = re.compile(r"^season(\d+)-poster\.(jpg|jpeg|png)$", re.IGNORECASE)
EXPORTED_FILE = "exported.json"
PODCAST_METADATA = "metadata.json"

DEFAULT_DESCRIPTIONS = (
    "Last Week Tonight with John Oliver = John Oliver's weekly half-hour look at the week in news, politics "
    "and current events, built around one long main story.")

DEFAULTS: Dict[str, Any] = {
    "podcast_root": "/mnt/print/Podcasts",
    "sonarr_url": "http://sonarr:8989",
    "sonarr_api_key": "",
    "sonarr_tag": "podcast",
    "marker_file": ".podcast",
    "shows": "",
    "audio_format": "m4a",
    "audio_bitrate_kbps": 96,
    "chapter_mode": "auto",
    "min_part_seconds": 60,
    "embed_episode_cover": True,
    "write_podcast_metadata": True,
    "show_descriptions": DEFAULT_DESCRIPTIONS,
    "podcast_author": "",
    "aired_since": "",
    "metadata_wait_hours": 36,
}


# --------------------------------------------------------------------------
# Typed configuration
# --------------------------------------------------------------------------
def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _bool(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def normalise_show(name: str) -> str:
    """'The Daily Show (1996)' -> 'the daily show': folder names and settings compare equal."""
    return " ".join(YEAR_SUFFIX.sub("", name).casefold().split())


def parse_show_list(value: Any) -> Tuple[str, ...]:
    """One show per line (commas work too); blank lines dropped."""
    parts = re.split(r"[\n,;]", str(value or ""))
    return tuple(dict.fromkeys(normalise_show(p) for p in parts if p.strip()))


def parse_descriptions(value: Any) -> Dict[str, str]:
    """'Show = description' per line -> {normalised show: description}."""
    out: Dict[str, str] = {}
    for line in str(value or "").splitlines():
        show, sep, text = line.partition("=")
        if sep and show.strip() and text.strip():
            out[normalise_show(show)] = text.strip()
    return out


def parse_iso_date(value: Any) -> Optional[str]:
    """'2026-12-09' (or a longer timestamp starting with one) -> '2026-12-09'; anything else None."""
    m = re.match(r"^\s*(\d{4})-(\d{2})-(\d{2})", str(value or ""))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


@dataclass(frozen=True)
class Config:
    shows: Tuple[str, ...]
    podcast_root: str
    sonarr_url: str
    sonarr_api_key: str
    sonarr_tag: str
    marker_file: str
    audio_format: AudioFormat
    audio_bitrate_kbps: int
    chapter_mode: ChapterMode
    min_part_seconds: float
    embed_episode_cover: bool
    write_podcast_metadata: bool
    descriptions: Dict[str, str]
    podcast_author: str
    aired_since: Optional[str]
    metadata_wait_hours: float

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "Config":
        may_be_blank = ("aired_since", "podcast_author", "show_descriptions", "shows", "sonarr_api_key",
                        "sonarr_url", "sonarr_tag", "marker_file")

        def get(key: str) -> Any:
            value = raw.get(key)
            if value is None or (value == "" and key not in may_be_blank):
                return DEFAULTS[key]
            return value

        fmt = str(get("audio_format")).lower()
        mode = str(get("chapter_mode")).lower()
        return cls(
            shows=parse_show_list(get("shows")),
            podcast_root=str(get("podcast_root")).rstrip("/") or str(DEFAULTS["podcast_root"]),
            sonarr_url=str(get("sonarr_url") or "").strip().rstrip("/"),
            sonarr_api_key=str(get("sonarr_api_key") or "").strip(),
            sonarr_tag=str(get("sonarr_tag") or "").strip().casefold(),
            marker_file=os.path.basename(str(get("marker_file") or "").strip()),
            audio_format="mp3" if fmt == "mp3" else "m4a",
            audio_bitrate_kbps=max(32, min(320, int(_num(get("audio_bitrate_kbps"), 96)))),
            chapter_mode=mode if mode in ("auto", "embedded", "subtitles", "breaks", "off") else "auto",  # type: ignore[arg-type]
            min_part_seconds=max(0.0, _num(get("min_part_seconds"), 60)),
            embed_episode_cover=_bool(get("embed_episode_cover")),
            write_podcast_metadata=_bool(get("write_podcast_metadata")),
            descriptions=parse_descriptions(get("show_descriptions")),
            podcast_author=str(get("podcast_author") or "").strip(),
            aired_since=parse_iso_date(get("aired_since")),
            metadata_wait_hours=max(0.0, _num(get("metadata_wait_hours"), 36)),
        )

    def listed(self, show: str) -> bool:
        return normalise_show(show) in self.shows

    @property
    def use_sonarr(self) -> bool:
        return bool(self.sonarr_url and self.sonarr_api_key and self.sonarr_tag)

    def description_for(self, show: str) -> Optional[str]:
        return self.descriptions.get(normalise_show(show))


# --------------------------------------------------------------------------
# Settings (Unmanic UI). Falls back to DEFAULTS when run outside Unmanic.
# --------------------------------------------------------------------------
try:
    from unmanic.libs.unplugins.settings import PluginSettings  # type: ignore[import-not-found]

    class Settings(PluginSettings):  # type: ignore[misc]
        settings: Dict[str, Any] = dict(DEFAULTS)

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.form_settings: Dict[str, Dict[str, Any]] = {
                "podcast_root": {"label": "Podcast library folder inside Unmanic (one sub-folder per show is made)"},
                "sonarr_url": {"label": "Sonarr URL, as Unmanic reaches it (empty = don't ask Sonarr)"},
                "sonarr_api_key": {"label": "Sonarr API key (Sonarr: Settings -> General -> Security)"},
                "sonarr_tag": {"label": "Sonarr tag that marks a series for podcasting"},
                "marker_file": {"label": "...or a file with this name in the show's folder marks it (empty = off)"},
                "shows": {"label": "...or list shows here, one per line (the show folder name, year optional)",
                          "input_type": "textarea"},
                "audio_format": {
                    "label": "Audio format",
                    "input_type": "select",
                    "select_options": [{"value": "m4a", "label": "M4A (AAC)"}, {"value": "mp3", "label": "MP3"}],
                },
                "audio_bitrate_kbps": {"label": "Audio bitrate (kbps, stereo)"},
                "chapter_mode": {
                    "label": "Segment chapters",
                    "input_type": "select",
                    "select_options": [
                        {"value": "auto", "label": "Auto: from the file, else subtitle cues, else ad breaks"},
                        {"value": "embedded", "label": "Only chapters already in the video"},
                        {"value": "subtitles", "label": "Only subtitle cues"},
                        {"value": "breaks", "label": "Only ad breaks (black frames + silence)"},
                        {"value": "off", "label": "No chapters"},
                    ],
                },
                "min_part_seconds": {"label": "Ad breaks: merge parts shorter than this into the previous one (seconds)"},
                "embed_episode_cover": {"label": "Embed the episode thumbnail as the episode's cover"},
                "write_podcast_metadata": {"label": "Write the show's description into the podcast folder (metadata.json, only if missing)"},
                "show_descriptions": {"label": "Podcast descriptions for shows without a tvshow.nfo: 'Show = description', one per line",
                                      "input_type": "textarea"},
                "podcast_author": {"label": "Podcast author (empty = the show's studio, else the show name)"},
                "aired_since": {"label": "Only episodes aired on or after (YYYY-MM-DD, empty = all)"},
                "metadata_wait_hours": {"label": "Wait this many hours after the air date for an episode's .nfo before exporting it without one"},
            }

    HAVE_UNMANIC = True
except ImportError:  # standalone / dry-run
    HAVE_UNMANIC = False


def load_config(library_id: Optional[int] = None) -> Config:
    if not HAVE_UNMANIC:
        return Config.from_mapping(DEFAULTS)
    settings = Settings(library_id=library_id)
    return Config.from_mapping({key: settings.get_setting(key) for key in DEFAULTS})


def profile_dir() -> str:
    base: Optional[str] = os.environ.get("SHOW2PODCAST_PROFILE") or None
    if not base and HAVE_UNMANIC:
        try:
            base = Settings().get_profile_directory()
        except Exception:
            base = None
    return str(base or os.path.dirname(os.path.abspath(__file__)))


def plugin_version() -> str:
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "info.json"), "r", encoding="utf-8") as f:
            return str(json.load(f).get("version", "?"))
    except (OSError, ValueError, AttributeError):
        return "?"


# --------------------------------------------------------------------------
# What a video file is: show, season/episode, air date, title (from the path)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class EpisodeRef:
    show: str          # display name, year dropped: "The Daily Show"
    show_dir: str
    season: Optional[int]
    episode: Optional[int]
    aired: Optional[str]  # YYYY-MM-DD from the file name
    title: str            # from the file name, release tags dropped

    @property
    def number(self) -> Optional[str]:
        if self.season is None or self.episode is None:
            return None
        return f"S{self.season:02d}E{self.episode:02d}"

    @property
    def key(self) -> str:
        """Stable id of the episode, the same after Bitrate Shrink renames the video."""
        return f"{normalise_show(self.show)}|{self.number or self.aired or self.title.casefold()}"


def long_date(text: str) -> Optional[str]:
    m = LONG_DATE_RE.search(text)
    if not m:
        return None
    try:
        return date(int(m.group(3)), MONTHS.index(m.group(1).lower()) + 1, int(m.group(2))).isoformat()
    except ValueError:
        return None


def show_dir_of(video_path: str) -> str:
    parent = os.path.dirname(os.path.abspath(video_path))
    return os.path.dirname(parent) if SEASON_DIR.match(os.path.basename(parent)) else parent


def parse_episode_path(video_path: str) -> EpisodeRef:
    show_dir = show_dir_of(video_path)
    show = YEAR_SUFFIX.sub("", os.path.basename(show_dir)).strip()
    stem = os.path.splitext(os.path.basename(video_path))[0]
    se = SE_RE.search(stem)
    iso = ISO_DATE_RE.search(stem)
    compact = COMPACT_DATE_RE.search(stem)
    aired = (parse_iso_date(iso.group(0)) if iso else long_date(stem)
             or (parse_iso_date(f"{compact.group(1)}-{compact.group(2)}-{compact.group(3)}") if compact else None))

    clean = RELEASE_TAGS.sub("", stem).strip()
    parts = [p.strip() for p in clean.split(" - ")]
    keep: List[str] = []
    for i, part in enumerate(parts):
        if i == 0 and normalise_show(part) == normalise_show(show):
            continue
        if SE_RE.fullmatch(part) or ISO_DATE_RE.fullmatch(part):
            continue
        keep.append(part)
    title = QUALITY_SUFFIX.sub("", " - ".join(keep)).strip(" -")
    if SE_RE.fullmatch(title) or not title:
        title = aired or stem
    return EpisodeRef(show=show, show_dir=show_dir,
                      season=int(se.group(1)) if se else None, episode=int(se.group(2)) if se else None,
                      aired=aired, title=title)


# --------------------------------------------------------------------------
# Sonarr: which series are tagged for podcasting, and their show/episode metadata
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class SonarrSeries:
    id: int
    title: str
    folder: str           # last part of the series path, e.g. "The Daily Show (1996)"
    tags: frozenset[str]  # tag labels, casefolded
    overview: str
    network: str
    genres: Tuple[str, ...]
    poster: Optional[str]  # URL


@dataclass(frozen=True)
class SonarrEpisode:
    season: int
    episode: int
    title: str
    aired: Optional[str]
    overview: str
    image: Optional[str]  # URL of the episode still


class SonarrError(Exception):
    pass


SONARR_TTL = 600.0       # seconds a good answer is reused (the file test asks once per file)
SONARR_RETRY = 120.0     # seconds before asking again after a failure
_SONARR_CACHE: Dict[str, Tuple[float, Any]] = {}


def _sonarr_get(cfg: Config, path: str, query: Optional[Mapping[str, str]] = None) -> Any:
    url = cfg.sonarr_url + path + ("?" + urllib.parse.urlencode(query) if query else "")
    now = time.time()
    cached = _SONARR_CACHE.get(url)
    if cached and now < cached[0]:
        if isinstance(cached[1], SonarrError):
            raise cached[1]
        return cached[1]
    req = urllib.request.Request(url, headers={"X-Api-Key": cfg.sonarr_api_key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            data = json.loads(res.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        err = SonarrError(f"Sonarr {path}: {e}")
        _SONARR_CACHE[url] = (now + SONARR_RETRY, err)
        logger.warning("%s", err)
        raise err from e
    _SONARR_CACHE[url] = (now + SONARR_TTL, data)
    return data


def clean_text(value: Any) -> str:
    """Windows line ends and stray blanks out; paragraphs kept."""
    lines = [" ".join(line.split()) for line in str(value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _poster_url(cfg: Config, images: Any) -> Optional[str]:
    for image in images if isinstance(images, list) else []:
        if isinstance(image, dict) and image.get("coverType") == "poster":
            local = str(image.get("url") or "")
            if local.startswith("/"):
                return cfg.sonarr_url + local  # Sonarr's own copy (needs the API key)
            remote = str(image.get("remoteUrl") or "")
            if remote.startswith("http"):
                return remote
    return None


def sonarr_series(cfg: Config) -> List[SonarrSeries]:
    """Every series in Sonarr. Raises SonarrError when Sonarr can't be asked."""
    tags_raw = _sonarr_get(cfg, "/api/v3/tag")
    labels = {int(t["id"]): str(t.get("label") or "").casefold() for t in tags_raw
              if isinstance(t, dict) and "id" in t} if isinstance(tags_raw, list) else {}
    out: List[SonarrSeries] = []
    for raw in _sonarr_get(cfg, "/api/v3/series") or []:
        if not isinstance(raw, dict) or "id" not in raw:
            continue
        path = str(raw.get("path") or "").replace("\\", "/").rstrip("/")
        out.append(SonarrSeries(
            id=int(raw["id"]), title=str(raw.get("title") or ""), folder=path.rsplit("/", 1)[-1],
            tags=frozenset(labels.get(int(t), "") for t in raw.get("tags") or [] if str(t).isdigit()),
            overview=clean_text(raw.get("overview")), network=str(raw.get("network") or "").strip(),
            genres=tuple(str(g) for g in raw.get("genres") or [] if g), poster=_poster_url(cfg, raw.get("images"))))
    return out


def find_series(show_dir: str, series: Sequence[SonarrSeries]) -> Optional[SonarrSeries]:
    """The Sonarr series whose folder is this show folder (same name; year optional)."""
    folder = os.path.basename(os.path.normpath(show_dir))
    exact = [s for s in series if s.folder.casefold() == folder.casefold()]
    if exact:
        return exact[0]
    loose = [s for s in series if normalise_show(s.folder) == normalise_show(folder)]
    return loose[0] if len(loose) == 1 else None


def sonarr_episodes(cfg: Config, series_id: int) -> List[SonarrEpisode]:
    out: List[SonarrEpisode] = []
    for raw in _sonarr_get(cfg, "/api/v3/episode", {"seriesId": str(series_id), "includeImages": "true"}) or []:
        if not isinstance(raw, dict):
            continue
        image = next((str(i.get("remoteUrl")) for i in raw.get("images") or []
                      if isinstance(i, dict) and i.get("coverType") == "screenshot"
                      and str(i.get("remoteUrl") or "").startswith("http")), None)
        out.append(SonarrEpisode(season=int(_num(raw.get("seasonNumber"))), episode=int(_num(raw.get("episodeNumber"))),
                                 title=str(raw.get("title") or "").strip(), aired=parse_iso_date(raw.get("airDate")),
                                 overview=clean_text(raw.get("overview")), image=image))
    return out


def match_sonarr_episode(ref: "EpisodeRef", episodes: Sequence[SonarrEpisode]) -> Optional[SonarrEpisode]:
    """By SxxEyy when the file name has it, else by air date (one episode that day)."""
    if ref.number:
        return next((e for e in episodes if (e.season, e.episode) == (ref.season, ref.episode)), None)
    if ref.aired:
        same_day = [e for e in episodes if e.aired == ref.aired and e.season > 0]
        return same_day[0] if len(same_day) == 1 else None
    return None


@dataclass(frozen=True)
class Selection:
    selected: bool
    reason: str
    series: Optional[SonarrSeries] = None


def selection(show_dir: str, show: str, cfg: Config) -> Selection:
    """Is this show podcasted? Sonarr tag, marker file or the settings list; any one is enough.
    Sonarr being down doesn't unselect a show the other two select."""
    series: Optional[SonarrSeries] = None
    if cfg.use_sonarr:
        try:
            series = find_series(show_dir, sonarr_series(cfg))
        except SonarrError:
            series = None
        if series and cfg.sonarr_tag in series.tags:
            return Selection(True, f"Sonarr tag '{cfg.sonarr_tag}'", series)
    if cfg.marker_file and os.path.isfile(os.path.join(show_dir, cfg.marker_file)):
        return Selection(True, f"marker file {cfg.marker_file}", series)
    if cfg.listed(show):
        return Selection(True, "listed in the settings", series)
    return Selection(False, "not marked for podcasting", series)


# --------------------------------------------------------------------------
# Metadata from .nfo files (Kodi/Jellyfin/Sonarr format)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class EpisodeMeta:
    nfo_path: str
    title: str
    plot: str
    aired: Optional[str]
    season: Optional[int]
    episode: Optional[int]
    thumb: Optional[str]


@dataclass(frozen=True)
class ShowMeta:
    title: str
    description: str
    author: str
    genres: Tuple[str, ...]
    cover: Optional[str]
    language: str = "en"


def _text(root: ET.Element, tag: str) -> str:
    el = root.find(tag)
    return (el.text or "").strip() if el is not None and el.text else ""


def _int(text: str) -> Optional[int]:
    return int(text) if text.strip().isdigit() else None


def thumb_for(nfo_path: str) -> Optional[str]:
    stem = os.path.splitext(nfo_path)[0]
    for suffix in ("-thumb.jpg", "-thumb.png", ".jpg", ".png"):
        if os.path.isfile(stem + suffix):
            return stem + suffix
    return None


def parse_episode_nfo(nfo_path: str) -> Optional[EpisodeMeta]:
    try:
        root = ET.parse(nfo_path).getroot()
    except (OSError, ET.ParseError):
        return None
    if root.tag != "episodedetails":
        return None
    return EpisodeMeta(nfo_path=nfo_path, title=_text(root, "title"), plot=_text(root, "plot"),
                       aired=parse_iso_date(_text(root, "aired") or _text(root, "premiered")),
                       season=_int(_text(root, "season")), episode=_int(_text(root, "episode")),
                       thumb=thumb_for(nfo_path))


_NFO_CACHE: Dict[str, Tuple[float, List[EpisodeMeta]]] = {}


def episode_nfos(directory: str) -> List[EpisodeMeta]:
    """Every episode .nfo in a folder, cached until the folder changes."""
    try:
        mtime = os.stat(directory).st_mtime
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    cached = _NFO_CACHE.get(directory)
    if cached and cached[0] == mtime:
        return cached[1]
    metas = [m for m in (parse_episode_nfo(os.path.join(directory, n)) for n in names
                         if n.lower().endswith(".nfo") and n.lower() not in ("tvshow.nfo", "season.nfo")) if m]
    _NFO_CACHE[directory] = (mtime, metas)
    return metas


def _words(text: str) -> frozenset[str]:
    return frozenset(w for w in re.findall(r"[a-z0-9]+", text.casefold()) if len(w) > 2)


def describes(meta: EpisodeMeta, ref: EpisodeRef) -> bool:
    """Does this .nfo describe the episode in this file? Air date first, then SxxEyy."""
    if ref.aired and meta.aired:
        return meta.aired == ref.aired
    if ref.number and meta.season is not None and meta.episode is not None:
        return (meta.season, meta.episode) == (ref.season, ref.episode)
    return False


def match_episode_meta(video_path: str, ref: EpisodeRef, metas: Sequence[EpisodeMeta]) -> Optional[EpisodeMeta]:
    """The .nfo for this episode. The one beside the file is trusted only if its air date
    (or SxxEyy) agrees with the file name: Jellyfin has written The Daily Show .nfo files
    that describe the day before. Otherwise any .nfo in the folder that agrees is used,
    preferring one whose title shares words with the file name."""
    stem = os.path.splitext(os.path.abspath(video_path))[0]
    own = next((m for m in metas if os.path.splitext(os.path.abspath(m.nfo_path))[0] == stem), None)
    if own and describes(own, ref):
        return own
    candidates = [m for m in metas if describes(m, ref)]
    if not candidates:
        return None
    if ref.aired and ref.number:  # both known: SxxEyy must agree too when the .nfo has one
        both = [m for m in candidates if m.season is None or (m.season, m.episode) == (ref.season, ref.episode)]
        candidates = both or candidates
    wanted = _words(ref.title)
    return max(candidates, key=lambda m: (len(wanted & _words(m.title)), m.thumb is not None, m.nfo_path))


def season_posters(show_dir: str) -> List[str]:
    try:
        names = os.listdir(show_dir)
    except OSError:
        return []
    found = [(int(m.group(1)), n) for n in names if (m := SEASON_POSTER.match(n))]
    return [os.path.join(show_dir, n) for _, n in sorted(found, reverse=True)]


def read_show_meta(ref: EpisodeRef, cfg: Config, series: Optional[SonarrSeries] = None) -> ShowMeta:
    """Show title, description, genres and author: Sonarr first, then tvshow.nfo, then the
    settings. Cover: folder.jpg/poster.jpg in the show folder, else Sonarr's poster, else the
    newest season poster."""
    title, plot, studio = ref.show, "", ""
    genres: List[str] = []
    try:
        root = ET.parse(os.path.join(ref.show_dir, "tvshow.nfo")).getroot()
        title = _text(root, "title") or title
        plot = _text(root, "plot")
        studio = _text(root, "studio")
        genres = [g.text.strip() for g in root.findall("genre") if g.text and g.text.strip()]
    except (OSError, ET.ParseError):
        pass
    if series:
        title = series.title or title
        plot = series.overview or plot
        studio = series.network or studio
        genres = list(series.genres) or genres
    cover = next((os.path.join(ref.show_dir, n) for n in SHOW_COVERS if os.path.isfile(os.path.join(ref.show_dir, n))),
                 None) or (series.poster if series else None) or next(iter(season_posters(ref.show_dir)), None)
    description = plot or cfg.description_for(ref.show) or f"Episodes of {title}."
    return ShowMeta(title=title, description=description, author=cfg.podcast_author or studio or title,
                    genres=tuple(dict.fromkeys(genres)), cover=cover)


# --------------------------------------------------------------------------
# Chapters
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Chapter:
    start: float
    end: float
    title: str


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str


def chapters_from_probe(raw: Optional[JsonDict]) -> List[Chapter]:
    out: List[Chapter] = []
    for i, ch in enumerate((raw or {}).get("chapters") or []):
        start, end = _num(ch.get("start_time")), _num(ch.get("end_time"))
        if end > start:
            title = str((ch.get("tags") or {}).get("title") or f"Part {i + 1}")
            out.append(Chapter(start, end, title))
    return out if len(out) >= 2 else []


_INTERVAL = re.compile(r"(black_start|black_end|silence_start|silence_end):\s*(-?[\d.]+)")


def parse_detect_log(text: str) -> Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]:
    """ffmpeg blackdetect/silencedetect stderr -> (black intervals, silence intervals)."""
    black: List[Tuple[float, float]] = []
    silence: List[Tuple[float, float]] = []
    silence_start: Optional[float] = None
    for line in text.splitlines():
        found = dict((k, float(v)) for k, v in _INTERVAL.findall(line))
        if "black_start" in found and "black_end" in found:
            black.append((found["black_start"], found["black_end"]))
        if "silence_start" in found:
            silence_start = found["silence_start"]
        if "silence_end" in found and silence_start is not None:
            silence.append((silence_start, found["silence_end"]))
            silence_start = None
    return black, silence


def break_points(black: Sequence[Tuple[float, float]], silence: Sequence[Tuple[float, float]], duration: float,
                 edge: float = 10.0, slack: float = 0.5) -> List[float]:
    """Ad breaks: a black stretch that overlaps a silence, away from the very start and end.
    The new part starts where the picture comes back."""
    points: List[float] = []
    for b_start, b_end in black:
        if b_start < edge or b_end > duration - edge:
            continue
        if any(s_start - slack <= b_end and s_end + slack >= b_start for s_start, s_end in silence):
            points.append(round(b_end, 3))
    return sorted(set(points))


def parts_from_points(points: Sequence[float], duration: float, min_part: float,
                      closing_max: float = 120.0, keep_last_min: float = 15.0) -> List[Chapter]:
    """Cut [0, duration] at the points. Parts shorter than min_part merge into the one before
    (the first merges forward); the last part is kept down to keep_last_min seconds and is
    called "Closing" when it is shorter than closing_max."""
    cuts = [p for p in sorted(points) if 0 < p < duration]
    bounds = [0.0] + cuts + [duration]
    spans = [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]
    merged: List[Tuple[float, float]] = []
    for i, (start, end) in enumerate(spans):
        minimum = keep_last_min if i == len(spans) - 1 else min_part
        if merged and end - start < minimum:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    if len(merged) > 1 and merged[0][1] - merged[0][0] < min_part:
        merged[:2] = [(merged[0][0], merged[1][1])]  # a too-short first part joins the next
    if len(merged) < 2:
        return []
    chapters = [Chapter(s, e, f"Part {i + 1}") for i, (s, e) in enumerate(merged)]
    final = chapters[-1]
    if final.end - final.start < closing_max:
        chapters[-1] = replace(final, title="Closing")
    return chapters


_SRT_TIME = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{1,3})")


def _seconds(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000


def parse_srt(text: str) -> List[Cue]:
    cues: List[Cue] = []
    for block in re.split(r"\r?\n\s*\r?\n", text.replace("﻿", "")):
        lines = [ln.strip() for ln in block.strip().splitlines()]
        for i, line in enumerate(lines):
            m = _SRT_TIME.search(line)
            if m:
                body = " ".join(re.sub(r"<[^>]+>|\{[^}]+\}", "", ln) for ln in lines[i + 1:]).strip()
                cues.append(Cue(_seconds(*m.groups()[:4]), _seconds(*m.groups()[4:]), body))
                break
    return sorted(cues, key=lambda c: c.start)


# Cue markers. BOUNDARY markers start a chapter on their own (Last Week Tonight hands
# over between segments with these words); TITLE markers only name a part that ad breaks
# already found (The Daily Show). Patterns match a cue's text, case-insensitively.
BOUNDARY_MARKERS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\band now,?\s+this\b", re.IGNORECASE), "And Now This"),
    (re.compile(r"\bmoving on\b", re.IGNORECASE), "Moving On"),
    (re.compile(r"\b(our|tonight'?s)\s+main\s+story\b", re.IGNORECASE), "Main Story"),
    (re.compile(r"\bthat'?s our show\b", re.IGNORECASE), "Sign-off"),
)
STORY_TITLES = frozenset({"And Now This", "Moving On", "Main Story"})
TITLE_MARKERS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(my|our) guest(s)? tonight\b|\bplease welcome\b|\bjoining me (now|tonight)\b", re.IGNORECASE),
     "Interview"),
    (re.compile(r"\bthat'?s our show\b|\bmoment of zen\b", re.IGNORECASE), "Sign-off"),
)


def chapters_from_cues(cues: Sequence[Cue], duration: float, min_start: float = 60.0,
                       merge_within: float = 20.0) -> List[Chapter]:
    """Segment chapters from boundary cues. Needs at least one story marker ("And now this",
    "Moving on", "our main story"), so a show that only says "that's our show" gets none.
    Markers close together are one boundary: "Moving on. Our main story tonight..." is one
    "Main Story" chapter, and the later, more specific title wins."""
    hits: List[Tuple[float, str]] = []
    for cue in cues:
        if cue.start < min_start or cue.start > duration - 5:
            continue
        for pattern, title in BOUNDARY_MARKERS:
            if pattern.search(cue.text):
                hits.append((cue.start, title))
                break
    if not any(title in STORY_TITLES for _, title in hits):
        return []
    starts: List[Tuple[float, str]] = []
    for start, title in sorted(hits):
        if starts and start - starts[-1][0] <= merge_within:
            if title != "Moving On" and starts[-1][1] in ("Moving On", title):
                starts[-1] = (starts[-1][0], title)
            continue
        starts.append((start, title))
    bounds = [(0.0, "Headlines")] + starts
    chapters = [Chapter(start, bounds[i + 1][0] if i + 1 < len(bounds) else duration, title)
                for i, (start, title) in enumerate(bounds)]
    return [c for c in chapters if c.end > c.start]


def name_parts(parts: Sequence[Chapter], cues: Sequence[Cue], look: float = 90.0) -> List[Chapter]:
    """Name ad-break parts from what is said at their start: "Headlines" for the first,
    "Interview" when a guest is introduced, "Sign-off" for the goodbye; else "Part N"."""
    named: List[Chapter] = []
    for i, part in enumerate(parts):
        title = part.title
        said = [c.text for c in cues if part.start <= c.start < min(part.end, part.start + look)]
        for pattern, marker_title in TITLE_MARKERS:
            if any(pattern.search(text) for text in said):
                title = marker_title
                break
        else:
            if i == 0 and cues:
                title = "Headlines"
        named.append(replace(part, title=title))
    return named


def subtitle_files(video_path: str) -> List[str]:
    """English .srt files next to the video, plain ones before SDH and synced variants."""
    directory = os.path.dirname(os.path.abspath(video_path))
    stem = os.path.splitext(os.path.basename(video_path))[0]
    try:
        names = [n for n in os.listdir(directory) if n.startswith(stem) and n.lower().endswith(".srt")]
    except OSError:
        return []

    def rank(name: str) -> Tuple[int, int, int, str]:
        low = name.lower()
        synced = any(s in low for s in (".alass", ".autosubsync", ".ffsubsync"))
        return (0 if ".en." in low or low.endswith(".en.srt") else 1, 1 if ".sdh" in low else 0, 1 if synced else 0, low)

    return [os.path.join(directory, n) for n in sorted(names, key=rank)]


TEXT_SUBTITLE_CODECS = frozenset({"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"})


def embedded_subtitle_index(raw: Optional[JsonDict]) -> Optional[int]:
    """Index (among subtitle streams) of the best English text subtitle track, if any."""
    subs = [s for s in (raw or {}).get("streams") or [] if s.get("codec_type") == "subtitle"]
    best: Optional[Tuple[Tuple[int, int, int], int]] = None
    for i, s in enumerate(subs):
        if str(s.get("codec_name") or "").lower() not in TEXT_SUBTITLE_CODECS:
            continue
        tags = s.get("tags") or {}
        lang = str(tags.get("language") or "").lower()
        title = str(tags.get("title") or "").lower()
        forced = int((s.get("disposition") or {}).get("forced") or 0)
        rank = (0 if lang in ("eng", "en", "") else 1, forced, 1 if "sdh" in title else 0)
        if best is None or rank < best[0]:
            best = (rank, i)
    return best[1] if best else None


def load_cues(video_path: str, raw: Optional[JsonDict]) -> Tuple[List[Cue], str]:
    """Subtitle cues: an .srt next to the video, else a text subtitle track inside it."""
    for srt in subtitle_files(video_path):
        try:
            with open(srt, "r", encoding="utf-8-sig", errors="replace") as f:
                cues = parse_srt(f.read())
        except OSError:
            continue
        if cues:
            return cues, os.path.basename(srt)
    index = embedded_subtitle_index(raw)
    if index is None:
        return [], "no subtitles"
    code, out, _ = _run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", video_path,
                         "-map", f"0:s:{index}", "-f", "srt", "-"], 600)
    cues = parse_srt(out) if code == 0 else []
    return cues, f"subtitle track {index}" if cues else "no subtitles"


# --------------------------------------------------------------------------
# ffprobe / ffmpeg
# --------------------------------------------------------------------------
def _run(cmd: Sequence[str], timeout: float) -> Tuple[int, str, str]:
    try:
        res = subprocess.run(list(cmd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)
    return res.returncode, res.stdout.decode("utf-8", "replace"), res.stderr.decode("utf-8", "replace")


def probe(path: str) -> Optional[JsonDict]:
    code, out, _ = _run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters",
                         "-of", "json", path], 120)
    if code != 0:
        return None
    try:
        parsed = json.loads(out)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def duration_of(raw: Optional[JsonDict]) -> float:
    return _num(((raw or {}).get("format") or {}).get("duration"))


def pick_audio_stream(raw: Optional[JsonDict]) -> Optional[int]:
    """Index (among audio streams) of the default English track, else the first one."""
    audio = [s for s in (raw or {}).get("streams") or [] if s.get("codec_type") == "audio"]
    if not audio:
        return None

    def rank(item: Tuple[int, JsonDict]) -> Tuple[int, int, int]:
        i, s = item
        lang = str((s.get("tags") or {}).get("language") or "").lower()
        default = int((s.get("disposition") or {}).get("default") or 0)
        return (0 if lang in ("eng", "en", "") else 1, 0 if default else 1, i)

    return min(enumerate(audio), key=rank)[0]


def detect_breaks_command(video_path: str) -> List[str]:
    return ["ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-i", video_path, "-map", "0:v:0", "-map", "0:a:0",
            "-vf", "blackdetect=d=0.1:pix_th=0.10", "-af", "silencedetect=n=-50dB:d=0.3", "-f", "null", "-"]


def detect_chapters(video_path: str, raw: Optional[JsonDict], cfg: Config,
                    log: Optional[List[str]] = None) -> Tuple[List[Chapter], str]:
    """(chapters, where they came from). Auto: chapters in the file; else segment cues in
    the subtitles (cheap); else ad breaks (decodes the whole video), named from the cues."""
    duration = duration_of(raw)
    mode = cfg.chapter_mode
    if mode == "off" or duration <= 0:
        return [], "off" if mode == "off" else "no duration"
    if mode in ("auto", "embedded"):
        found = chapters_from_probe(raw)
        if found or mode == "embedded":
            return found, "embedded"
    cues, cue_source = load_cues(video_path, raw)
    if mode in ("auto", "subtitles"):
        found = chapters_from_cues(cues, duration)
        if found or mode == "subtitles":
            return found, f"subtitles ({cue_source})" if found else f"subtitles: no segment cues ({cue_source})"
    if log is not None:
        log.append("show2podcast: looking for ad breaks (black frames + silence)\n")
    code, _, err = _run(detect_breaks_command(video_path), max(600.0, duration * 2))
    if code != 0:
        return [], "ad breaks: ffmpeg failed"
    black, silence = parse_detect_log(err)
    found = name_parts(parts_from_points(break_points(black, silence, duration), duration, cfg.min_part_seconds),
                       cues)
    return found, "ad breaks" if found else "ad breaks: none found"


def ffmetadata(chapters: Sequence[Chapter]) -> str:
    def esc(text: str) -> str:
        return re.sub(r"([=;#\\\n])", r"\\\1", text)

    lines = [";FFMETADATA1"]
    for ch in chapters:
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(round(ch.start * 1000))}",
                  f"END={int(round(ch.end * 1000))}", f"title={esc(ch.title)}"]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# The export plan: what to write where
# --------------------------------------------------------------------------
def safe_name(text: str, limit: int = 150) -> str:
    """A file or folder name that works on the Windows host too."""
    cleaned = " ".join(WINDOWS_UNSAFE.sub("", text).split()).strip(" .")
    return cleaned[:limit].rstrip(" .") or "untitled"


def name_title(title: str, aired: Optional[str]) -> str:
    """The part of a title worth putting in a file name after the date: "October 11, 2026:
    Generic Drugs" -> "Generic Drugs", "November 15, 2026" -> "" (the date says it)."""
    m = LONG_DATE_RE.match(title.strip())
    if m and long_date(m.group(0)) == aired:
        return title.strip()[m.end():].strip(" :-")
    return "" if title.strip() == aired else title.strip()


@dataclass(frozen=True)
class Plan:
    source: str
    ref: EpisodeRef
    meta: Optional[EpisodeMeta]
    show: ShowMeta  # cover may be a path or an http(s) URL
    podcast_dir: str
    output: str
    title: str
    description: str
    aired: Optional[str]
    cover: Optional[str]  # episode cover: a path or an http(s) URL

    @property
    def key(self) -> str:
        return self.ref.key


def sonarr_meta(ref: EpisodeRef, series: Optional[SonarrSeries], cfg: Config) -> Optional[EpisodeMeta]:
    """The episode as Sonarr knows it, as an EpisodeMeta (thumb = the still's URL)."""
    if series is None or not cfg.use_sonarr:
        return None
    try:
        found = match_sonarr_episode(ref, sonarr_episodes(cfg, series.id))
    except SonarrError:
        return None
    if found is None or not (found.title or found.overview):
        return None
    return EpisodeMeta(nfo_path=f"sonarr:{series.id}:S{found.season:02d}E{found.episode:02d}", title=found.title,
                       plot=found.overview, aired=found.aired, season=found.season, episode=found.episode,
                       thumb=found.image)


def make_plan(video_path: str, cfg: Config) -> Optional[Plan]:
    ref = parse_episode_path(video_path)
    chosen = selection(ref.show_dir, ref.show, cfg)
    if not chosen.selected:
        return None
    nfo = match_episode_meta(video_path, ref, episode_nfos(os.path.dirname(os.path.abspath(video_path))))
    from_sonarr = sonarr_meta(ref, chosen.series, cfg)
    meta = from_sonarr or nfo
    if from_sonarr and nfo:  # Sonarr has no plot or still for this one: take the .nfo's
        meta = replace(from_sonarr, plot=from_sonarr.plot or nfo.plot, thumb=from_sonarr.thumb or nfo.thumb)
    show = read_show_meta(ref, cfg, chosen.series)
    aired = ref.aired or (meta.aired if meta else None)
    title = (meta.title if meta and meta.title else ref.title) or ref.title
    if meta and not name_title(title, aired) and name_title(ref.title, aired):
        title = ref.title  # the metadata only has the date, the file name also has the topic
    prefix = aired or ref.number or ""
    rest = name_title(title, aired)
    name = f"{prefix} - {rest}" if prefix and rest else (prefix or rest or title)
    podcast_dir = os.path.join(cfg.podcast_root, safe_name(show.title))
    output = os.path.join(podcast_dir, safe_name(name) + "." + cfg.audio_format)
    return Plan(source=video_path, ref=ref, meta=meta, show=show, podcast_dir=podcast_dir, output=output,
                title=title, description=(meta.plot if meta else "") or title, aired=aired,
                cover=(meta.thumb if meta else None) if cfg.embed_episode_cover else None)


def export_command(plan: Plan, cfg: Config, audio_index: int, out_path: str,
                   chapters_file: Optional[str]) -> List[str]:
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", plan.source]
    cover_input = meta_input = None
    n = 1
    if plan.cover:
        cmd += ["-i", plan.cover]
        cover_input, n = n, n + 1
    if chapters_file:
        cmd += ["-f", "ffmetadata", "-i", chapters_file]
        meta_input = n
    cmd += ["-map", f"0:a:{audio_index}"]
    if cover_input is not None:
        cmd += ["-map", f"{cover_input}:v:0", "-c:v", "copy" if plan.cover and plan.cover.lower().endswith(".jpg") else "mjpeg",
                "-disposition:v:0", "attached_pic"]
    # Global tags come from -metadata below, never from the video. With a chapters file, map
    # metadata FROM it: "-map_metadata -1" would also drop the chapter titles (ffmpeg).
    if meta_input is not None:
        cmd += ["-map_metadata", str(meta_input), "-map_chapters", str(meta_input)]
    else:
        cmd += ["-map_metadata", "-1", "-map_chapters", "-1"]
    codec = "libmp3lame" if cfg.audio_format == "mp3" else "aac"
    cmd += ["-c:a", codec, "-b:a", f"{cfg.audio_bitrate_kbps}k", "-ac", "2"]
    tags: List[Tuple[str, str]] = [
        ("title", plan.title),
        ("album", plan.show.title),
        ("artist", plan.show.author),
        ("album_artist", plan.show.author),
        ("genre", "Podcast"),
        ("comment", plan.description),
        ("description", plan.description),
    ]
    if plan.aired:
        tags.append(("date", plan.aired))
    if plan.ref.episode is not None:
        tags.append(("track", str(plan.ref.episode)))
    if plan.ref.season is not None:
        tags.append(("disc", str(plan.ref.season)))
    for key, value in tags:
        cmd += ["-metadata", f"{key}={value}"]
    if cfg.audio_format == "mp3":
        cmd += ["-id3v2_version", "3", "-write_id3v1", "0", "-f", "mp3"]
    else:
        cmd += ["-movflags", "+faststart", "-f", "mp4"]
    return cmd + [out_path]


def podcast_metadata(show: ShowMeta) -> JsonDict:
    """ABS podcast metadata.json (read for podcast-level fields when ABS scans the folder)."""
    return {"tags": [], "title": show.title, "author": show.author, "description": show.description,
            "releaseDate": None, "genres": list(show.genres), "feedURL": None, "imageURL": None,
            "itunesPageURL": None, "itunesId": None, "itunesArtistId": None, "explicit": False,
            "language": show.language, "type": "episodic"}


def is_url(src: str) -> bool:
    return src.startswith(("http://", "https://"))


def fetch_image(src: str, dest: str, cfg: Config) -> bool:
    """Copy a local image or download one (Sonarr URLs get the API key) to dest."""
    try:
        if not is_url(src):
            shutil.copyfile(src, dest)
            return True
        headers = {"X-Api-Key": cfg.sonarr_api_key} if cfg.sonarr_url and src.startswith(cfg.sonarr_url) else {}
        with urllib.request.urlopen(urllib.request.Request(src, headers=headers), timeout=30) as res, \
                open(dest, "wb") as f:
            shutil.copyfileobj(res, f)
        return os.path.getsize(dest) > 0
    except (OSError, urllib.error.URLError, ValueError) as e:
        logger.warning("Could not fetch image %s: %s", src, e)
        try:
            os.remove(dest)
        except OSError:
            pass
        return False


def image_ext(src: str) -> str:
    ext = os.path.splitext(urllib.parse.urlparse(src).path if is_url(src) else src)[1].lower()
    return ".png" if ext == ".png" else ".jpg"


def ensure_podcast_folder(plan: Plan, cfg: Config) -> List[str]:
    """Create the show's podcast folder with cover.jpg and metadata.json if they are missing.
    Never overwrites: once there, ABS (or Nidde) owns them."""
    done: List[str] = []
    os.makedirs(plan.podcast_dir, exist_ok=True)
    if plan.show.cover:
        target = os.path.join(plan.podcast_dir, "cover" + image_ext(plan.show.cover))
        if not any(os.path.exists(os.path.join(plan.podcast_dir, "cover" + e)) for e in (".jpg", ".png")):
            if fetch_image(plan.show.cover, target + ".part", cfg):
                os.replace(target + ".part", target)
                done.append("cover from " + ("Sonarr" if is_url(plan.show.cover) else os.path.basename(plan.show.cover)))
    meta_path = os.path.join(plan.podcast_dir, PODCAST_METADATA)
    if cfg.write_podcast_metadata and not os.path.exists(meta_path):
        with open(meta_path + ".part", "w", encoding="utf-8") as f:
            json.dump(podcast_metadata(plan.show), f, indent=2, ensure_ascii=False)
        os.replace(meta_path + ".part", meta_path)
        done.append("metadata.json")
    return done


# --------------------------------------------------------------------------
# Exported episodes: {episode key: record}, so nothing is exported twice
# --------------------------------------------------------------------------
def _exported_file() -> str:
    return os.path.join(profile_dir(), EXPORTED_FILE)


def load_exported() -> Dict[str, JsonDict]:
    try:
        with open(_exported_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def remember_exported(key: str, record: JsonDict) -> None:
    data = load_exported()
    data[key] = record
    os.makedirs(profile_dir(), exist_ok=True)
    tmp = _exported_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, _exported_file())


def already_exported(plan: Plan, exported: Mapping[str, JsonDict]) -> bool:
    return plan.key in exported or os.path.exists(plan.output)


def hours_since_aired(aired: Optional[str], video_path: str, now: float) -> float:
    """Hours since the episode aired (midnight UTC of its air date), else since the file was
    written. Not the file time when the date is known: a re-encode rewrites the file."""
    if aired:
        start = datetime.strptime(aired, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    else:
        try:
            start = os.path.getmtime(video_path)
        except OSError:
            return 0.0
    return max(0.0, (now - start) / 3600)


@dataclass(frozen=True)
class Decision:
    queue: bool
    reason: str
    plan: Optional[Plan] = field(default=None, compare=False)


def decide(video_path: str, cfg: Config, exported: Mapping[str, JsonDict], now: Optional[float] = None) -> Decision:
    if os.path.splitext(video_path)[1].lower() not in VIDEO_EXTENSIONS:
        return Decision(False, "not a video")
    plan = make_plan(video_path, cfg)
    if plan is None:
        return Decision(False, "not one of the podcast shows")
    if already_exported(plan, exported):
        return Decision(False, "already a podcast episode", plan)
    if cfg.aired_since and plan.aired and plan.aired < cfg.aired_since:
        return Decision(False, f"aired {plan.aired}, before {cfg.aired_since}", plan)
    if plan.meta is None and cfg.metadata_wait_hours > 0:
        age_hours = hours_since_aired(plan.aired, video_path, now or time.time())
        if age_hours < cfg.metadata_wait_hours:
            return Decision(False, f"no matching .nfo yet, waiting ({age_hours:.0f} of {cfg.metadata_wait_hours:.0f} h)",
                            plan)
    return Decision(True, f"new episode -> {plan.output}", plan)


def export(plan: Plan, cfg: Config, work_dir: str, log: List[str]) -> Optional[JsonDict]:
    """Write the podcast episode. Returns the record, or None on failure (nothing left behind)."""
    raw = probe(plan.source)
    audio_index = pick_audio_stream(raw)
    if raw is None or audio_index is None:
        log.append(f"show2podcast: no audio found in '{plan.source}'\n")
        return None
    chapters, chapter_source = detect_chapters(plan.source, raw, cfg, log)
    os.makedirs(work_dir, exist_ok=True)
    if plan.cover and is_url(plan.cover):
        local = os.path.join(work_dir, "episode_cover" + image_ext(plan.cover))
        plan = replace(plan, cover=local if fetch_image(plan.cover, local, cfg) else None)
    chapters_file: Optional[str] = None
    if chapters:
        chapters_file = os.path.join(work_dir, "podcast_chapters.txt")
        with open(chapters_file, "w", encoding="utf-8") as f:
            f.write(ffmetadata(chapters))
    tmp_out = os.path.join(work_dir, "podcast_episode." + cfg.audio_format)
    cmd = export_command(plan, cfg, audio_index, tmp_out, chapters_file)
    code, _, err = _run(cmd, max(900.0, duration_of(raw)))
    if code != 0 or not os.path.exists(tmp_out):
        log.append(f"show2podcast: ffmpeg failed: {err[-1500:]}\n")
        return None
    folder_notes = ensure_podcast_folder(plan, cfg)
    part = os.path.join(plan.podcast_dir, "." + os.path.basename(plan.output) + ".part")
    shutil.copyfile(tmp_out, part)
    os.replace(part, plan.output)
    os.remove(tmp_out)
    log.append(f"show2podcast: wrote '{plan.output}' with {len(chapters)} chapters ({chapter_source})"
               + (f"; podcast folder: {', '.join(folder_notes)}" if folder_notes else "") + "\n")
    return {"source": plan.source, "output": plan.output, "title": plan.title, "aired": plan.aired,
            "nfo": plan.meta.nfo_path if plan.meta else None, "chapters": len(chapters),
            "chapter_source": chapter_source, "plugin": f"show2podcast {plugin_version()}",
            "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


# --------------------------------------------------------------------------
# Unmanic runners
# --------------------------------------------------------------------------
def on_library_management_file_test(data: RunnerData, **kwargs: Any) -> RunnerData:
    """Answers only "yes": a "no" would stop Unmanic asking the plugins after this one."""
    path: str = data["path"]
    if os.path.splitext(path)[1].lower() not in VIDEO_EXTENSIONS:
        return data
    cfg = load_config(data.get("library_id"))
    decision = decide(path, cfg, load_exported())
    if decision.queue:
        data["add_file_to_pending_tasks"] = True
        logger.info("Queued '%s': %s", path, decision.reason)
    elif decision.plan is not None:
        data.setdefault("issues", []).append({"id": "show2podcast", "message": f"{decision.reason}: '{path}'"})
    return data


def on_worker_process(data: RunnerData, **kwargs: Any) -> RunnerData:
    """Writes the podcast episode itself; asks Unmanic to run nothing on the video."""
    data["exec_command"] = []
    data["repeat"] = False
    log: List[str] = data.setdefault("worker_log", [])
    cfg = load_config(data.get("library_id"))
    source: str = data.get("original_file_path") or data["file_in"]
    exported = load_exported()
    plan = make_plan(source, cfg)  # queued already: no waiting for metadata here
    if plan is None or already_exported(plan, exported):
        log.append("show2podcast: skipping, " + ("not one of the podcast shows" if plan is None
                                                      else f"already a podcast episode ({plan.output})") + "\n")
        return data
    work_dir = os.path.join(os.path.dirname(os.path.abspath(data.get("file_out") or data["file_in"])), "show2podcast")
    record = export(plan, cfg, work_dir, log)
    if record is not None:
        remember_exported(plan.key, record)
    shutil.rmtree(work_dir, ignore_errors=True)
    return data


def same_file_content(a: str, b: str, chunk: int = 4 << 20) -> bool:
    """Cheap check that b is an unchanged copy of a: same size, same head and tail."""
    try:
        size = os.path.getsize(a)
        if size != os.path.getsize(b):
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            if fa.read(chunk) != fb.read(chunk):
                return False
            if size > chunk:
                fa.seek(max(0, size - chunk))
                fb.seek(max(0, size - chunk))
                return fa.read(chunk) == fb.read(chunk)
            return True
    except OSError:
        return False


def on_postprocessor_file_movement(data: RunnerData, **kwargs: Any) -> RunnerData:
    """If no plugin changed the video (a podcast-only task), keep the original as it is:
    Unmanic would otherwise copy its cache copy over it and break a hardlink."""
    source: Optional[str] = (data.get("source_data") or {}).get("abspath")
    cache_copy: Optional[str] = data.get("file_in")
    if source and cache_copy and os.path.abspath(source) != os.path.abspath(cache_copy) \
            and same_file_content(source, cache_copy):
        data["run_default_file_copy"] = False
        data["copy_file"] = False
        data["remove_source_file"] = False
    return data


# --------------------------------------------------------------------------
# Standalone dry run: python3 plugin.py <folder or file> [--chapters]
# --------------------------------------------------------------------------
def iter_videos(paths: Iterable[str]) -> Iterable[str]:
    for path in paths:
        if os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                dirs.sort()
                for name in sorted(files):
                    if os.path.splitext(name)[1].lower() in VIDEO_EXTENSIONS:
                        yield os.path.join(root, name)
        elif os.path.isfile(path):
            yield path


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Dry run: show what would become podcast episodes. Writes nothing.")
    parser.add_argument("paths", nargs="+", help="show/season folders or video files")
    parser.add_argument("--chapters", action="store_true", help="also detect chapters (slow: decodes the video)")
    parser.add_argument("--root", default=str(DEFAULTS["podcast_root"]), help="podcast library folder")
    parser.add_argument("--sonarr-url", default=str(DEFAULTS["sonarr_url"]))
    parser.add_argument("--sonarr-key", default=os.environ.get("SONARR_API_KEY", ""),
                        help="Sonarr API key (or the SONARR_API_KEY environment variable)")
    parser.add_argument("--sonarr-tag", default=str(DEFAULTS["sonarr_tag"]))
    parser.add_argument("--show", action="append", default=[], help="podcast this show too (repeatable)")
    args = parser.parse_args(argv)
    raw_cfg = dict(DEFAULTS)
    raw_cfg.update(podcast_root=args.root, sonarr_url=args.sonarr_url, sonarr_api_key=args.sonarr_key,
                   sonarr_tag=args.sonarr_tag, shows="\n".join(args.show))
    cfg = Config.from_mapping(raw_cfg)
    exported = load_exported()
    for video in iter_videos(args.paths):
        d = decide(video, cfg, exported)
        if d.plan is None:
            continue
        p = d.plan
        print(f"{os.path.basename(video)}\n  {'QUEUE' if d.queue else 'skip '}  {d.reason}")
        print(f"  title: {p.title} | aired: {p.aired} | metadata: {os.path.basename(p.meta.nfo_path) if p.meta else '-'}"
              f" | cover: {(p.cover if p.cover and is_url(p.cover) else os.path.basename(p.cover or '')) or '-'}"
              f" | podcast cover: {(p.show.cover if p.show.cover and is_url(p.show.cover) else os.path.basename(p.show.cover or '')) or '-'}")
        if args.chapters:
            chapters, where = detect_chapters(video, probe(video), cfg)
            print(f"  chapters ({where}): " + ", ".join(f"{c.title} {c.start:.0f}-{c.end:.0f}s" for c in chapters))
    return 0


if __name__ == "__main__":
    sys.exit(main())
