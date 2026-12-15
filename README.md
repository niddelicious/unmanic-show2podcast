# unmanic-show2podcast

An [Unmanic](https://docs.unmanic.app/) plugin repository with one plugin, **Show2Podcast**. It turns the episodes of
chosen TV shows (or YouTube channels) into podcast episodes for [Audiobookshelf](https://www.audiobookshelf.org/)
(ABS), one podcast per show.

| Plugin | ID | What it does |
| --- | --- | --- |
| [Show2Podcast](#show2podcast) | `show2podcast` | Writes an audio episode with metadata, cover and segment chapters for every new episode of chosen shows |

The layout is the same as [unmanic-bitrate-shrink](https://git.nidde.nu/Python/unmanic-bitrate-shrink): plugins in
`source/<plugin_id>/`, built by CI into the `repo` branch.

In Unmanic, go to **Plugins → Add new → Add repository** and add:

```
https://raw.githubusercontent.com/niddelicious/unmanic-show2podcast/repo/repo.json
```

Unmanic fetches repositories through `api.unmanic.app`, which only accepts GitHub-hosted ones, so Forgejo push-mirrors
this repository to [GitHub](https://github.com/niddelicious/unmanic-show2podcast) and every URL in the published
`repo.json` points there, not at git.nidde.nu.

## Show2Podcast

The video is **only read, never changed**. Library files are often hardlinked to seeding torrents, so the plugin
writes a new audio file into the podcast library, and its post-processor stops Unmanic from copying its
unchanged cache copy back over the original.

### Which shows

The library can be the whole TV folder (shared with Bitrate Shrink); only chosen shows are podcasted. Any one of
these chooses a show:

- **Sonarr tag** `podcast` on the series. The plugin asks Sonarr's API (URL and API key in the settings) which
  series carry the tag and matches them to show folders by folder name. Answers are cached for 10 minutes.
- **Marker file** `.podcast` in the show's folder (for libraries without Sonarr, e.g. YouTube).
- **Show list** in the settings (folder names, year optional).

If Sonarr can't be reached, the marker file and the list still work.

### Output

For each episode of a chosen show that is not a podcast episode yet:

```
<podcast root>/<Show>/
  cover.jpg                         folder.jpg/poster.jpg, else Sonarr's poster, else the newest season poster (only if missing)
  metadata.json                     ABS podcast metadata: title, author, description, genres (only if missing)
  2026-12-09 - Terence Tao.m4a      AAC 96 kbps stereo
```

Each episode carries, as tags ABS reads: `title`, `comment`/`description` (the episode's overview), `date` (air
date), `track`/`disc` (episode/season, when the file name has SxxEyy), `album`/`artist` (show, network). The
episode still is embedded as cover art (ABS shows one cover per podcast; other players show the episode's).

### Settings

| Setting | Default |
| --- | --- |
| Podcast library folder (inside Unmanic) | `/mnt/print/Podcasts` |
| Sonarr URL / API key / tag | `http://sonarr:8989` / empty (Sonarr off) / `podcast` |
| Marker file name | `.podcast` (empty = off) |
| Show list | empty |
| Audio format / bitrate | M4A (AAC) or MP3 / 96 kbps |
| Chapters / shortest ad-break part | auto, from the file, subtitles, ad breaks or off / 60 s |
| Embed episode cover / write `metadata.json` | on / on |
| Fallback podcast descriptions (`Show = text` per line) / podcast author | Last Week Tonight's / empty (network, else show) |
| Only episodes aired since / hours to wait for metadata after the air date | empty / 36 |

### Where the metadata comes from

- **Episodes:** Sonarr's episode (by SxxEyy, else by air date): title, overview and still. Without Sonarr, or for
  what it lacks: the Kodi-style `.nfo` files Jellyfin/Sonarr write next to each video. The `.nfo` beside a file is used
  only if its air date (or SxxEyy) matches the file name; otherwise the folder is searched for the `.nfo` that does.
  (Jellyfin wrote every Daily Show `.nfo` with the previous day's episode in it.) The thumbnail is the one beside
  the matching `.nfo`. An episode with no matching `.nfo` waits until `metadata_wait_hours` (36) after its air date, then is
  exported with what the file name says. When the `.nfo` title is only the date, the topic from the file name is kept.
- **Podcast:** Sonarr's overview, genres and network, else `tvshow.nfo`, else the description in the settings
  (*Last Week Tonight* has one built in). Cover as above.

### Segment chapters

Chapters are written into the file before ABS sees it (ABS reads chapters only when it first adds an episode).
In *auto* mode, the first that works:

1. **Chapters already in the video.**
2. **Subtitle cues:** an `.srt` next to the video, else a text subtitle track inside it. "And now this",
   "Moving on", "our main story tonight" and "that's our show" start chapters: *Headlines, And Now This, Main Story,
   And Now This, Moving On, Sign-off* on a typical *Last Week Tonight* (HBO has no ad breaks to find).
3. **Ad breaks:** black frames that coincide with silence (`blackdetect` + `silencedetect`, one decode of the video),
   named from the subtitles where possible: *Headlines, Part 2, Interview, Sign-off* on *The Daily Show*.

### Setup in Unmanic

1. Install the zip (`show2podcast/show2podcast-<version>.zip` on the `repo` branch) under
   **Plugins → Install from zip**.
2. Add it to the TV library's flow **before Bitrate Shrink** in the *file test* step. Unmanic stops asking plugins
   once one answers yes or no; this plugin only ever answers yes (or nothing), Bitrate Shrink answers no for files
   it doesn't want.
3. Set **Podcast library folder** to where ABS's podcast library is mounted inside Unmanic (default
   `/mnt/print/Podcasts`, which is `E:\Podcasts` = ABS `/podcasts` on Obsidian).
4. Fill in the Sonarr API key (Sonarr: Settings → General → Security) and tag the series in Sonarr, or drop a
   `.podcast` file in a show folder.
5. In ABS, add a *Podcasts* library on that folder.

### Dry run

```
python3 plugin.py "/library/tv/The Daily Show (1996)/Season 31"            # what would be exported, and as what
python3 plugin.py --chapters "/library/tv/Last Week Tonight with John Oliver (2014)/Season 13/<file>.mkv"
SONARR_API_KEY=... python3 plugin.py /library/tv          # with Sonarr tags; or --show "The Daily Show"
```

Writes nothing. Exported episodes are recorded in `exported.json` in the plugin's profile folder; delete an entry
(and the audio file) to export an episode again.

## Development

- Typed Python, standard library only. Checks (what CI runs):
  `python3 scripts/build_repo.py --check`, `python3 -m unittest discover -s tests`,
  `(cd source/show2podcast && mypy --strict .)`, `mypy --strict scripts`,
  `MYPYPATH=source/show2podcast:source mypy --strict tests`.
- The end-to-end test builds a small video with ffmpeg and checks the episode, its chapters and that the video is
  byte-for-byte unchanged; it is skipped without ffmpeg.

## License

[AGPL-3.0-or-later](LICENSE).
