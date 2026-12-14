"""Which shows are podcasted (Sonarr tag, marker file, settings list) and Sonarr metadata.
Sonarr is a small fake HTTP server here, answering like Sonarr v4's API."""
from __future__ import annotations

import json
from dataclasses import replace
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse

from helpers import config, episode_nfo, write
import plugin
from plugin import (Config, SonarrError, find_series, make_plan, match_sonarr_episode, parse_episode_path, selection,
                    sonarr_episodes, sonarr_series)

KEY = "test-key"
DS = "The Daily Show (1996)"
LWT = "Last Week Tonight with John Oliver (2014)"
RM = "Rick and Morty (2013)"

SERIES: List[Dict[str, Any]] = [
    {"id": 1, "title": "The Daily Show", "path": f"/shows_drive/TV Shows/{DS}", "tags": [1],
     "overview": "Sonarr's overview of The Daily Show.", "network": "Comedy Central", "genres": ["Comedy", "News"],
     "images": [{"coverType": "poster", "url": "/MediaCover/1/poster.jpg?lastWrite=1",
                 "remoteUrl": "https://artworks.example/ds.jpg"}]},
    {"id": 2, "title": "Last Week Tonight with John Oliver", "path": f"/shows_drive/TV Shows/{LWT}/", "tags": [1, 2],
     "overview": "", "network": "HBO", "genres": [],
     "images": [{"coverType": "banner", "url": "/MediaCover/2/banner.jpg"}]},
    {"id": 3, "title": "Rick and Morty", "path": f"/shows_drive/TV Shows/{RM}", "tags": [2],
     "overview": "Animated.", "network": "Adult Swim", "genres": ["Animation"], "images": []},
]
TAGS = [{"id": 1, "label": "Podcast"}, {"id": 2, "label": "4k"}]
EPISODES: Dict[str, List[Dict[str, Any]]] = {
    "1": [
        {"seasonNumber": 31, "episodeNumber": 140, "title": "Stephen Root", "airDate": "2026-12-08",
         "overview": "Actor Stephen Root.", "images": []},
        {"seasonNumber": 31, "episodeNumber": 141, "title": "Terence Tao", "airDate": "2026-12-09",
         "overview": "Mathematician Terence Tao.",
         "images": [{"coverType": "screenshot", "remoteUrl": "http://127.0.0.1:{port}/still/141.jpg"}]},
        {"seasonNumber": 0, "episodeNumber": 5, "title": "Special", "airDate": "2026-12-09", "overview": "x"},
        {"seasonNumber": 31, "episodeNumber": 142, "title": "Jim Morrison", "airDate": "2026-12-10", "overview": ""},
    ],
    "2": [
        {"seasonNumber": 13, "episodeNumber": 27, "title": "October 25, 2026", "airDate": "2026-10-25",
         "overview": "Republican extremism.", "images": []},
    ],
}


class FakeSonarr(BaseHTTPRequestHandler):
    calls: List[str] = []
    port = 0

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        url = urlparse(self.path)
        FakeSonarr.calls.append(url.path)
        if url.path.startswith("/still/") or url.path.startswith("/MediaCover/"):
            if url.path.startswith("/MediaCover/") and self.headers.get("X-Api-Key") != KEY:
                self.send_response(401)
                self.end_headers()
                return
            body = b"\xff\xd8\xff\xe0 fake jpeg"
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.headers.get("X-Api-Key") != KEY:
            self.send_response(401)
            self.end_headers()
            return
        data: Any
        if url.path == "/api/v3/tag":
            data = TAGS
        elif url.path == "/api/v3/series":
            data = SERIES
        elif url.path == "/api/v3/episode":
            series_id = parse_qs(url.query).get("seriesId", [""])[0]
            data = json.loads(json.dumps(EPISODES.get(series_id, [])).replace("{port}", str(FakeSonarr.port)))
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)


