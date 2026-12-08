# Posting schedule for campaign clips

When and how often to post clips for Content Rewards / Reach campaigns on YouTube Shorts, TikTok, Instagram Reels and X. Written 2026-12-06, from public 2026 studies and what we saw on our first day of posting. Review it after two weeks of our own analytics; see "Re-tune" below.

## Constraints that come first

These come from the campaign rules (reachclipping.com/Emiru) and our own accounts. They override any "best time" advice.

- **Submit within 30 minutes of posting.** A post that goes live while nobody is at the keyboard can't be submitted. So a slot only counts if someone (the user, or Claude driving the browser) is online at that time. Platform schedulers are no use until submission is automated.
- **At least 50% of the audience must be in native English-speaking countries** (US, CA, UK, AU, NZ). We post from Romania, so we time posts for **US Eastern evenings** and UK evenings, not for Romanian hours.
- **A clip pays only after 10,000 views** (MVR), and then on all its views. Spreading clips out so each gets its own test window beats dumping them all at once.
- **YouTube daily upload cap.** The channel was blocked ("daily upload limit reached") after about 10 Shorts in 24 hours. The window is rolling, not a calendar day.
- **YouTube copyright check.** Each upload takes about 5–8 minutes. Publishing early warns the video "may be limited or removed". Upload ahead of the slot, then publish once the check is clear.
- **No reposts, no botting, one strike bans you from every Reach campaign.** Never delete and re-upload a clip that underperformed.

## Daily slots

Post each clip to all four platforms in one slot, then submit all four within the 30 minutes.

| Slot | US Eastern | UK | Romania (winter, EET) | Romania (summer, EEST) | Why |
|---|---|---|---|---|---|
| **A: bridge** | 12:00 | 17:00 | **19:00** | **19:00** | US lunch and UK early evening. The only slot that's comfortable from Romania. |
| **B: after school** | 15:00–16:00 | 20:00–21:00 | **22:00–23:00** | **22:00–23:00** | Peak Shorts window (Fri 3–7 PM ET) and UK prime time. Young gaming audience. |
| **C: US prime time** | 19:00–20:00 | 00:00–01:00 | **02:00–03:00** | **02:00–03:00** | Evening is the strongest window for TikTok and Reels in most studies. Only usable if someone is awake. |

- **Chosen (2026-12-06): slot C, automated.** A scheduled task (`campaign-post-slot-c` in the Claude app) fires at **01:45 and 02:45 Romania time** (up to ~15 min later), and the approved clips are split between the two runs, up to 3 posts per platform a day (`settings.daily_cap` in the queue file; lowered from 10 on 2026-12-06 after the first day's posts got almost no views: new accounts, about 10 near-identical clips each in bursts). **Campaign clips go first:** a campaign clip queued late still takes that day's slots, and clips with no campaign (like the Speed eval batches) move to a later day when the slots run out. Each clip goes to all its platforms and is submitted to its campaign, if it has one. The posts start around 02:00 and 03:00. Clips that clear the judge's bar are approved automatically; near misses wait in `review/` until you rate them (`clipbot review --near-misses`, a 👍 queues the clip). Steps and guardrails: `docs/posting-runbook.md`. Queue: `python scripts/post_queue.py`. The runs happen on the laptop, **bad-omen**: the scheduled task lives in the Claude app there (a task only runs on the computer whose app it was created in), and posts through the Claude in Chrome extension in that laptop's browser. The laptop has to be on, plugged in and awake, with the Claude app and the browser open. Setup: `docs/posting-setup.md`.
- **Live clips (2026-12-07): posted as soon as they're ready.** Every clip cut live (campaign streams like Pilat's included) and every clip without a campaign goes to a separate live queue; slot C is now only for campaign clips cut from past VODs. The live queue is posted by a second scheduled task (`live-post-hourly`, every 5 minutes, around the clock), one clip per run to all its platforms, with no daily cap; they don't count against slot C's cap. Being early on a moment is the edge on heavily clipped streamers. A backlog (clips over 2 hours old) drains at one an hour. **Instagram: at most one Reel per 2 hours** (`settings.min_gap_min`, user 2026-12-08: 30 minutes after two "Confirm you're human" checks in one day, then 2 hours after a third at 19:20 even at the 30-minute pace): `next` and `next-live` leave Instagram out of `post_now` while it's inside the gap, so a new clip still goes to the other platforms at once, and the missed Reels catch up one per gap, newest first. Steps: the runbook's "Live runs" section.
- Slots A and B stay available for posting by hand.
- **Romania vs US Eastern:** Romania is 7 hours ahead of US Eastern most of the year. The gap drops to **6 hours** for about 2 weeks in March and 1 week in late October/early November, because the US and EU switch clocks on different dates. In those weeks the US times land one hour later on the Romanian clock.
- **Days:** post every day. For a gaming/streamer audience, weekends aren't dead. If you have to drop days, keep **Thu–Sat for Shorts** and **Tue–Thu for X / Reels / TikTok**, where the studies agree most.

