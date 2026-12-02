"""The wheel over prompt_toolkit: which way a mouse packet's notch went, in each encoding."""

from metro.mouse import wheel


def test_a_notch_is_read_in_all_three_encodings_and_nothing_else_is_one() -> None:
    assert wheel("\x1b[<64;10;5M") == 1  # SGR (xterm, tmux): up
    assert wheel("\x1b[<65;10;5M") == -1  # SGR: down
    assert wheel("\x1b[<84;10;5M") == 1  # SGR with Ctrl held: the modifier bits are 4, 8, 16
    assert wheel("\x1b[<93;10;5M") == -1  # SGR with Shift, Alt and Ctrl
    assert wheel("\x1b[96;10;5M") == 1  # urxvt
    assert wheel("\x1b[97;10;5M") == -1
    assert wheel("\x1b[M`*%") == 1  # the legacy encoding: three bytes from 32
    assert wheel("\x1b[Ma*%") == -1
    # a press, a drag, a release: prompt_toolkit's, whatever the encoding
    assert wheel("\x1b[<0;10;5M") == 0 and wheel("\x1b[<0;10;5m") == 0 and wheel("\x1b[<32;10;5M") == 0
    assert wheel("\x1b[32;10;5M") == 0 and wheel("\x1b[M !!") == 0 and wheel("\x1b[M#!!") == 0
    # what does not parse says nothing either
    assert wheel("\x1b[<x;1;1M") == 0 and wheel("\x1b[<64;1;1") == 0 and wheel("x") == 0
