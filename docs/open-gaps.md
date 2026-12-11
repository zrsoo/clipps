# Open gaps

Known problems we have decided to fix later. Each entry says what we saw, what we think causes it, and
the fix we have in mind. Remove an entry once its fix ships.

## Current state (2026-12-10, user's call)

Everything is paused until the reach gaps below are dealt with:

- **Posting is off.** The scheduled tasks `live-post-hourly` (every 5 min) and `campaign-post-slot-c` (01:45 and
  02:45) are disabled. Turn them back on from the scheduled tasks list.
- **The watcher is off.** The Windows task `clipbot-watch` is stopped and disabled, so it doesn't start at logon either.
  To restart it: `Enable-ScheduledTask -TaskName clipbot-watch; Start-ScheduledTask -TaskName clipbot-watch`.
- The queue keeps its approved, unposted items, including Rampage #124 from 2026-12-10 and the Instagram backlog.

## Reach: TikTok, YouTube and X hold our posts back

Views per platform, read 2026-12-10 for posts made 2026-12-06 to 2026-12-10:

| Platform  | Posts | Views  | Median per post | Notes                                                       |
|-----------|-------|--------|-----------------|-------------------------------------------------------------|
| Instagram | 62    | 6,523  | ~130            | Steady 100–200 a reel with 0 followers                      |
| YouTube   | 120   | 3,322  | 2               | 3 Shorts made 80% of the views (1,038 / 890 / 721)          |
| TikTok    | 115   | 1,612  | 0               | 69 posts at exactly 0 views; Speed clips got 1,560 of the views |
| X         | 122   | 497    | 4               | Best post 8 views; no likes at all                          |

Content Rewards: 2.2K counted views, $0.00 earned, all 66 submissions still pending.

### Gap 1: TikTok removed 9 posts in 48 hours

TikTok's System Notifications (on the web: Activity, then System Notifications) list 9 removals between 2026-12-07
and 2026-12-09. Each is matched below to a queue item by its post time:

| Removed for          | Queue items                                                                                 |
|----------------------|---------------------------------------------------------------------------------------------|
| Community Guidelines | Gambling: #87 (Pilat, $13K spin), #95 and #96 (Rampage, blackjack)                          |
| Community Guidelines | Sexual or crude: #44 ("grave digger"), #59 ("hard piss" and STDs), #64 ("PAYING to eat ass"), #94 ("two for one" roast) |
| Copyright            | #15 and #17 (Speed, Creator Cup match footage)                                              |

- A brand-new account with 9 removals is very likely ineligible for the For You feed for a while. TikTok's own
  guidelines say repeated For You violations can make a whole account ineligible.
- The per-post analytics don't show a reason: a 0-view post shows no "ineligible" notice.
- The account status page is only in the TikTok app (Settings > Account > Account status). It hasn't been checked yet.
- "Content under review / Only me" in TikTok Studio turned out to mean "removed". When we deleted #87, #95 and #96 on
  2026-12-10, TikTok had already taken them down.

Already fixed: the judge rejects gambling clips (commit 256c49c), and the Creator Cup clips are held.

Still open:
- Check the account status in the TikTok app.
- Add a judge rule that rejects sexual, drug and crude-body content, at least for TikTok. This conflicts with the
  current "post edgy titles" rule, so the user decides.

### Gap 2: YouTube viewers swipe away our Shorts

- YouTube shows no restriction on the channel: no strikes and no copyright claims. Four Shorts are age-restricted
  (18+): the three gambling clips and the "stuffed socks" clip.
- 84% of Shorts views come from the Shorts feed, so YouTube does try our Shorts on viewers.
- Only 34% of viewers stay to watch and 66% swipe away, so YouTube stops showing the Short to more people.
- Likely causes:
  - The framing. The stream footage is a small 16:9 strip in the middle, with blurred copies of it filling the frame
    above and below, and the source's own YouTube logo is visible.
  - YouTube's 2026-10-01 change. Shorts recommendations now favour original content. Re-uploaded clips with captions
    or template edits don't count as original
    (https://searchenginejournal.com/youtube-original-shorts-reposted-clips-reach/591774/).
- Fix idea: crop to the action so the clip fills the screen, and add edits that make the clip count as original.
  Also measure the swipe rate per hook.

### Gap 3: X gives a new account without Premium almost no reach

- Nothing is flagged on X: posts aren't marked as sensitive and there are no notices.
- With 0 followers and no Premium, X shows our posts to almost no one.
- Since 2026-05, accounts without Premium are capped at 50 posts a day. Our peak day was 36.
- Fix idea: drop X, or pay for Premium. It isn't worth the posting time as it stands.

### Gap 4: Too many posts, all the same, from brand-new accounts

- We posted up to 50 TikToks and 50 Shorts a day by day 3 of the accounts.
- Clipping guides suggest about 1–5 posts a day while an account is new. That is community advice, not a
  platform rule.
- The same file and caption go to all four platforms within minutes of each other.
- Fix idea: a daily cap per platform for live clips, taking the highest-scored clips first, instead of posting every
  accepted clip. The live queue has no cap today. See `docs/posting-runbook.md` and the `queue_for()` rules in
  `src/clipbot/post_queue.py`.
