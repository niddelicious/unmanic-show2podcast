"""What gets queued, what the worker writes, and that the video is never touched."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from typing import Any, Dict, List

from helpers import TVSHOW_NFO, config, episode_nfo, write
import plugin
from plugin import (decide, ensure_podcast_folder, export_command, make_plan, on_library_management_file_test,
                    on_postprocessor_file_movement, on_worker_process, podcast_metadata, same_file_content)

DS = "The Daily Show (1996)"
HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


class LibraryCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "Podcasts")
        self.profile = os.path.join(self.tmp.name, "profile")
        os.environ["SHOW2PODCAST_PROFILE"] = self.profile
        self.show = os.path.join(self.tmp.name, "tv", DS)
        write(os.path.join(self.show, "tvshow.nfo"), TVSHOW_NFO)
        self.season = os.path.join(self.show, "Season 31")
        stem = os.path.join(self.season, "The Daily Show - 2026-12-09 - Terence Tao [WEBDL-720p] [h264 EAC3]")
        self.video = write(stem + ".mkv", "video")
        write(os.path.join(self.season, "The Daily Show - 2026-12-10 - Jim Morrison.nfo"),
              episode_nfo("Terence Tao", "2026-12-09", 31, 141, plot="Mathematician Terence Tao."))
        self.cfg = config(podcast_root=self.root)
        plugin._NFO_CACHE.clear()
        self._load_config = plugin.load_config
        plugin.load_config = lambda library_id=None: self.cfg

    def tearDown(self) -> None:
        plugin.load_config = self._load_config
        os.environ.pop("SHOW2PODCAST_PROFILE", None)
        self.tmp.cleanup()


class DecideTest(LibraryCase):
    def test_new_episode_is_queued(self) -> None:
        d = decide(self.video, self.cfg, {})
        self.assertTrue(d.queue, d.reason)
        assert d.plan is not None
        self.assertEqual(d.plan.output, os.path.join(self.root, "The Daily Show", "2026-12-09 - Terence Tao.m4a"))

    def test_exported_episode_is_not_queued(self) -> None:
        plan = make_plan(self.video, self.cfg)
        assert plan is not None
        self.assertFalse(decide(self.video, self.cfg, {plan.key: {}}).queue)

    def test_existing_output_is_not_queued(self) -> None:
        plan = make_plan(self.video, self.cfg)
        assert plan is not None
        write(plan.output, "audio")
        self.assertFalse(decide(self.video, self.cfg, {}).queue)

    def test_other_shows_and_files_are_not_queued(self) -> None:
        other = write(os.path.join(self.tmp.name, "tv", "Taskmaster", "Season 1", "Taskmaster - S01E01.mkv"), "v")
        self.assertFalse(decide(other, self.cfg, {}).queue)
        self.assertFalse(decide(os.path.join(self.season, "x.nfo"), self.cfg, {}).queue)

    def test_old_episodes_can_be_skipped(self) -> None:
        self.assertFalse(decide(self.video, config(podcast_root=self.root, aired_since="2026-12-10"), {}).queue)
        self.assertTrue(decide(self.video, config(podcast_root=self.root, aired_since="2026-12-09"), {}).queue)

    def test_waits_for_metadata_counted_from_the_air_date(self) -> None:
        fresh = write(os.path.join(self.season, "The Daily Show - 2026-12-11 - Nobody.mkv"), "v")
        aired = datetime(2026, 12, 11, tzinfo=timezone.utc).timestamp()
        self.assertFalse(decide(fresh, self.cfg, {}, now=aired + 3600).queue)
        self.assertTrue(decide(fresh, self.cfg, {}, now=aired + 48 * 3600).queue)
        self.assertTrue(decide(fresh, config(podcast_root=self.root, metadata_wait_hours=0), {}, now=aired).queue)

    def test_a_rewritten_old_file_does_not_wait_again(self) -> None:
        old = write(os.path.join(self.season, "The Daily Show - 2026-11-12 - Nobody 720p h265.mkv"), "v")
        self.assertTrue(decide(old, self.cfg, {}, now=datetime(2026, 12, 14, tzinfo=timezone.utc).timestamp()).queue)

    def test_without_a_date_the_file_time_counts(self) -> None:
        folder = os.path.join(self.tmp.name, "tv", "Last Week Tonight with John Oliver", "Season 13")
        fresh = write(os.path.join(folder, "Last Week Tonight with John Oliver - S13E31.mkv"), "v")
        self.assertFalse(decide(fresh, self.cfg, {}).queue)
        self.assertTrue(decide(fresh, self.cfg, {}, now=time.time() + 48 * 3600).queue)


class FileTestRunnerTest(LibraryCase):
    def test_says_yes_for_a_new_episode(self) -> None:
        data: Dict[str, Any] = {"path": self.video, "library_id": 1}
        on_library_management_file_test(data)
        self.assertIs(data.get("add_file_to_pending_tasks"), True)

    def test_never_says_no(self) -> None:
        """A False would stop Unmanic asking Bitrate Shrink and the rest of the flow."""
        plan = make_plan(self.video, self.cfg)
        assert plan is not None
        write(plan.output, "audio")
        other = write(os.path.join(self.tmp.name, "tv", "Taskmaster", "Season 1", "Taskmaster - S01E01.mkv"), "v")
        for path in (self.video, other, os.path.join(self.season, "notes.txt")):
            data: Dict[str, Any] = {"path": path, "library_id": 1}
            on_library_management_file_test(data)
            self.assertNotIn("add_file_to_pending_tasks", data, path)


class PodcastFolderTest(LibraryCase):
    def test_writes_cover_and_metadata_once(self) -> None:
        write(os.path.join(self.show, "folder.jpg"), "cover")
        plan = make_plan(self.video, self.cfg)
        assert plan is not None
        self.assertEqual(ensure_podcast_folder(plan, self.cfg), ["cover from folder.jpg", "metadata.json"])
        with open(os.path.join(plan.podcast_dir, "metadata.json"), encoding="utf-8") as f:
            meta = json.load(f)
        self.assertEqual(meta["title"], "The Daily Show")
        self.assertTrue(meta["description"].startswith("The Daily Show's intrepid"))
        self.assertEqual(meta["genres"], ["Comedy", "News", "Talk Show"])

    def test_never_overwrites(self) -> None:
        write(os.path.join(self.show, "folder.jpg"), "new cover")
        plan = make_plan(self.video, self.cfg)
        assert plan is not None
        write(os.path.join(plan.podcast_dir, "cover.jpg"), "Nidde's cover")
        write(os.path.join(plan.podcast_dir, "metadata.json"), "{}")
        self.assertEqual(ensure_podcast_folder(plan, self.cfg), [])
        with open(os.path.join(plan.podcast_dir, "cover.jpg"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "Nidde's cover")

    def test_metadata_can_be_turned_off(self) -> None:
        cfg = config(podcast_root=self.root, write_podcast_metadata=False)
        plan = make_plan(self.video, cfg)
        assert plan is not None
        ensure_podcast_folder(plan, cfg)
        self.assertFalse(os.path.exists(os.path.join(plan.podcast_dir, "metadata.json")))

    def test_abs_metadata_fields(self) -> None:
        plan = make_plan(self.video, self.cfg)
        assert plan is not None
        meta = podcast_metadata(plan.show)
        for key in ("title", "author", "description", "genres", "language", "explicit"):
            self.assertIn(key, meta)


class CommandTest(LibraryCase):
    def test_tags_and_maps(self) -> None:
        plan = make_plan(self.video, self.cfg)
        assert plan is not None
        cmd = export_command(plan, self.cfg, 0, "/tmp/out.m4a", "/tmp/chapters.txt")
        joined = " ".join(cmd)
        self.assertIn("-map 0:a:0", joined)
        self.assertIn("-map_chapters 1", joined)  # no cover: the chapters file is input 1
        self.assertIn("-map_metadata 1", joined)  # chapter titles come along; never "-1" with chapters
        self.assertNotIn("-map_metadata -1", joined)
        self.assertNotIn("-map_metadata 0", joined)  # the video's own tags are never copied
        self.assertIn("title=Terence Tao", cmd)
        self.assertIn("comment=Mathematician Terence Tao.", cmd)
        self.assertIn("date=2026-12-09", cmd)
        self.assertIn("album=The Daily Show", cmd)
        self.assertEqual(cmd[-3:], ["-f", "mp4", "/tmp/out.m4a"])
        self.assertNotIn("0:v:0", joined)  # the video stream is never copied

    def test_cover_and_no_chapters(self) -> None:
        write(os.path.join(self.season, "The Daily Show - 2026-12-10 - Jim Morrison-thumb.jpg"), "thumb")
        plugin._NFO_CACHE.clear()
        plan = make_plan(self.video, self.cfg)
        assert plan is not None and plan.cover is not None
        cmd = export_command(plan, self.cfg, 1, "/tmp/out.m4a", None)
        joined = " ".join(cmd)
        self.assertIn("-map 1:v:0", joined)
        self.assertIn("attached_pic", joined)
        self.assertIn("-map_chapters -1", joined)
        self.assertIn("-map_metadata -1", joined)
        self.assertIn("-map 0:a:1", joined)

    def test_mp3(self) -> None:
        cfg = config(podcast_root=self.root, audio_format="mp3", audio_bitrate_kbps=64)
        plan = make_plan(self.video, cfg)
        assert plan is not None
        cmd = export_command(plan, cfg, 0, "/tmp/out.mp3", None)
        self.assertTrue(plan.output.endswith(".mp3"))
        self.assertIn("libmp3lame", cmd)
        self.assertIn("64k", cmd)
        self.assertIn("mp3", cmd[-2:])


class PostprocessorTest(unittest.TestCase):
    def test_unchanged_copy_is_not_written_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = write(os.path.join(tmp, "src.mkv"), data=os.urandom(10_000))
            copy = os.path.join(tmp, "cache.mkv")
            shutil.copyfile(src, copy)
            data: Dict[str, Any] = {"source_data": {"abspath": src}, "file_in": copy, "run_default_file_copy": True,
                                    "remove_source_file": False, "copy_file": None}
            on_postprocessor_file_movement(data)
            self.assertFalse(data["run_default_file_copy"])
            self.assertFalse(data["remove_source_file"])

    def test_changed_file_is_left_to_unmanic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = write(os.path.join(tmp, "src.mkv"), data=b"a" * 10_000)
            new = write(os.path.join(tmp, "cache.mkv"), data=b"a" * 9_999 + b"b")
            data: Dict[str, Any] = {"source_data": {"abspath": src}, "file_in": new, "run_default_file_copy": True}
            on_postprocessor_file_movement(data)
            self.assertTrue(data["run_default_file_copy"])
            self.assertFalse(same_file_content(src, os.path.join(tmp, "missing")))

    def test_long_files_compare_head_and_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a = write(os.path.join(tmp, "a"), data=b"x" * 100 + b"y")
            b = write(os.path.join(tmp, "b"), data=b"x" * 100 + b"z")
            self.assertFalse(same_file_content(a, b, chunk=16))


def make_video(path: str) -> None:
    """60 s test video: 25 s of picture and tone, 2 s black + silence, 33 s of picture and tone."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    v = ("color=c=gray:s=160x90:d=25[a];color=c=black:s=160x90:d=2[b];color=c=gray:s=160x90:d=33[c];"
         "[a][b][c]concat=n=3:v=1:a=0[v]")
    a = ("sine=f=440:d=25[x];anullsrc=r=44100:cl=mono,atrim=0:2[y];sine=f=440:d=33[z];"
         "[x][y][z]concat=n=3:v=0:a=1[aud]")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-filter_complex", f"{v};{a}", "-map", "[v]", "-map", "[aud]",
                    "-c:v", "mpeg4", "-c:a", "aac", "-metadata:s:a:0", "language=eng", path], check=True)


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg and ffprobe")
class EndToEndTest(LibraryCase):
    def test_worker_writes_an_episode_and_leaves_the_video_alone(self) -> None:
        os.remove(self.video)
        make_video(self.video)
        write(os.path.join(self.season, "The Daily Show - 2026-12-10 - Jim Morrison-thumb.jpg"),
              data=subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=64x36",
                                   "-frames:v", "1", "-f", "mjpeg", "-"], check=True, capture_output=True).stdout)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64", "-frames:v", "1",
                        os.path.join(self.show, "folder.jpg")], check=True)
        plugin._NFO_CACHE.clear()
        before = os.stat(self.video)
        with open(self.video, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        self.cfg = config(podcast_root=self.root, min_part_seconds=10)
        cache = os.path.join(self.tmp.name, "cache", "task")
        data: Dict[str, Any] = {"file_in": self.video, "original_file_path": self.video,
                                "file_out": os.path.join(cache, "out.mkv"), "library_id": 1}
        on_worker_process(data)
        log: List[str] = data["worker_log"]
        self.assertEqual(data["exec_command"], [], "Unmanic must run nothing on the video")
        out = os.path.join(self.root, "The Daily Show", "2026-12-09 - Terence Tao.m4a")
        self.assertTrue(os.path.exists(out), "".join(log))
        self.assertTrue(os.path.exists(os.path.join(self.root, "The Daily Show", "cover.jpg")))
        self.assertTrue(os.path.exists(os.path.join(self.root, "The Daily Show", "metadata.json")))
        self.assertEqual([n for n in os.listdir(os.path.join(self.root, "The Daily Show")) if n.endswith(".part")], [])

        info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters",
                                          "-of", "json", out], check=True, capture_output=True).stdout)
        tags = {k.lower(): v for k, v in info["format"]["tags"].items()}
        self.assertEqual(tags["title"], "Terence Tao")
        self.assertEqual(tags["album"], "The Daily Show")
        self.assertEqual(tags["comment"], "Mathematician Terence Tao.")
        self.assertTrue(tags["date"].startswith("2026-12-09"))
        self.assertEqual(len(info["chapters"]), 2, "".join(log))
        self.assertEqual([c.get("tags", {}).get("title") for c in info["chapters"]], ["Part 1", "Closing"])
        self.assertAlmostEqual(float(info["chapters"][1]["start_time"]), 27.0, delta=0.6)
        kinds = [s["codec_type"] for s in info["streams"]]
        self.assertEqual(kinds.count("audio"), 1)
        self.assertEqual(kinds.count("video"), 1)  # the embedded cover, nothing of the episode's video
        self.assertLessEqual(set(kinds), {"audio", "video", "data"})  # newer ffmpeg adds a chapter text track
        self.assertEqual(sum(1 for s in info["streams"] if s.get("disposition", {}).get("attached_pic")), 1)

        after = os.stat(self.video)
        self.assertEqual((before.st_ino, before.st_mtime_ns, before.st_size),
                         (after.st_ino, after.st_mtime_ns, after.st_size))
        with open(self.video, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), digest)

        exported = plugin.load_exported()
        self.assertEqual(list(exported), ["the daily show|2026-12-09"])
        self.assertEqual(exported["the daily show|2026-12-09"]["chapter_source"], "ad breaks")
        self.assertFalse(os.path.exists(os.path.join(cache, "show2podcast")))

        # A second run does nothing.
        data2: Dict[str, Any] = {"file_in": self.video, "original_file_path": self.video,
                                 "file_out": os.path.join(cache, "out.mkv")}
        on_worker_process(data2)
        self.assertIn("already a podcast episode", "".join(data2["worker_log"]))

    def test_failed_export_leaves_nothing_behind(self) -> None:
        # "video" is a text file: ffprobe finds no audio.
        cfg = config(podcast_root=self.root)
        plan = make_plan(self.video, cfg)
        assert plan is not None
        log: List[str] = []
        self.assertIsNone(plugin.export(plan, cfg, os.path.join(self.tmp.name, "work"), log))
        self.assertFalse(os.path.exists(self.root))
        self.assertIn("no audio", "".join(log))


if __name__ == "__main__":
    unittest.main()
