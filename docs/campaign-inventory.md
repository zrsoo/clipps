# Campaign inventory: what to clip for each joined campaign

The Content Rewards campaigns we've joined, and the exact source VODs and windows each one accepts. Recovered on 2026-12-06 from the MEGATRON session that first made it (the "inventory these top 4 for vods to clip" answer, Dec 6 02:00). Join status and budgets were re-checked on the laptop on 2026-12-06 evening.

All four are run by **Reach** (reachclipping.com). Shared rules: a clip pays only after **10,000 views** and approval; at least 50% of the audience must be US/UK/CA/AU/NZ; submit within **30 minutes** of posting; English captions, no logos, no AI video; **one strike bans you from every Reach campaign**. Check each campaign's rules page before posting.

| Campaign | Content Rewards ID | Pay | Budget left (Dec 6) | Clippers | Status here |
|---|---|---|---|---|---|
| Emiru | `71fd4b6c-f7d6-457f-a18d-843e3f8cc620` | $2 / 1k views, max $500 | $7,403 of $7,500 | 2 | Joined. Clipped: 15 clips, posted to YT/TikTok/X; Instagram in the queue |
| Nogla | `ae573d30-b451-4d3b-ac9b-2cd3f72edd11` | $2 / 1k views, max $500 | $4,240 of $5,000 | 3 | Joined. Clipped Dec 6: **no usable clips** (see below) |
| Pilat | `5f22a72a-9598-4d10-897e-e16ebc97ff0e` | $1 / 1k views, max $300 | $1,724 of $2,500 | 15 | Joined. Watched live on bad-omen since Dec 6 (`twitch:pilat`) |
| Expedia x IShowSpeed | `afeca1a0-f44c-46ad-8194-09d62b56589e` | $1 / 1k views, max $500 | $7,191 of $8,000 | 28 | Joined. Not clipped (low value, see below) |

Submit page for each: `https://contentrewards.com/c/campaigns/<ID>`.

## Emiru: about 4h12m of footage (done)

| VOD | Date | Length | Allowed window |
|---|---|---|---|
| Emiru, [v2944650569](https://www.twitch.tv/videos/2944650569) | Nov 29 | 7:43:21 | 5:34:02 – 7:39:02 (2h05m) |
| ExtraEmily, [v2944718982](https://www.twitch.tv/videos/2944718982) | Nov 29 | 6:28:26 | 4:11:11 – 6:18:36 (2h07m) |

Same Fortnite session from both sides, so moments repeat. Captions: `#fortnitecreative #uefn` and Emiru's or ExtraEmily's name. Rules: reachclipping.com/Emiru.

## Nogla: about 9h of footage, two sessions (done, nothing usable)

| VOD | Date | Length | Allowed window |
|---|---|---|---|
| Nogla, [v2928889524](https://www.twitch.tv/videos/2928889524) | Nov 14 | 2:42:15 | 0:00 – 2:42:14 (whole VOD) |
| Pastaroniravioli, [v2928896805](https://www.twitch.tv/videos/2928896805) | Nov 14 | 2:25:44 | 0:14:58 – 2:25:44 (2h11m) |
| Emerome, [v2932512087](https://www.twitch.tv/videos/2932512087) | Nov 18 | 2:38:00 | 0:15:19 – 2:19:09 (2h04m) |
| MooMooClover, [v2932480450](https://www.twitch.tv/videos/2932480450) | Nov 18 | 2:59:16 | 0:50:50 – 2:54:03 (2h03m) |

**Result (Dec 6, bad-omen):** all four windows replayed. 62 candidates, every one rejected by the judge (best 5/10; chat was thin, 530–1,050 messages per window). A second pass rendered every candidate into `review/` and the user agreed they were all bad. Not worth re-running.

Each clip must show a pair playing together as the main focus: Nogla with Pastaroniravioli, or Emerome with MooMooClover. Captions: `#fortnitecreative #uefn` and the creators' names. Rules: reachclipping.com/Nogla. These are the oldest VODs: Twitch deletes past broadcasts after about 60 days at most, so clip them first.

```powershell
uv run clipbot replay twitch:v2928889524
```
```powershell
uv run clipbot replay twitch:v2928896805 --start 00:14:58 --end 02:25:44
```
```powershell
uv run clipbot replay twitch:v2932512087 --start 00:15:19 --end 02:19:09
```
```powershell
uv run clipbot replay twitch:v2932480450 --start 00:50:50 --end 02:54:03
```

## Pilat: any stream, 50h+ available

Any of Pilat's Twitch streams counts (IRL, gambling, gaming). His 10 most recent archives as of Dec 5 (about 50 h):

- **Newest:** [v2950386768](https://www.twitch.tv/videos/2950386768) Dec 5, 4:29; [v2949277017](https://www.twitch.tv/videos/2949277017) Dec 4, 5:20 (cutting a Christmas tree, driving a U-Haul); [v2948215359](https://www.twitch.tv/videos/2948215359) Dec 3, 5:06 (Fortnite training); [v2947506877](https://www.twitch.tv/videos/2947506877) Dec 2, 3:13.
- **Best performing:** the GTA 6 playthroughs [v2932927228](https://www.twitch.tv/videos/2932927228) (Nov 19), [v2934250222](https://www.twitch.tv/videos/2934250222) (Nov 19), [v2935500864](https://www.twitch.tv/videos/2935500864) (Nov 20). All 9 of the campaign's top clips are from GTA 6 (best: 449k views), so these are well picked over.
- **Live:** `twitch:pilat` is in bad-omen's `clipbot.yaml` watch list since Dec 6. He streamed 25 times (~125 h) in the 30 days to Dec 6, usually starting 21:00–23:00 UTC. All four platforms pay; $1,724 of $2,500 was left on Dec 6.

Captions need `#Pilat`. Rules: reachclipping.com/Pilat.

## IShowSpeed / Expedia: only 6m42s of footage

The "11.6.26 stream" is [`Kyv61l2vF6M`](https://www.youtube.com/watch?v=Kyv61l2vF6M) ("ONE PIECE IS IN FORTNITE", started Nov 6 17:01 UTC, 2:53:11 long). Only **2:46:29 to the end** counts: the Expedia segment where Speed gives a fan (Hudson) a trip to Japan. The VOD has no chat replay. All 10 of the campaign's top clips show that one moment and 28 clippers have each posted a cut, so the bot adds little; if we do it, hand-cut 2–3 versions with different angles. The rated eval Speed clips (Jul/Sep streams) don't qualify.

## Before posting a new campaign's clips

The post queue matches clips to campaigns by the `channels` and `video_ids` in `buffer/post-queue.json`'s `campaigns` section. Emiru, Nogla and Pilat (channel `pilat`, any video, `#Pilat`) are in there; add any other campaign before its clips are queued, or they get posted without being submitted.