class SonarrCase(unittest.TestCase):
    server: HTTPServer
    thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(("127.0.0.1", 0), FakeSonarr)
        FakeSonarr.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        plugin._SONARR_CACHE.clear()
        plugin._NFO_CACHE.clear()
        FakeSonarr.calls = []
        self.url = f"http://127.0.0.1:{FakeSonarr.port}"
        self.tmp = tempfile.TemporaryDirectory()
        self.tv = os.path.join(self.tmp.name, "tv")
        os.environ["SHOW2PODCAST_PROFILE"] = os.path.join(self.tmp.name, "profile")

    def tearDown(self) -> None:
        os.environ.pop("SHOW2PODCAST_PROFILE", None)
        self.tmp.cleanup()

    def cfg(self, **overrides: Any) -> Config:
        raw: Dict[str, Any] = {"shows": "", "sonarr_url": self.url, "sonarr_api_key": KEY,
                               "podcast_root": os.path.join(self.tmp.name, "Podcasts")}
        raw.update(overrides)
        return config(**raw)

    def show_dir(self, name: str) -> str:
        path = os.path.join(self.tv, name)
        os.makedirs(path, exist_ok=True)
        return path


class SonarrApiTest(SonarrCase):
    def test_series_tags_and_posters(self) -> None:
        series = {s.id: s for s in sonarr_series(self.cfg())}
        self.assertEqual(series[1].tags, frozenset({"podcast"}))
        self.assertEqual(series[1].folder, DS)
        self.assertEqual(series[1].poster, self.url + "/MediaCover/1/poster.jpg?lastWrite=1")
        self.assertEqual(series[2].folder, LWT)  # trailing slash dropped
        self.assertIsNone(series[2].poster)      # only a banner

    def test_answers_are_cached(self) -> None:
        sonarr_series(self.cfg())
        sonarr_series(self.cfg())
        self.assertEqual(FakeSonarr.calls.count("/api/v3/series"), 1)

    def test_wrong_key_is_an_error_and_is_not_retried_at_once(self) -> None:
        with self.assertRaises(SonarrError):
            sonarr_series(self.cfg(sonarr_api_key="wrong"))
        with self.assertRaises(SonarrError):
            sonarr_series(self.cfg(sonarr_api_key="wrong"))
        self.assertEqual(FakeSonarr.calls.count("/api/v3/tag"), 1)

    def test_unreachable_sonarr_is_an_error(self) -> None:
        with self.assertRaises(SonarrError):
            sonarr_series(self.cfg(sonarr_url="http://127.0.0.1:9"))

    def test_find_series_by_folder(self) -> None:
        series = sonarr_series(self.cfg())
        self.assertEqual(getattr(find_series(f"/library/tv/{DS}", series), "id", None), 1)
        self.assertEqual(getattr(find_series("/library/tv/The Daily Show", series), "id", None), 1)  # no year
        self.assertIsNone(find_series("/library/tv/FBI (2018)", series))

    def test_episode_matching(self) -> None:
        episodes = sonarr_episodes(self.cfg(), 1)
        by_date = match_sonarr_episode(parse_episode_path(
            f"/tv/{DS}/Season 31/The Daily Show - 2026-12-09 - Terence Tao.mkv"), episodes)
        assert by_date is not None
        self.assertEqual(by_date.title, "Terence Tao")  # the season 0 special that day is ignored
        self.assertTrue((by_date.image or "").endswith("/still/141.jpg"))
        self.assertIsNone(match_sonarr_episode(parse_episode_path(
            f"/tv/{DS}/Season 31/The Daily Show - 2026-12-11 - Nobody.mkv"), episodes))
        lwt = sonarr_episodes(self.cfg(), 2)
        by_number = match_sonarr_episode(parse_episode_path(
            f"/tv/{LWT}/Season 13/Last Week Tonight with John Oliver - S13E27 - October 25, 2026.mkv"), lwt)
        assert by_number is not None
        self.assertEqual(by_number.overview, "Republican extremism.")
        self.assertIsNone(match_sonarr_episode(parse_episode_path(
            f"/tv/{LWT}/Season 13/Last Week Tonight with John Oliver - S13E28 - November 1, 2026.mkv"), lwt))


