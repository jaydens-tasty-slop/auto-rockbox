"""The Video Player's exit word (rockbox_torture.VIDEO_EXIT) against a model
of the plugin's keys (apps/plugins/videoplayer/videoplayer.c in the fork):

- playing: Select held opens the menu on its first item; the other keys
  (pause, volume, seeks) keep it playing.
- the menu: Up and Down move round it; Select's tap acts on the item (Play
  and "Play from start" play, Info opens the file info card, Quit quits,
  the rest change their value one way); Select held does nothing. Left
  and Right change a value; on an item without one, Left closes the menu
  and Right does nothing.
- the file info card: a press closes it; the release then reaches the
  menu, where only Select's acts (Info again).
- a landscape picture set to turn turns the arrows with it, Up being
  Left (clockwise) or Right (anticlockwise); "Turn video" moves through
  Clockwise, Anticlockwise and Never.
"""

from __future__ import annotations

import random

from auto_rockbox.suites import rockbox_torture as rt

CW, CCW, NEVER = 0, 1, 2
UP, RIGHT, DOWN, LEFT = 0, 1, 2, 3
ARROWS = {"U": UP, "R": RIGHT, "D": DOWN, "L": LEFT}
# the menu's items as the video has sound, captions or several audio tracks
LAYOUTS = [
    ("Play", "Turn", "Then", "Info", "Start", "Quit"),
    ("Play", "Delay", "Turn", "Then", "Info", "Start", "Quit"),
    ("Play", "Captions", "Delay", "Turn", "Then", "Info", "Start", "Quit"),
    ("Play", "Audio", "Delay", "Turn", "Then", "Info", "Start", "Quit"),
    ("Play", "Captions", "Audio", "Delay", "Turn", "Then", "Info", "Start", "Quit"),
]
VALUES = {"Captions", "Audio", "Delay", "Turn", "Then"}
QUIT = ("quit",)
WORD = rt.VIDEO_EXIT.split()
# (screen, menu item, turn, landscape, layout)
State = tuple


def arrow(key: str, turn: int, landscape: bool) -> int:
    d = ARROWS[key]
    if landscape and turn != NEVER:
        d = (d + (3 if turn == CW else 1)) % 4
    return d


def press(state: State, token: str) -> State:
    """The state after one token of the word: a tap, or "S+" (Select held)"""
    if state == QUIT:
        return QUIT
    screen, item, turn, landscape, lay = state
    items = LAYOUTS[lay]
    key, held = token[0], token.endswith("+")
    assert not held or key == "S", "the word holds Select only"
    if screen == "playing":
        return ("menu", 0, turn, landscape, lay) if token == "S+" else state
    if screen == "info":
        return state if token == "S" else ("menu", item, turn, landscape, lay)
    name = items[item]
    if key == "S":
        if held:
            return state
        if name in ("Play", "Start"):
            return ("playing", 0, turn, landscape, lay)
        if name == "Quit":
            return QUIT
        if name == "Info":
            return ("info", item, turn, landscape, lay)
        step = 1
    else:
        d = arrow(key, turn, landscape)
        if d in (UP, DOWN):
            return ("menu", (item + (-1 if d == UP else 1)) % len(items), turn, landscape, lay)
        if name not in VALUES:
            return ("playing", 0, turn, landscape, lay) if d == LEFT else state
        step = -1 if d == LEFT else 1
    if name == "Turn":
        turn = (turn + step) % 3
    return ("menu", item, turn, landscape, lay)


def every_state() -> list[State]:
    out: list[State] = []
    for lay, items in enumerate(LAYOUTS):
        for turn in (CW, CCW, NEVER):
            for landscape in (False, True):
                out.append(("playing", 0, turn, landscape, lay))
                out.append(("info", items.index("Info"), turn, landscape, lay))
                out += [("menu", i, turn, landscape, lay) for i in range(len(items))]
    return out


def run(state: State, word: list[str]) -> State:
    for token in word:
        state = press(state, token)
    return state


def test_the_word_quits_from_every_state() -> None:
    stuck = [s for s in every_state() if run(s, WORD) != QUIT]
    assert not stuck, stuck[:5]


def test_a_playing_video_quits_in_a_few_keys() -> None:
    """The cases the torture's video step leaves, playing: upright on the
    first try, turned clockwise (the default) on the second, anticlockwise
    soon after"""
    for turn in (CW, CCW, NEVER):
        for landscape in (False, True):
            state, n = ("playing", 0, turn, landscape, 1), 0
            while state != QUIT:
                state, n = press(state, WORD[n]), n + 1
            upright = not landscape or turn == NEVER
            assert n <= (3 if upright else 6 if turn == CW else 13), (turn, landscape, n)


def test_twice_survives_a_video_that_ends_meanwhile() -> None:
    """A video can end (or a seek reach its end) while the word runs, and
    the next one start in another shape: the second pass gets it out"""
    rng = random.Random(1)
    for start in every_state():
        for _ in range(5):
            state = start
            for token in WORD * 2:
                state = press(state, token)
                if state != QUIT and state[0] == "playing" and rng.random() < 0.02:
                    state = ("playing", 0, state[2], rng.random() < 0.5,
                             rng.randrange(len(LAYOUTS)))
            assert state == QUIT, start
