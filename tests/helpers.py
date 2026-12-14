"""Shared test helpers: a fake TV library on disk, shaped like the one on Obsidian."""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "source", "show2podcast"))

from plugin import DEFAULTS, Config  # noqa: E402


TEST_SHOWS = "The Daily Show\nLast Week Tonight with John Oliver"


def config(**overrides: Any) -> Config:
    """DEFAULTS, but with the two talk shows listed and Sonarr off (tests never reach a real one)."""
    raw: Dict[str, Any] = dict(DEFAULTS)
    raw.update(shows=TEST_SHOWS, sonarr_url="")
    raw.update(overrides)
    return Config.from_mapping(raw)


def write(path: str, text: str = "", data: Optional[bytes] = None) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if data is not None:
        with open(path, "wb") as f:
            f.write(data)
    else:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    return path


def episode_nfo(title: str, aired: str, season: int, episode: int, plot: str = "") -> str:
    return (f"<?xml version=\"1.0\" encoding=\"utf-8\" standalone=\"yes\"?>\n<episodedetails>\n"
            f"  <plot>{plot}</plot>\n  <lockdata>false</lockdata>\n  <title>{title}</title>\n"
            f"  <aired>{aired}</aired>\n  <season>{season}</season>\n  <episode>{episode}</episode>\n"
            f"</episodedetails>\n")


TVSHOW_NFO = """<?xml version="1.0" encoding="utf-8" standalone="yes"?>
<tvshow>
  <plot>The Daily Show's intrepid news team dives into the biggest headlines of the day.</plot>
  <title>The Daily Show</title>
  <genre>Comedy</genre>
  <genre>News</genre>
  <genre>Talk Show</genre>
  <studio>Comedy Central</studio>
</tvshow>
"""
