from meshcore_console.meshcore import trace

ROUTE = ["F7C3", "6079", "7623", "6079", "F7C3"]
# Copies overheard from the 22:13:16 trace to Parmesan (tag 0x75BAECA3, little-endian a3ecba75)
PAYLOAD = "a3ecba75" + "00000000" + "01" + "f7c3607976236079f7c3"


def test_longest_relayed_copy_is_kept() -> None:
    trace._HEARD[0x75BAECA3] = []
    trace.note_rx(bytes.fromhex("2601" + "32" + PAYLOAD))          # NH-MANCH relayed (+12.5)
    trace.note_rx(bytes.fromhex("2602" + "322e" + PAYLOAD))        # NUNC relayed (+12.5, +11.5)
    trace.note_rx(bytes.fromhex("2601" + "32" + PAYLOAD))          # a late shorter copy changes nothing
    trace.note_rx(bytes.fromhex("2602" + "322e" + "deadbeef" + PAYLOAD[8:]))   # another trace
    assert trace._HEARD.pop(0x75BAECA3) == [12.5, 11.5]


def test_untracked_and_other_packets_are_ignored() -> None:
    trace.note_rx(bytes.fromhex("2601" + "32" + PAYLOAD))   # nothing in flight
    trace._HEARD[1] = []
    trace.note_rx(bytes.fromhex("054057c7"))                # a RESPONSE
    trace.note_rx(b"\x26")
    assert trace._HEARD.pop(1) == []


def test_lost_reason() -> None:
    r = trace.lost_reason(ROUTE, [12.5, 11.5], 20)
    assert "last heard relayed by 6079 (hop 2 of 5)" in r and "on the way to 7623" in r
    assert "first hop F7C3" in trace.lost_reason(ROUTE, [], 20)
