Turns the episodes of chosen TV shows (Sonarr tag `podcast`, a `.podcast` file in the show folder, or the show list) into podcast
episodes for Audiobookshelf.

- **Never touches the video.** It is only read; a new audio file is written into the podcast library.
- **Episode metadata** from the `.nfo` that matches the episode's air date (or SxxEyy), even if it lies beside
  another file; the episode thumbnail is embedded as cover art.
- **Podcast metadata:** `cover.jpg` and an ABS `metadata.json` with the show's description, written once.
- **Segment chapters:** chapters in the file, else subtitle cues ("And now this", "our main story tonight"), else
  ad breaks (black frames + silence).

Put it **before** Bitrate Shrink in the library's file-test flow, and point *Podcast library folder* at the folder
ABS reads podcasts from.
