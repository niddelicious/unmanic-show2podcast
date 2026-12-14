"""Which episode a file is, which .nfo describes it, and what the podcast is called."""
from __future__ import annotations

import os
import tempfile
import unittest

from helpers import TVSHOW_NFO, config, episode_nfo, write
from plugin import (Config, episode_nfos, make_plan, match_episode_meta, name_title, normalise_show,
                    parse_episode_path, read_show_meta, safe_name)

DS = "The Daily Show (1996)"
LWT = "Last Week Tonight with John Oliver (2014)"


class ParsePathTest(unittest.TestCase):
    def test_daily_show_original_name(self) -> None:
        ref = parse_episode_path(f"/library/tv/{DS}/Season 31/The Daily Show - 2026-12-10 - Jim Morrison "
                                 "[WEBDL-720p] [h264 EAC3].mkv")
        self.assertEqual(ref.show, "The Daily Show")
        self.assertEqual(ref.aired, "2026-12-10")
        self.assertEqual(ref.title, "Jim Morrison")
        self.assertIsNone(ref.number)
        self.assertEqual(ref.key, "the daily show|2026-12-10")
        self.assertEqual(ref.show_dir, f"/library/tv/{DS}")

    def test_daily_show_renamed_by_bitrate_shrink_keeps_its_key(self) -> None:
        a = parse_episode_path(f"/library/tv/{DS}/Season 31/The Daily Show - 2026-12-09 - Terence Tao "
                               "[WEBDL-720p] [h264 EAC3].mkv")
        b = parse_episode_path(f"/library/tv/{DS}/Season 31/The Daily Show - 2026-12-09 - Terence Tao 720p h265.mkv")
        self.assertEqual(b.title, "Terence Tao")
        self.assertEqual(a.key, b.key)

    def test_last_week_tonight(self) -> None:
        ref = parse_episode_path(f"/library/tv/{LWT}/Season 13/Last Week Tonight with John Oliver - S13E30 - "
                                 "November 15, 2026 [WEBDL-1080p] [h264 EAC3].mkv")
        self.assertEqual((ref.season, ref.episode), (13, 30))
        self.assertEqual(ref.aired, "2026-11-15")
        self.assertEqual(ref.title, "November 15, 2026")
        self.assertEqual(ref.key, "last week tonight with john oliver|S13E30")

    def test_file_directly_in_show_folder(self) -> None:
        ref = parse_episode_path(f"/library/tv/{DS}/The Daily Show - 2026-12-10 - Jim Morrison.mkv")
        self.assertEqual(ref.show, "The Daily Show")

    def test_unparseable_name_falls_back_to_the_stem(self) -> None:
        ref = parse_episode_path("/library/tv/Some Show/Season 1/random.mkv")
        self.assertIsNone(ref.aired)
        self.assertEqual(ref.title, "random")


class ShowListTest(unittest.TestCase):
    def test_year_and_case_are_ignored(self) -> None:
        cfg = config()
        self.assertTrue(cfg.listed("The Daily Show (1996)"))
        self.assertTrue(cfg.listed("last week tonight with john oliver"))

    def test_other_shows_are_not_wanted(self) -> None:
        cfg = config()
        self.assertFalse(cfg.listed("The Daily Show with Trevor Noah Extras"))
        self.assertFalse(cfg.listed("Taskmaster"))

    def test_empty_list_lists_nothing(self) -> None:
        self.assertFalse(config(shows="  \n ").listed("The Daily Show"))

    def test_descriptions(self) -> None:
        cfg = config(show_descriptions="Taskmaster = Five comedians.\nbroken line without equals")
        self.assertEqual(cfg.description_for("Taskmaster (2015)"), "Five comedians.")
        self.assertIsNone(cfg.description_for("The Daily Show"))

    def test_bad_values_fall_back(self) -> None:
        cfg = config(audio_format="flac", chapter_mode="magic", audio_bitrate_kbps="lots", aired_since="soon")
        self.assertEqual(cfg.audio_format, "m4a")
        self.assertEqual(cfg.chapter_mode, "auto")
        self.assertEqual(cfg.audio_bitrate_kbps, 96)
        self.assertIsNone(cfg.aired_since)
        self.assertEqual(normalise_show("  The  Daily Show (1996) "), "the daily show")


