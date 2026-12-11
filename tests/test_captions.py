import re

import pytest

from clipbot.clip.captions import (Word, ass_color, ass_time, build_ass, chunk_words, clean_words, text_width,
                                   wrap_hook)
from clipbot.clip.render import fg_geometry
from clipbot.config import CaptionsCfg


def w(start, end, text, prob=0.9):
    return {"start": start, "end": end, "word": text, "prob": prob}


def test_ass_color_and_time():
    assert ass_color("#FFE600") == "&H0000E6FF"
    assert ass_time(3725.456) == "1:02:05.46"


def test_chunking_rules():
    ws = [Word(0.0, 0.2, "I"), Word(0.25, 0.4, "CAN'T"), Word(0.45, 0.6, "BELIEVE"), Word(0.65, 0.8, "IT"),
          Word(1.5, 1.7, "BRO."), Word(1.75, 1.9, "WHAT"), Word(1.95, 2.3, "EXTRAORDINARILY")]
    chunks = [[x.text for x in c] for c in chunk_words(ws, 3, 18, 0.35)]
    assert chunks[0] == ["I", "CAN'T", "BELIEVE"]  # max 3 words
    assert chunks[1] == ["IT"]  # pause > 0.35s breaks
    assert chunks[2] == ["BRO."]  # punctuation breaks after
    assert chunks[3] == ["WHAT"]  # "WHAT EXTRAORDINARILY" = 20 chars > 18
    assert chunks[4] == ["EXTRAORDINARILY"]


def test_events_per_word_state_and_highlight():
    cfg = CaptionsCfg(reveal_words=True)
    words = [w(0.5, 0.8, "no"), w(0.85, 1.1, "way"), w(1.15, 1.6, "bro"), w(3.0, 3.4, "what?")]
    ass, st = build_ass(words, 5.0, cfg, 1380, "HE DIDN'T SEE IT COMING")
    ev = [l for l in ass.splitlines() if l.startswith("Dialogue: 0")]
    assert st["chunks"] == 2 and len(ev) == 4  # one event per word-state
    # first event: NO highlighted (yellow), others white; pop only on chunk start
    assert re.search(r"\\c&H0000E6FF\\alpha&H00&\}NO .*\\c&H00FFFFFF\\alpha&HFF&\}WAY", ev[0]) and "\\t(0,70" in ev[0]
    assert "\\t(0,70" not in ev[1] and re.search(r"\\c&H0000E6FF\\alpha&H00&\}WAY", ev[1])
    # reveal: a word is hidden (alpha FF) until it's spoken, then stays visible
    assert re.search(r"\\alpha&HFF&\}BRO", ev[1]) and re.search(r"\\alpha&H00&\}NO", ev[1])
    assert "&HFF&" not in ev[2]
    assert "&HFF&" not in build_ass(words, 5.0, CaptionsCfg(reveal_words=False), 1380, None)[0]
    # chunk 1 lingers up to 0.25s after BRO (ends 1.6 → 1.85) since the next chunk starts at 3.0
    assert ",0:00:01.15,0:00:01.85," in ev[2]
    assert "\\pos(540,1380)" in ev[0]
    hook = [l for l in ass.splitlines() if l.startswith("Dialogue: 1")][0]
    assert "Hook" in hook and "\\pos(540,250)" in hook and "0:00:05.00" in hook


def test_low_prob_words_dropped_and_censor():
    cfg = CaptionsCfg(censor=True, censor_list=["damn"])
    ws = clean_words([w(0, 0.3, "damn!", 0.9), w(0.3, 0.6, "uh", 0.1)], 0.25, cfg.censor, cfg.censor_list)
    assert [x.text for x in ws] == ["D***!"]


def test_width_autoshrink_keeps_safe_area():
    cfg = CaptionsCfg()
    long = "WWWWWWWWWWWWWWWWWW"  # 18 chars, wide glyphs
    assert text_width(long, cfg.font, 96, 9, 1.08) > 900
    ass, st = build_ass([w(0, 1.0, long)], 2.0, cfg, 1380, None)
    assert st["shrunk_chunks"] == 1 and st["max_chunk_px"] <= 900 and st["min_font"] < 96
    assert "\\fs" in ass


def test_hook_wrap_two_lines():
    s = wrap_hook("he really did not see that one coming at all", 20, 2)
    assert s.count("\\N") == 1 and s.startswith("HE REALLY DID NOT")


def test_fill_blur_geometry():
    h, top = fg_geometry(1920, 1080, 1.15, 860)
    assert h == 698 and top == 511  # 1242 wide → 698.6 tall, centered at y=860
