# Beat assets

Meme sounds and overlay images for the edit layer. The judge marks moments in a clip with a
tag (`shock`, `fail`, ...); the renderer picks a random file from that tag's folder and drops
it on the beat. Adding or removing files needs no code change.

```
beats/
  <tag>/
    sfx/   sounds   (.wav .mp3 .ogg)
    img/   overlays (.png with transparency; .gif/.webp animated also fine)
  manifest.yaml     where each file came from (optional, but fill it in)
```

## Tags

| tag         | use it for                                              |
|-------------|---------------------------------------------------------|
| `shock`     | jump scares, "WHAT", jaw-drop moments                   |
| `laugh`     | something is just funny                                 |
| `fail`      | someone messes up, falls, loses                         |
| `hype`      | big win, crowd goes crazy, flex                         |
| `rage`      | yelling, tilt, anger                                    |
| `cringe`    | secondhand embarrassment                                |
| `awkward`   | dead silence, weird pause, "uhh"                        |
| `wholesome` | sweet / heartfelt moments                               |
| `generic`   | neutral impacts and whooshes for zoom punches and cuts  |

Aim for 3-5 sounds and 3-5 images per tag. More variety = clips look less templated.

## Trimming

You don't trim files yourself. After adding sounds, run:

    uv run clipbot beats analyze

It adds new files to `manifest.yaml` and measures, for each sound, where it really starts (`in`, dead
air skipped), where it ends (`out`) and its moment of impact (`hit`). The renderer puts `hit` exactly
on the beat, so a build-up plays before it. Originals are never modified. If a trim sounds wrong, edit
the numbers in `manifest.yaml`; `analyze` never overwrites values that are already there
(`--force` re-measures everything).

To hear every sound the way the renderer plays it (trimmed and levelled), one WAV per tag:

    uv run clipbot beats preview          # → cache/beats_preview/<tag>.wav

A sound plays its trimmed length; it's cut with a short fade where the next beat's sound starts, at
the end of the clip, or after `beats.max_sfx_s` (4 s). Tuning knobs (loudness, ducking, image size and
position, beats per clip) are under `beats:` in clipbot.yaml (see `BeatsCfg` in src/clipbot/config.py).

## File guidelines

- **Sounds:** any length and loudness; `analyze` handles dead air and levelling. Shorter (under ~2 s)
  works best as a punchline. A file with several phrases in it is better split into separate files.
- **Images:** PNG with a transparent background, around 400-800 px on the long side.
  Animated GIF/WebP works if it's short (under ~1 s).
- File names don't matter; avoid spaces if you can.

## Copyright

Any source works. Sounds are the real risk: YouTube's Content ID matches audio, so a claimed
sound can redirect a video's ad revenue. Images are rarely matched. If a clip gets claimed,
look the asset up in `manifest.yaml` and delete that file.

Media files in this folder are git-ignored; only this README, the manifest and the empty
folders are committed. Each rendered clip's sidecar JSON lists the assets it used (`render.beats`).