## How often

| Platform | Per day (new account) | Notes |
|---|---|---|
| YouTube Shorts | **3–4**, at least 2–3 h apart | Keeps us well under the upload cap. vidIQ's study: more frequent posting correlates with growth. Metricool: the lift fades past about 35 a month for channels that also post long-form. |
| TikTok | **1–3** | Buffer (11.4M posts): 2–5 a week gives the biggest per-post lift, and 11+ a week gives the most per-post views. TikTok's own guidance is 1–4 a day. Median views stay flat, and volume buys more chances of a breakout. |
| Instagram Reels | **1–2** | |
| X | **2–4** | Cheap to post. Reach is limited while @clipzterr is a new account. |

A clip goes to all four platforms, so the per-clip rate is set by the strictest one: **about 3–4 clips a day** on all platforms. Keep a backlog and don't post a campaign's whole batch on day one.

## Order inside a slot (about 15 minutes)

1. **YouTube:** upload 10–15 minutes before the slot. Set the title, description `#fortnitecreative #uefn`, "not made for kids" and Public, then close the dialog so it saves as a draft. At the slot, once the content list shows "—" under Notifications, open "Editează schița" and publish.
2. **TikTok:** after upload it holds the post as "content under review / Only me" for about a minute. Content Rewards can't read a fresh TikTok link, so submit from the post's card in the Submit picker.
3. **Instagram:** Create → Post → crop **Original** (the default crop is square) → Share. Takes about 30–40 seconds.
4. **X:** submit by pasting the status link.
5. **Submit all four in Content Rewards** within 30 minutes of each going live.

## Re-tune after two weeks

These are generic benchmarks from vendor studies, and they disagree with each other. Once each account has some history, replace them with our own data:

- **YouTube:** Studio → Analytics → Audience → "When your viewers are on YouTube" and "Top geographies".
- **TikTok:** Studio → Analytics → Followers → most active times, and audience countries. Also check the share of US/UK viewers, since TikTok tends to show new accounts to local audiences first.
- **Instagram:** Insights → Total followers → Most active times.
- **Per clip:** note platform, slot, and views at 24 h and 72 h. Move a slot if it's clearly behind after about 10 clips.

## Sources

- YouTube Shorts timing: [SocialPilot](https://www.socialpilot.co/insights/best-time-to-post-on-youtube), [CoSchedule](https://coschedule.com/social-media-marketing/best-times-to-post-on-youtube-shorts), [Hopper HQ](https://www.hopperhq.com/blog/best-time-to-post-youtube-shorts/), [Adobe](https://www.adobe.com/express/learn/blog/best-times-to-post-youtube-shorts), [Blogging Wizard (Statusbrew data)](https://bloggingwizard.com/best-time-post-youtube-shorts/)
- TikTok timing: [Buffer, 7M posts](https://buffer.com/library/best-time-to-post-on-tiktok/), [Metricool](https://metricool.com/best-time-post-tiktok/), [Sprout Social](https://sproutsocial.com/insights/best-times-to-post-on-tiktok/)
- Instagram timing: [Sprout Social](https://sproutsocial.com/insights/best-times-to-post-on-instagram/), [Buffer, 9.6M posts](https://buffer.com/resources/when-is-the-best-time-to-post-on-instagram), [Adobe (Reels)](https://www.adobe.com/express/learn/blog/best-times-to-post-instagram-reels)
- X timing: [Sprout Social](https://sproutsocial.com/insights/best-times-to-post-on-twitter/), [Buffer, 8.7M posts](https://buffer.com/resources/best-time-to-post-on-twitter/)
- Frequency: [vidIQ upload-frequency study](https://vidiq.com/research/youtube-upload-frequency-study/), [vidIQ first-10-videos study](https://vidiq.com/research/youtube-first-10-videos-study/), [Metricool YouTube growth](https://metricool.com/how-to-grow-on-youtube/), [Buffer TikTok frequency, 11.4M posts](https://buffer.com/resources/how-often-should-you-post-on-tiktok/)
- Campaign rules: [reachclipping.com/Emiru](https://reachclipping.com/Emiru)