class SelectionTest(SonarrCase):
    def test_tagged_series_is_selected(self) -> None:
        chosen = selection(self.show_dir(DS), "The Daily Show", self.cfg())
        self.assertTrue(chosen.selected)
        self.assertEqual(chosen.reason, "Sonarr tag 'podcast'")

    def test_tag_name_is_case_insensitive_and_configurable(self) -> None:
        self.assertTrue(selection(self.show_dir(RM), "Rick and Morty", self.cfg(sonarr_tag="4K")).selected)
        self.assertFalse(selection(self.show_dir(RM), "Rick and Morty", self.cfg()).selected)

    def test_untagged_and_unknown_shows_are_not_selected(self) -> None:
        self.assertFalse(selection(self.show_dir(RM), "Rick and Morty", self.cfg()).selected)
        self.assertFalse(selection(self.show_dir("FBI (2018)"), "FBI", self.cfg()).selected)

    def test_marker_file(self) -> None:
        folder = self.show_dir("Some Channel")
        self.assertFalse(selection(folder, "Some Channel", self.cfg()).selected)
        write(os.path.join(folder, ".podcast"))
        self.assertEqual(selection(folder, "Some Channel", self.cfg()).reason, "marker file .podcast")
        self.assertFalse(selection(folder, "Some Channel", self.cfg(marker_file="")).selected)

    def test_settings_list(self) -> None:
        chosen = selection(self.show_dir(RM), "Rick and Morty", self.cfg(shows="Rick and Morty"))
        self.assertEqual(chosen.reason, "listed in the settings")

    def test_sonarr_down_still_honours_marker_and_list(self) -> None:
        cfg = self.cfg(sonarr_url="http://127.0.0.1:9", shows="FBI")
        self.assertTrue(selection(self.show_dir("FBI (2018)"), "FBI", cfg).selected)
        folder = self.show_dir("Marked")
        write(os.path.join(folder, ".podcast"))
        self.assertTrue(selection(folder, "Marked", cfg).selected)
        self.assertFalse(selection(self.show_dir(DS), "The Daily Show", cfg).selected)

    def test_no_key_means_no_sonarr(self) -> None:
        self.assertFalse(selection(self.show_dir(DS), "The Daily Show", self.cfg(sonarr_api_key="")).selected)
        self.assertEqual(FakeSonarr.calls, [])


