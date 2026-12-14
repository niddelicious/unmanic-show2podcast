"""Segment chapters: ad breaks (The Daily Show) and subtitle cues (Last Week Tonight).
Numbers come from real episodes on Obsidian (DS 2026-12-10, LWT S13E30)."""
from __future__ import annotations

import unittest
from typing import List, Tuple

import helpers  # noqa: F401  (puts the plugin on sys.path)
from plugin import (Chapter, Cue, break_points, chapters_from_cues, chapters_from_probe, embedded_subtitle_index,
                    ffmetadata, name_parts, parse_detect_log, parse_srt, parts_from_points)

DS_DURATION = 2020.03
DS_BLACK: List[Tuple[float, float]] = [(0.0, 2.37), (763.26, 764.80), (944.54, 946.05), (1966.40, 1968.07),
                                       (2015.28, 2015.38), (2017.82, 2019.99), (1200.0, 1200.2)]
DS_SILENCE: List[Tuple[float, float]] = [(0.0, 2.5), (763.0, 765.0), (944.4, 946.2), (1966.2, 1968.3),
                                         (195.0, 195.4), (2015.2, 2015.6), (2017.8, 2020.0)]
LWT_DURATION = 2600.50


def cue(start: float, text: str) -> Cue:
    return Cue(start, start + 1.0, text)


LWT_CUES = [cue(31.86, 'WELCOME TO "LAST WEEK TONIGHT"!'), cue(300.0, "AND NOW, LET'S TALK ABOUT"),
            cue(632.97, "AND NOW THIS."), cue(633.97, "Announcer: AND NOW,"), cue(744.08, "John: MOVING ON."),
            cue(744.58, "OUR MAIN STORY TONIGHT CONCERNS"), cue(1116.95, "AND FINALLY, WHEN IT COMES TO"),
            cue(2030.36, "AND NOW THIS."), cue(2031.36, "Announcer: AND NOW,"), cue(2133.47, "John: MOVING ON."),
            cue(2563.39, "THAT'S OUR SHOW AND THAT'S OUR"), cue(2567.93, "GOOD NIGHT!")]

DS_CUES = [cue(30.30, 'WELCOME TO "THE DAILY SHOW!"'), cue(748.78, "WHEN WE COME BACK, WE FIND OUT"),
           cue(774.60, 'Michael: WELCOME BACK TO "THE DAILY SHOW."'),
           cue(948.25, '"THE DAILY SHOW." MY GUEST TONIGHT IS AN ELITE'),
           cue(1555.57, "ARE GOING TO COME BACK"), cue(1967.81, "THAT'S OUR SHOW FOR TONIGHT."),
           cue(1981.04, 'NOW HERE IT IS, YOUR "MOMENT OF ZEN."')]


class AdBreakTest(unittest.TestCase):
    def test_daily_show_breaks(self) -> None:
        points = break_points(DS_BLACK, DS_SILENCE, DS_DURATION)
        self.assertEqual(points, [764.8, 946.05, 1968.07])

    def test_black_without_silence_is_not_a_break(self) -> None:
        self.assertEqual(break_points([(1200.0, 1200.2)], [(195.0, 195.4)], DS_DURATION), [])

    def test_silence_without_black_is_not_a_break(self) -> None:
        self.assertEqual(break_points([], [(500.0, 501.0)], DS_DURATION), [])

    def test_breaks_at_the_very_start_and_end_are_ignored(self) -> None:
        self.assertEqual(break_points([(1.0, 2.0), (2015.28, 2015.38)], [(0.0, 3.0), (2015.0, 2016.0)], DS_DURATION),
                         [])

    def test_daily_show_parts(self) -> None:
        parts = parts_from_points([764.8, 946.05, 1968.07], DS_DURATION, 60)
        self.assertEqual([(round(p.start), round(p.end)) for p in parts], [(0, 765), (765, 946), (946, 1968),
                                                                          (1968, 2020)])
        self.assertEqual([p.title for p in parts], ["Part 1", "Part 2", "Part 3", "Closing"])

    def test_short_middle_part_merges_into_the_one_before(self) -> None:
        parts = parts_from_points([600.0, 630.0, 1200.0], 1800.0, 60)
        self.assertEqual([(p.start, p.end) for p in parts], [(0.0, 630.0), (630.0, 1200.0), (1200.0, 1800.0)])

    def test_short_first_part_joins_the_next(self) -> None:
        parts = parts_from_points([20.0, 900.0], 1800.0, 60)
        self.assertEqual([(p.start, p.end) for p in parts], [(0.0, 900.0), (900.0, 1800.0)])

    def test_tiny_last_part_merges(self) -> None:
        parts = parts_from_points([900.0, 1795.0], 1800.0, 60)
        self.assertEqual([(p.start, p.end) for p in parts], [(0.0, 900.0), (900.0, 1800.0)])

    def test_no_breaks_no_chapters(self) -> None:
        self.assertEqual(parts_from_points([], 1800.0, 60), [])
        self.assertEqual(parts_from_points([10.0], 1800.0, 60), [])

    def test_parse_detect_log(self) -> None:
        log = ("[blackdetect @ 0x1] black_start:763.26 black_end:764.8 black_duration:1.54\n"
               "[silencedetect @ 0x2] silence_start: 763\n"
               "[silencedetect @ 0x2] silence_end: 765 | silence_duration: 2\n"
               "[silencedetect @ 0x2] silence_start: 1999.5\n")  # never ended: dropped
        black, silence = parse_detect_log(log)
        self.assertEqual(black, [(763.26, 764.8)])
        self.assertEqual(silence, [(763.0, 765.0)])