class NfoMatchTest(unittest.TestCase):
    """Jellyfin wrote every Daily Show .nfo with the day before's episode in it."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.season = os.path.join(self.tmp.name, DS, "Season 31")
        self.files = {}
        shifted = [("2026-12-08", "Stephen Root", "2026-12-07", "Fallback"),
                   ("2026-12-09", "Terence Tao", "2026-12-08", "Stephen Root"),
                   ("2026-12-10", "Jim Morrison", "2026-12-09", "Terence Tao")]
        for i, (day, guest, nfo_day, nfo_title) in enumerate(shifted):
            stem = os.path.join(self.season, f"The Daily Show - {day} - {guest} [WEBDL-720p] [h264 EAC3]")
            self.files[day] = write(stem + ".mkv", "video")
            write(stem + ".nfo", episode_nfo(nfo_title, nfo_day, 31, 140 + i, plot=f"Plot of {nfo_day}"))
            write(stem + "-thumb.jpg", "thumb of " + nfo_day)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_shifted_nfo_is_matched_by_air_date(self) -> None:
        video = self.files["2026-12-09"]
        meta = match_episode_meta(video, parse_episode_path(video), episode_nfos(self.season))
        assert meta is not None
        self.assertEqual(meta.title, "Terence Tao")
        self.assertEqual(meta.aired, "2026-12-09")
        self.assertIn("2026-12-10", meta.nfo_path)  # it lives beside the NEXT day's file
        assert meta.thumb is not None
        self.assertTrue(meta.thumb.endswith("Jim Morrison [WEBDL-720p] [h264 EAC3]-thumb.jpg"))

    def test_own_nfo_with_the_wrong_date_is_not_used(self) -> None:
        video = self.files["2026-12-10"]  # nothing describes 12-10 yet
        self.assertIsNone(match_episode_meta(video, parse_episode_path(video), episode_nfos(self.season)))

    def test_own_nfo_is_used_when_it_agrees(self) -> None:
        stem = os.path.join(self.season, "The Daily Show - 2026-12-11 - Guest")
        video = write(stem + ".mkv", "video")
        write(stem + ".nfo", episode_nfo("Guest", "2026-12-11", 31, 150))
        meta = match_episode_meta(video, parse_episode_path(video), episode_nfos(self.season))
        assert meta is not None
        self.assertEqual(meta.nfo_path, stem + ".nfo")

    def test_season_and_show_nfos_are_not_episodes(self) -> None:
        write(os.path.join(self.season, "season.nfo"), "<season><title>Season 31</title></season>")
        self.assertEqual(len(episode_nfos(self.season)), 3)

    def test_broken_nfo_is_ignored(self) -> None:
        write(os.path.join(self.season, "broken.nfo"), "<episodedetails><title>")
        self.assertEqual(len(episode_nfos(self.season)), 3)

    def test_episode_number_match_without_dates(self) -> None:
        folder = os.path.join(self.tmp.name, "Show", "Season 1")
        video = write(os.path.join(folder, "Show - S01E02 - Two.mkv"), "v")
        write(os.path.join(folder, "Show - S01E02 - Two.nfo"), episode_nfo("Two", "", 1, 2))
        meta = match_episode_meta(video, parse_episode_path(video), episode_nfos(folder))
        assert meta is not None
        self.assertEqual(meta.title, "Two")

    def test_different_episode_number_is_not_matched(self) -> None:
        folder = os.path.join(self.tmp.name, "Show", "Season 1")
        video = write(os.path.join(folder, "Show - S01E02 - Two.mkv"), "v")
        write(os.path.join(folder, "Show - S01E02 - Two.nfo"), episode_nfo("Three", "", 1, 3))
        self.assertIsNone(match_episode_meta(video, parse_episode_path(video), episode_nfos(folder)))


class ShowMetaTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_daily_show_uses_tvshow_nfo_and_folder_jpg(self) -> None:
        show = os.path.join(self.tmp.name, DS)
        write(os.path.join(show, "tvshow.nfo"), TVSHOW_NFO)
        write(os.path.join(show, "folder.jpg"), "cover")
        write(os.path.join(show, "season31-poster.jpg"), "season")
        video = write(os.path.join(show, "Season 31", "The Daily Show - 2026-12-10 - X.mkv"), "v")
        meta = read_show_meta(parse_episode_path(video), config())
        self.assertTrue(meta.description.startswith("The Daily Show's intrepid"))
        self.assertEqual(meta.author, "Comedy Central")
        self.assertEqual(meta.genres, ("Comedy", "News", "Talk Show"))
        self.assertEqual(os.path.basename(meta.cover or ""), "folder.jpg")

    def test_lwt_uses_newest_season_poster_and_configured_description(self) -> None:
        show = os.path.join(self.tmp.name, LWT)
        for n in (1, 2, 13, 9):
            write(os.path.join(show, f"season{n:02d}-poster.jpg"), "p")
        write(os.path.join(show, "season-specials-poster.jpg"), "p")
        video = write(os.path.join(show, "Season 13", "Last Week Tonight with John Oliver - S13E30 - X.mkv"), "v")
        meta = read_show_meta(parse_episode_path(video), config())
        self.assertEqual(os.path.basename(meta.cover or ""), "season13-poster.jpg")
        self.assertIn("John Oliver", meta.description)
        self.assertEqual(meta.author, "Last Week Tonight with John Oliver")

    def test_no_cover_and_no_description(self) -> None:
        video = write(os.path.join(self.tmp.name, "Bare Show", "Season 1", "Bare Show - S01E01.mkv"), "v")
        meta = read_show_meta(parse_episode_path(video), config(show_descriptions=""))
        self.assertIsNone(meta.cover)
        self.assertEqual(meta.description, "Episodes of Bare Show.")


class NamingTest(unittest.TestCase):
    def test_name_title(self) -> None:
        self.assertEqual(name_title("October 11, 2026: Generic Drugs", "2026-10-11"), "Generic Drugs")
        self.assertEqual(name_title("November 15, 2026", "2026-11-15"), "")
        self.assertEqual(name_title("Terence Tao", "2026-12-09"), "Terence Tao")

    def test_a_different_date_in_the_title_is_kept(self) -> None:
        self.assertEqual(name_title("November 15, 2026", "2026-11-16"), "November 15, 2026")

    def test_safe_name_strips_windows_characters(self) -> None:
        self.assertEqual(safe_name('A: "B"/C?*. '), "A BC")
        self.assertEqual(safe_name("..."), "untitled")

    def test_plan_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            show = os.path.join(tmp, LWT)
            stem = os.path.join(show, "Season 13", "Last Week Tonight with John Oliver - S13E21 - "
                                                   "October 11, 2026 [WEBDL-1080p] [h264 EAC3]")
            video = write(stem + ".mkv", "v")
            write(stem + ".nfo", episode_nfo("October 11, 2026: Generic Drugs", "2026-10-11", 13, 21, "Drugs."))
            plan = make_plan(video, config(podcast_root="/mnt/print/Podcasts"))
            assert plan is not None
            self.assertEqual(plan.output, "/mnt/print/Podcasts/Last Week Tonight with John Oliver/"
                                          "2026-10-11 - Generic Drugs.m4a")
            self.assertEqual(plan.title, "October 11, 2026: Generic Drugs")
            self.assertEqual(plan.description, "Drugs.")

    def test_topic_from_the_file_name_when_the_nfo_has_only_the_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stem = os.path.join(tmp, LWT, "Season 13", "Last Week Tonight with John Oliver - S13E27 - "
                                                       "October 25, 2026 - Republican Extremism [WEBDL-1080p]")
            video = write(stem + ".mkv", "v")
            write(stem + ".nfo", episode_nfo("October 25, 2026", "2026-10-25", 13, 27, "Extremism."))
            plan = make_plan(video, config(podcast_root="/p"))
            assert plan is not None
            self.assertEqual(plan.title, "October 25, 2026 - Republican Extremism")
            self.assertEqual(os.path.basename(plan.output), "2026-10-25 - Republican Extremism.m4a")
            self.assertEqual(plan.description, "Extremism.")

    def test_date_only_everywhere_stays_date_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stem = os.path.join(tmp, LWT, "Season 13", "Last Week Tonight with John Oliver - S13E30 - "
                                                       "November 15, 2026 [WEBDL-1080p]")
            video = write(stem + ".mkv", "v")
            write(stem + ".nfo", episode_nfo("November 15, 2026", "2026-11-15", 13, 30))
            plan = make_plan(video, config(podcast_root="/p"))
            assert plan is not None
            self.assertEqual(plan.title, "November 15, 2026")
            self.assertEqual(os.path.basename(plan.output), "2026-11-15.m4a")

    def test_no_plan_for_other_shows(self) -> None:
        cfg: Config = config()
        self.assertIsNone(make_plan("/library/tv/Taskmaster (2015)/Season 1/Taskmaster - S01E01.mkv", cfg))


if __name__ == "__main__":
    unittest.main()
