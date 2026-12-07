# IShowSpeed eval clips: which ones we post

The user's 👍-rated IShowSpeed clips from the eval run `eval/runs/m3b` (ratings in `eval/runs/m3b/labels.jsonl`) are posted in batches to the general streamer-clips accounts. They belong to no campaign, so they're posted without being submitted. The Expedia x IShowSpeed campaign only takes Kyv61l2vF6M from 2:46:29 on, and none of these clips come from it. Every clip below scored 7/10 with the judge. Paths are under `eval/runs/m3b/clips/`.

Before picking a batch, check this file and `python scripts/post_queue.py list`. The queue also refuses a clip that's already in it (same source file).

## Batch 1: queued 2026-12-06 for the night of Dec 7 (slot C, 01:45 and 02:45)

Ten clips: YouTube, TikTok and X each get all ten. Instagram gets only #14. Queued under a cap of 10 a day; on 2026-12-06 the cap dropped to 3 per platform, so the batch spreads over about four nights (3 Speed clips a night on YouTube/TikTok/X; Instagram works through Emiru #1–#9 first, so #14's Reel comes about four nights later).

| Queue # | Platforms | Clip |
|---|---|---|
| 14 | YT, TikTok, IG, X | Speed begged a cockatoo to say green and it went for his ear 💀 |
| 15 | YT, TikTok, X | Speed lifted the FIRST EVER Creator Cup trophy 🏆 |
| 16 | YT, TikTok, X | Speed dance battled a BANANA then chased it down the street 🍌 |
| 17 | YT, TikTok, X | Speed put Celine on the FLOOR at the Creator Cup 💀 |
| 18 | YT, TikTok, X | Speed took a kid's bike then said 'I was testing you' 💀 |
| 19 | YT, TikTok, X | Speed put Jamal in timeout for wasting food 😭 |
| 20 | YT, TikTok, X | Speed FINALLY scored at the Creator Cup 😭 |
| 21 | YT, TikTok, X | Speed paid with $20 and still can't figure out his change 😭 |
| 22 | YT, TikTok, X | Speed tried teaching a fan to say 'picture' 😭 |
| 23 | YT, TikTok, X | Speed read the Texas fans' shirts out loud 💀 |

Campaign clips take the day's slots first. If Pilat (or another campaign) produces clips tonight, the last Speed clips and the Speed Instagram slot move to Dec 8 or later. `python scripts/post_queue.py list` shows what is still waiting.

Batch 1 clips #15–#23 aren't queued for Instagram. To post one there later, add `"instagram"` to that item's `todo` in `buffer/post-queue.json` while no posting run holds the lock. `add` can't do it: the queue refuses a second item for the same file.

## Not posted yet (16 clips)

**Held back on purpose:**
- Speed when Argentina scored in EXTRA TIME 😭🇦🇷 (`4FfnxFDr1rE`): a match watch-along, likely broadcast footage, so a copyright-hold risk.
- Speed's face-off ended with 'you are pissing me ON' 💀 (`4FfnxFDr1rE`): same VOD; check the footage first.
- a fan painted Ronaldo on a CONDOM for Speed 💀: platform guideline risk.
- a shirtless fan ran through security at Speed 😭: platform guideline risk.
- Speed told the tweaking fan to PUT SOME PANTS ON 💀: platform guideline risk.

**Creator Cup goals (`EmzR_UZI5tQ`): don't post.** On 2026-12-07 YouTube blocked the Creator Cup match/trophy clips (#15, #17) for copyright, so the user took the match footage out of the queue (#15, #17, #20 held). Clips from the same VOD away from the match (#14 cockatoo, #18 bike) passed YouTube's check.
- they scored on Team Speed off the SIDE of the boot 💀
- Speed with the ASSIST？？ Marlon ties it 2-2 🔥
- Team Speed went up 3-2 off pure chaos in the box 😤
- Team Speed scored right before halftime to go up 4-2 🔥
- Coringa chipped the keeper on Team Speed 💀
- PlaqueBoyMax hit a ROCKET for Team Speed 🚀
- Ochocinco still got it against Team Speed 😭
- Team Celine tied it 5-5 on Speed with a half-volley 😱
- Marlon scored late and Team Speed went up 6-5 🔥
- Marlon got the HAT TRICK for Team Speed 🎩
- Team Speed could NOT shake them off 😭 7-6

One more 👍 clip (`4FfnxFDr1rE_1783827140`, the late 2-1 Argentina lead) has no rendered file in m3b any more.
