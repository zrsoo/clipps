import numpy as np
import pytest

from clipbot.features.audio import SR, AudioFeatures, rms_windows, to_db
from clipbot.features.chat import ChatFeatures, Lexicon
from clipbot.ingest.chat import ChatEvent
from clipbot.ingest.chat_innertube import parse_amount, runs_text


def sine(amp: float, seconds: float) -> np.ndarray:
    t = np.arange(int(SR * seconds)) / SR
    return (amp * 32767 * np.sin(2 * np.pi * 440 * t)).astype(np.int16)


def test_rms_full_scale_sine_is_minus_3db():
    idx, ss, n = rms_windows(1000.0, sine(1.0, 1.0))
    assert len(idx) == 2
    for a, b in zip(ss, n):
        assert to_db(a, b) == pytest.approx(-3.01, abs=0.05)


def test_audio_chunking_invariant():
    pcm = sine(0.3, 4.0)
    a = AudioFeatures()
    a.add_pcm(500.25, pcm)
    a.flush()
    b = AudioFeatures()
    for k in range(0, len(pcm), 7919):  # odd chunk sizes crossing window boundaries
        b.add_pcm(500.25 + k / SR, pcm[k:k + 7919])
    b.flush()
    i0 = int(500.25 / 0.5)
    np.testing.assert_allclose(a.rms05.range(i0, i0 + 8), b.rms05.range(i0, i0 + 8), atol=1e-9)
    assert a.loud.get_bin(501) == pytest.approx(b.loud.get_bin(501))


def test_series_growth_and_prepend():
    from clipbot.features.series import Series

    s = Series(0.5, cap=16)
    b = 3_578_482_924
    for k in range(5000):
        s.set_bin(b + k, float(k))
    s.add_bin(b + 5000, 1.0)
    s.max_bin(b + 5001, 2.0)
    s.set_bin(b - 3, -1.0)  # prepend
    assert s.get_bin(b + 4999) == 4999 and s.get_bin(b - 3) == -1.0 and s.get_bin(b + 5001) == 2.0
    assert np.isnan(s.get_bin(b - 2))
    np.testing.assert_array_equal(s.range(b + 10, b + 13), [10.0, 11.0, 12.0])


def test_lexicon_default_file():
    lex = Lexicon.load()
    assert lex.score("CLIP IT 💀💀") >= 3 + 4 + 2
    assert lex.score("NAHHHH bro") >= 2 + 0.5
    assert lex.score("hello there") == 0
    assert lex.score("WHAT IS HAPPENING") >= 0.5  # all caps bonus
    assert lex.score("noooooo") >= 0.5  # repeat run


def test_chat_react_author_dedupe():
    cf = ChatFeatures(Lexicon({"LMAO": 2.0}, {}, {}, []))
    cf.add(ChatEvent(100.1, "a", "LMAO"))
    cf.add(ChatEvent(101.0, "a", "LMAO"))  # same author within 3s → not counted for react
    cf.add(ChatEvent(101.5, "b", "LMAO"))
    cf.add(ChatEvent(104.2, "a", "LMAO"))  # >= 3s later → counted
    assert cf.react.get_bin(100) == 2.0
    assert cf.react.get_bin(101) == 2.0
    assert cf.react.get_bin(104) == 2.0
    assert cf.n_msgs.get_bin(101) == 2 and cf.n_authors.get_bin(101) == 2


def test_chat_shift():
    cf = ChatFeatures(Lexicon({}, {}, {}, []))
    for i in range(5):
        cf.add(ChatEvent(110.5, f"u{i}", "x"))
    # content second 100 with lag 10 → chat bin 110
    assert cf.shifted("n_authors", 100, 101, 10.0)[0] == 5


@pytest.mark.parametrize("s,expected", [("$5.00", (5.0, "USD")), ("€2,00", (2.0, "EUR")), ("CA$10.00", (10.0, "CAD")),
                                        ("₹1,000.00", (1000.0, "INR")), ("R$ 25,50", (25.5, "BRL")),
                                        ("MX$1,500.00", (1500.0, "MXN")), ("CLP 2.000", (2000.0, "CLP")),
                                        ("¥500", (500.0, "JPY"))])
def test_parse_amount(s, expected):
    assert parse_amount(s) == expected


def test_runs_text_emoji():
    msg = {"runs": [{"text": "lol "}, {"emoji": {"emojiId": "💀", "shortcuts": [":skull:"]}},
                    {"emoji": {"emojiId": "UCx/abc", "isCustomEmoji": True, "shortcuts": [":speedW:"]}}]}
    assert runs_text(msg) == "lol 💀:speedW:"
