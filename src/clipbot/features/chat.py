"""Chat features (SPEC §5.1): per 1s bin on chat (receive) UTC; lag shift applied at query time."""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import yaml

from ..config import LEXICON_PATH
from ..ingest.chat import ChatEvent
from .series import Series

REACT_AUTHOR_GAP_S = 3.0
_WORD_RE = re.compile(r"[A-Z0-9']+")


def _is_emoji_token(tok: str) -> bool:
    return any(unicodedata.category(c) == "So" or ord(c) > 0x2600 for c in tok)


@dataclass
class Lexicon:
    words: dict[str, float]
    emoji: dict[str, float]
    phrases: dict[str, float]
    patterns: list[tuple[re.Pattern, float]]
    caps_min_letters: int = 5
    caps_bonus: float = 0.5
    repeat_len: int = 4
    repeat_bonus: float = 0.5

    @staticmethod
    def load(path: Path = LEXICON_PATH) -> "Lexicon":
        d = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        words, emoji = {}, {}
        for k, v in (d.get("tokens") or {}).items():
            k = str(k)
            (emoji if _is_emoji_token(k) else words)[k if _is_emoji_token(k) else k.upper()] = float(v)
        phrases = {str(k).upper(): float(v) for k, v in (d.get("phrases") or {}).items()}
        pats = [(re.compile(str(k), re.I), float(v)) for k, v in (d.get("patterns") or {}).items()]
        b = d.get("bonus") or {}
        return Lexicon(words, emoji, phrases, pats, int(b.get("all_caps_min_letters", 5)),
                       float(b.get("all_caps", 0.5)), int(b.get("repeat_run_len", 4)), float(b.get("repeat_run", 0.5)))

    def score(self, text: str) -> float:
        if not text:
            return 0.0
        up = text.upper()
        s = 0.0
        toks = set(_WORD_RE.findall(up))
        for t in toks:
            w = self.words.get(t)
            if w:
                s += w
        for e, w in self.emoji.items():
            if e in text:
                s += w
        for p, w in self.phrases.items():
            if p in up:
                s += w
        for rx, w in self.patterns:
            if rx.search(text):
                s += w
        letters = [c for c in text if c.isalpha()]
        if len(letters) >= self.caps_min_letters and all(c.isupper() for c in letters if c.isascii()) \
                and any(c.isascii() for c in letters):
            s += self.caps_bonus
        if self.repeat_len > 1 and re.search(r"(.)\1{%d,}" % (self.repeat_len - 1), text):
            s += self.repeat_bonus
        return s


class ChatFeatures:
    def __init__(self, lexicon: Lexicon | None = None):
        self.lex = lexicon or Lexicon.load()
        self.n_msgs = Series(1.0, fill=0.0)
        self.n_authors = Series(1.0, fill=0.0)
        self.react = Series(1.0, fill=0.0)
        self.sc_usd = Series(1.0, fill=0.0)
        self._authors_by_sec: dict[int, set[str]] = {}
        self._last_react: dict[str, float] = {}
        self.head_utc: float | None = None  # latest chat ts seen
        self.total = 0

    def add(self, ev: ChatEvent) -> None:
        sec = math.floor(ev.ts_utc)
        self.total += 1
        self.head_utc = ev.ts_utc if self.head_utc is None else max(self.head_utc, ev.ts_utc)
        self.n_msgs.add_bin(sec, 1.0)
        aset = self._authors_by_sec.setdefault(sec, set())
        if ev.author_id not in aset:
            aset.add(ev.author_id)
            self.n_authors.set_bin(sec, float(len(aset)))
        if ev.kind == "superchat" and ev.amount_usd:
            self.sc_usd.add_bin(sec, ev.amount_usd)
        last = self._last_react.get(ev.author_id)
        if last is None or ev.ts_utc - last >= REACT_AUTHOR_GAP_S:
            w = self.lex.score(ev.text)
            if w > 0:
                self._last_react[ev.author_id] = ev.ts_utc
                self.react.add_bin(sec, w)
        if len(self._authors_by_sec) > 300:
            cutoff = sec - 120
            for k in [k for k in self._authors_by_sec if k < cutoff]:
                del self._authors_by_sec[k]
            if len(self._last_react) > 200_000:
                self._last_react = {a: t for a, t in self._last_react.items() if t > ev.ts_utc - 10}

    def shifted(self, name: str, t0: float, t1: float, lag_s: float) -> np.ndarray:
        """Feature on the content axis: value at content second t = chat bin (t + lag)."""
        s: Series = getattr(self, name)
        lag = int(round(lag_s))
        return s.range(math.floor(t0) + lag, math.floor(t1) + lag)