class CueChapterTest(unittest.TestCase):
    def test_last_week_tonight_segments(self) -> None:
        chapters = chapters_from_cues(LWT_CUES, LWT_DURATION)
        self.assertEqual([(c.title, round(c.start)) for c in chapters],
                         [("Headlines", 0), ("And Now This", 633), ("Main Story", 744), ("And Now This", 2030),
                          ("Moving On", 2133), ("Sign-off", 2563)])
        self.assertAlmostEqual(chapters[-1].end, LWT_DURATION)
        for a, b in zip(chapters, chapters[1:]):
            self.assertEqual(a.end, b.start)

    def test_daily_show_cues_alone_give_no_chapters(self) -> None:
        # "That's our show" is not a story marker: ad breaks are better for this show.
        self.assertEqual(chapters_from_cues(DS_CUES, DS_DURATION), [])

    def test_no_cues_no_chapters(self) -> None:
        self.assertEqual(chapters_from_cues([], 1800.0), [])

    def test_markers_in_the_cold_open_are_ignored(self) -> None:
        self.assertEqual(chapters_from_cues([cue(20.0, "And now this.")], 1800.0), [])

    def test_names_for_daily_show_parts(self) -> None:
        parts = parts_from_points([764.8, 946.05, 1968.07], DS_DURATION, 60)
        named = name_parts(parts, DS_CUES)
        self.assertEqual([c.title for c in named], ["Headlines", "Part 2", "Interview", "Sign-off"])

    def test_names_without_cues_stay_numbered(self) -> None:
        parts = parts_from_points([764.8, 946.05, 1968.07], DS_DURATION, 60)
        self.assertEqual([c.title for c in name_parts(parts, [])], ["Part 1", "Part 2", "Part 3", "Closing"])


class SubtitleParsingTest(unittest.TestCase):
    SRT = ("\ufeff1\r\n00:12:24,420 --> 00:12:27,600\r\n<i>- Michael: LOBSTER,</i>\r\nEVERYBODY!\r\n\r\n"
           "2\n00:00:30,300 --> 00:00:32,000\nWELCOME\n\nnot a cue\n\n3\n01:02:03.5 --> 01:02:04.5\n{\\an8}TOP\n")

    def test_parse_srt(self) -> None:
        cues = parse_srt(self.SRT)
        self.assertEqual([round(c.start, 2) for c in cues], [30.3, 744.42, 3723.5])
        self.assertEqual(cues[1].text, "- Michael: LOBSTER, EVERYBODY!")
        self.assertEqual(cues[2].text, "TOP")

    def test_parse_garbage(self) -> None:
        self.assertEqual(parse_srt("nothing here"), [])

    def test_embedded_track_choice(self) -> None:
        raw = {"streams": [
            {"codec_type": "video"},
            {"codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}},
            {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng", "title": "English (SDH)"}},
            {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}},
        ]}
        self.assertEqual(embedded_subtitle_index(raw), 2)  # among subtitle streams: plain English text

    def test_no_text_subtitles(self) -> None:
        raw = {"streams": [{"codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"}]}
        self.assertIsNone(embedded_subtitle_index(raw))
        self.assertIsNone(embedded_subtitle_index(None))


class FileChapterTest(unittest.TestCase):
    def test_chapters_in_the_file(self) -> None:
        raw = {"chapters": [{"start_time": "0.0", "end_time": "600.0", "tags": {"title": "Intro"}},
                            {"start_time": "600.0", "end_time": "1200.0"}]}
        self.assertEqual(chapters_from_probe(raw), [Chapter(0.0, 600.0, "Intro"), Chapter(600.0, 1200.0, "Part 2")])

    def test_a_single_chapter_is_not_segments(self) -> None:
        raw = {"chapters": [{"start_time": "0.0", "end_time": "600.0"}]}
        self.assertEqual(chapters_from_probe(raw), [])
        self.assertEqual(chapters_from_probe(None), [])

    def test_ffmetadata_escapes(self) -> None:
        text = ffmetadata([Chapter(0.0, 1.5, "A=B; #1"), Chapter(1.5, 3.0, "C")])
        self.assertTrue(text.startswith(";FFMETADATA1\n"))
        self.assertIn("START=1500\nEND=3000\ntitle=C\n", text)
        self.assertIn("title=A\\=B\\; \\#1\n", text)


if __name__ == "__main__":
    unittest.main()
