from clipbot.store import Store, filename_title


def test_filename_title_keeps_the_posting_title():
    assert filename_title("Emiru looked in the mirror and her head was NOT there 💀") == \
        "Emiru looked in the mirror and her head was NOT there 💀"
    assert filename_title('bro said "what?" 😭') == "bro said 'what？' 😭"
    assert filename_title("a/b: <c>|*\\") == "a∕b꞉ ‹c›ǀ∗∖"
    assert filename_title("  spaced   out...  ") == "spaced out"
    assert filename_title("tab\tand\x01control") == "tab and control"
    assert filename_title("...") == "clip"
    assert len(filename_title("x" * 300)) == 100


def test_clip_base_is_the_title_with_a_clash_suffix(tmp_path):
    st = Store(tmp_path, "@emiru", "vid", 1_796_000_000.0)
    b1 = st.clip_base(1_796_000_100.0, "Emiru dropped a $1.6k potion 😭")
    assert b1.name == "Emiru dropped a $1.6k potion 😭"
    (st.dir / f"{b1.name}.mp4").write_bytes(b"")
    b2 = st.clip_base(1_796_000_200.0, "Emiru dropped a $1.6k potion 😭")
    assert b2.name == "Emiru dropped a $1.6k potion 😭 (2)"
    # render appends extensions with with_name, so the dot in "$1.6k" is not taken as a suffix
    assert b2.with_name(b2.name + ".mp4").name == "Emiru dropped a $1.6k potion 😭 (2).mp4"
