# Clip methods

A **clip method** decides how a stream gets cut into clips. Every stream session runs exactly one method,
chosen per channel (and, optionally, per stream title). Rendering, the post-queue hand-off, sidecars and the
judge budget are shared by all methods.

| Method   | Finds clips by                                                     | Judge picks                                     | Used for |
|----------|--------------------------------------------------------------------|-------------------------------------------------|----------|
| `moment` | chat and audio spikes (`detect/`): a candidate window of up to 60 s | one continuous 10–20 s span                     | every channel by default |
| `rounds` | a rolling live transcript, cut at customer-round edges ("Next", "welcome") | the round's keep-segments, 45–120 s in total, in order | 7camilacampa7's store-roleplay streams |

## Config (`clipbot.yaml`)

```yaml
channels: ["twitch:7camilacampa7"]
channel_settings:
  twitch:7camilacampa7:
    method: rounds
    when_title: "(?i)pies?|shop|store|bakery|caf[eé]|restaurant|waiting line|order"  # else: moment
    overrides: {beats: {enabled: false}, effects: {speed_enabled: false}}  # no meme sounds or voice effects
methods:              # optional: per-method overrides on top of the method's built-in defaults
  rounds: {judge: {max_len_s: 120}}
```

A session's settings are built in this order, each layer overriding the one before:

1. The base settings: defaults, then `clipbot.yaml`, then `CLIPBOT_*` env.
2. The method's built-in defaults (`clip/methods.py`). For `rounds`: a 20-min buffer, 45–120 s clips, more frames,
   a longer judge timeout.
3. `methods.<name>` from the yaml.
4. `channel_settings.<channel>.overrides`.

`when_title` is a regex matched against the stream title when the session starts. If it doesn't match, the
session falls back to `moment`, but the channel's overrides still apply.

## Code map

- `clip/methods.py`: the `ClipMethod` registry (`moment`, `rounds`). For each method it defines:
  - the method's settings defaults;
  - the finder attached to the session;
  - the judge's system prompt and decision model;
  - how the judge input is built;
  - post-validation, which turns the decision into a `Finalized` with `segments`.
- `config.py`: `channel_settings`, `methods` and `settings_for(channel, title)`. The last one returns the method
  name and the merged `Settings` for a session.
- `detect/rounds.py`: `RoundFinder`, which keeps the `Detector` interface (lag, `candidates`, `summary()`).
  - It transcribes the ring buffer in chunks of about 30 s.
  - It looks for round edges and emits one candidate per round: from the previous edge to this one, plus some margin.
  - A round with no edge for `rounds.max_round_s` is emitted anyway, and the judge rejects it if it's incomplete.
- `clip/judge.py`: the judges take the method's prompt and decision model. `Finalized.segments` is the list of
  window-relative (start, end) pairs to keep, in output order. A moment clip has one.
- `clip/render.py`: with more than one segment, the window is trimmed into segments and concatenated, with short
  audio fades at each cut. Captions, the thumbnail and the rest are then placed in output time.
- `clip/prompts/rounds_system.md`: the rounds judge prompt.

## Rounds method details

- **Edges** (`detect/rounds.py` `find_edges`, on word timings):
  - A standalone "next" (her call for the next customer) is an edge. So is a greeting ("hi, welcome",
    "welcome to…", "what can I get you") at least `min_round_s` after the previous edge.
  - Whisper often merges "…take his pie. Next. Hello?" into one run-on segment with no punctuation. It also
    folds the silence after "next" into the word ("anniversary next(1.8 s) hello"). So "next" counts when
    there's a stop after it: punctuation, a ≥ 0.8 s pause, a stretched word (≥ 0.9 s), or a greeting right
    after. It must not be part of a sentence ("green is next", "the next one").
  - Which segments Whisper merges depends on where the 30 s chunks fall, so an edge can still be missed. Then
    the round runs until the next edge or the `max_round_s` timeout (12 min). The judge still finds the round
    inside that longer window.
  - Neither kind of edge needs to be perfect. The judge gets a window from the previous edge to this one, with
    margins, and sets the exact `round_start_s` / `round_end_s` itself.
- **Validation (2026-12-11),** pies stream v2949374747, 55:00–1:23:20:
  - 3 rounds found. 2 were accepted (117 s and 119 s, cut from 5–8 min rounds) and 1 rejected (5/10).
  - Transcribing the rendered clip shows it still reads as one story.
- **Judge:**
  - It keeps the whole exchange coherent: the greeting, the order and its twists, the funniest lines, the
    pie or food reveal, and the goodbye.
  - It cuts the filler: waiting, "hello? can you hear me?", silent pie-building, repeats.
  - It may open with a 1.5–5 s cold open: the funniest line, played first as the hook, then again in its place.
  - The usual rules apply: titles, hashtags, gambling, duplicates.
- **Length:** 45–120 s by default. X caps videos from accounts without Premium at 140 s. The post queue's upload copy
  (under 10 MB for the browser upload) drops to 720p when the bitrate would be too low for 1080p.

## Posting

`settings.only_channels` in the post queue file (set it with `scripts/post_queue.py only-channels <ch>...`; no
arguments clears it) limits `next` and `next-live` to clips from those channels. Since 2026-12-11 it's set to
7camilacampa7, so her clips post while the rest of the queue waits (see docs/open-gaps.md).
