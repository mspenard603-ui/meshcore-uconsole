from meshcore_console.ui_gtk.views.pces import seek_index

NAMES = ["NH-MANCH", "NUNC", "Parmesan", "Blackmesh", "NH-Carr", "Nhmesh UTR"]


def test_letter_jumps_to_next_match_and_wraps() -> None:
    assert seek_index(NAMES, 0, "n") == (1, "n")
    assert seek_index(NAMES, 1, "nn") == (4, "n")      # same letter again: next N
    assert seek_index(NAMES, 5, "n") == (0, "n")       # wraps


def test_longer_prefix_narrows() -> None:
    assert seek_index(NAMES, 1, "nh") == (4, "nh")
    assert seek_index(NAMES, 4, "nhm") == (5, "nhm")
    assert seek_index(NAMES, 0, "b") == (3, "b")


def test_no_match_and_nothing_selected() -> None:
    assert seek_index(NAMES, 0, "z") == (None, "z")
    assert seek_index(NAMES, -1, "p") == (2, "p")


def test_hash_at_and_wrap() -> None:
    from meshcore_console.ui_gtk.views.pces import hash_at, wrap_tokens

    t = "F7C3 > 6079 > B57A · metric 12 · weakest leg +3.5 dB"
    assert hash_at(t, 1) == "F7C3" and hash_at(t, 8) == "6079" and hash_at(t, 15) == "B57A"
    assert hash_at(t, t.index("dB")) is None and hash_at(t, t.index("metric")) is None
    assert hash_at("via F7: A ambiguous", 4) == "F7"
    w = wrap_tokens("AA11 > BB22 > CC33 > DD44 > EE55 > FF66", 14)
    assert all(len(line) <= 14 for line in w.split("\n")) and "BB22" in w.split("\n")[0] + w.split("\n")[1]