class SonarrPlanTest(SonarrCase):
    def test_sonarr_metadata_beats_a_shifted_nfo(self) -> None:
        season = os.path.join(self.show_dir(DS), "Season 31")
        video = write(os.path.join(season, "The Daily Show - 2026-12-09 - Terence Tao 720p h265.mkv"), "v")
        # Jellyfin's .nfo beside it describes the day before:
        write(os.path.join(season, "The Daily Show - 2026-12-09 - Terence Tao 720p h265.nfo"),
              episode_nfo("Stephen Root", "2026-12-08", 31, 140, "Wrong plot."))
        plan = make_plan(video, self.cfg())
        assert plan is not None
        self.assertEqual(plan.title, "Terence Tao")
        self.assertEqual(plan.description, "Mathematician Terence Tao.")
        self.assertTrue((plan.cover or "").endswith("/still/141.jpg"))
        self.assertEqual(plan.show.description, "Sonarr's overview of The Daily Show.")
        self.assertEqual(plan.show.author, "Comedy Central")
        self.assertEqual(plan.show.cover, self.url + "/MediaCover/1/poster.jpg?lastWrite=1")

    def test_local_folder_jpg_wins_over_sonarr_poster(self) -> None:
        show = self.show_dir(DS)
        write(os.path.join(show, "folder.jpg"), "local")
        video = write(os.path.join(show, "Season 31", "The Daily Show - 2026-12-09 - Terence Tao.mkv"), "v")
        plan = make_plan(video, self.cfg())
        assert plan is not None
        self.assertEqual(os.path.basename(plan.show.cover or ""), "folder.jpg")

    def test_nfo_fills_what_sonarr_lacks(self) -> None:
        season = os.path.join(self.show_dir(DS), "Season 31")
        video = write(os.path.join(season, "The Daily Show - 2026-12-10 - Jim Morrison.mkv"), "v")
        write(os.path.join(season, "The Daily Show - 2026-12-11 - Next.nfo"),
              episode_nfo("Jim Morrison", "2026-12-10", 31, 142, "Mountaineer Jim Morrison."))
        write(os.path.join(season, "The Daily Show - 2026-12-11 - Next-thumb.jpg"), "thumb")
        plan = make_plan(video, self.cfg())
        assert plan is not None
        self.assertEqual(plan.description, "Mountaineer Jim Morrison.")
        self.assertTrue((plan.cover or "").endswith("Next-thumb.jpg"))

    def test_lwt_without_sonarr_overview_or_poster_falls_back(self) -> None:
        show = self.show_dir(LWT)
        write(os.path.join(show, "season13-poster.jpg"), "p")
        video = write(os.path.join(show, "Season 13", "Last Week Tonight with John Oliver - S13E27 - "
                                                      "October 25, 2026 - Republican Extremism.mkv"), "v")
        plan = make_plan(video, self.cfg())
        assert plan is not None
        self.assertEqual(plan.title, "October 25, 2026 - Republican Extremism")
        self.assertEqual(plan.description, "Republican extremism.")
        self.assertIn("John Oliver", plan.show.description)  # the built-in fallback description
        self.assertEqual(os.path.basename(plan.show.cover or ""), "season13-poster.jpg")

    def test_untagged_show_gets_no_plan(self) -> None:
        video = write(os.path.join(self.show_dir(RM), "Season 7", "Rick and Morty - S07E01 - Pilot.mkv"), "v")
        self.assertIsNone(make_plan(video, self.cfg()))

    def test_podcast_folder_gets_the_sonarr_poster(self) -> None:
        video = write(os.path.join(self.show_dir(DS), "Season 31", "The Daily Show - 2026-12-09 - Terence Tao.mkv"),
                      "v")
        cfg = self.cfg()
        plan = make_plan(video, cfg)
        assert plan is not None
        done = plugin.ensure_podcast_folder(plan, cfg)
        self.assertEqual(done, ["cover from Sonarr", "metadata.json"])
        with open(os.path.join(plan.podcast_dir, "cover.jpg"), "rb") as f:
            self.assertTrue(f.read().startswith(b"\xff\xd8"))

    def test_failed_poster_download_writes_no_cover(self) -> None:
        video = write(os.path.join(self.show_dir(DS), "Season 31", "The Daily Show - 2026-12-09 - Terence Tao.mkv"),
                      "v")
        cfg = self.cfg()
        plan = make_plan(video, cfg)
        assert plan is not None
        plan = replace(plan, show=replace(plan.show, cover="http://127.0.0.1:9/poster.jpg"))
        self.assertEqual(plugin.ensure_podcast_folder(plan, cfg), ["metadata.json"])
        self.assertEqual(sorted(os.listdir(plan.podcast_dir)), ["metadata.json"])


class CleanTextTest(unittest.TestCase):
    def test_windows_line_ends(self) -> None:
        self.assertEqual(plugin.clean_text("LWT is a show. \r\nIt  draws\r\n\r\n\r\n\r\nits comedy. "),
                         "LWT is a show.\nIt draws\n\nits comedy.")

    def test_empty(self) -> None:
        self.assertEqual(plugin.clean_text(None), "")


class CompactDateTest(unittest.TestCase):
    def test_youtube_style_dates(self) -> None:
        ref = parse_episode_path("/yt/Some Channel/20261201 - A video title [abc123].mkv")
        self.assertEqual(ref.aired, "2026-12-01")
        self.assertEqual(ref.show, "Some Channel")

    def test_long_numbers_are_not_dates(self) -> None:
        self.assertIsNone(parse_episode_path("/yt/Chan/Video 1202612011 [x].mkv").aired)
        self.assertIsNone(parse_episode_path("/yt/Chan/Video 20261341.mkv").aired)  # month 13



if __name__ == "__main__":
    unittest.main()
