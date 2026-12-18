"""Invariants for listed control ids: an id clicks exactly the control it listed, or nothing.

Element rows mirror TryCUA's ``get_window_state`` ``tree_format: "elements"`` schema as parsed by
``tools.computer_use.cua_backend_parse``: ``role``/``label`` strings and ``frame`` in SCREEN
coordinates (the logical desktop space ``native_size`` describes); no pid/window_id per row."""

import random
from types import SimpleNamespace

import pytest

from apps.desktop.scripts import windwalker_grounding as g

SIZE = (3840, 2160)


def el(role, label, bounds, index=0):
    # The structured parser leaves pid/window_id at 0: rows carry no window identity.
    return SimpleNamespace(role=role, label=label, bounds=bounds, window_id=0, pid=0, index=index, attributes={})


def seat(tree, size=SIZE):
    from apps.desktop.scripts.windwalker_native import NativeScreen

    s = NativeScreen.__new__(NativeScreen)
    s.native_size = size
    s.b = SimpleNamespace(capture=lambda **kw: SimpleNamespace(elements=tree))
    s.current = lambda: (7, 70)
    s.rt = lambda: SimpleNamespace(log=lambda *a, **k: None)
    return s


def listed(s, label):
    return [r for r in s._controls.rows.values() if r.label == label[: g.LABEL_CHARS]]


def test_every_listed_id_clicks_its_own_control_and_twins_never_share_or_swap():
    long = "Open workspace settings — Advanced options for this project and more"
    tree = [
        el("Button", long, (400, 300, 900, 40)),
        el("Button", "Delete", (2000, 600, 60, 30)),  # two row actions in one 40px bucket
        el("Button", "Delete", (2000, 625, 60, 30)),
    ]
    s = seat(tree)
    text = s.controls_snapshot()
    ids = [r.id for r in s._controls.rows.values()]
    assert len(ids) == 3 == len(set(ids)) == len(text.split("; "))
    for row in s._controls.rows.values():
        step = [{"action": "click", "element": row.id}]
        s.resolve_controls(step)
        x, y = s.grounded_point(step[0], tree, 0, 0)
        hit = s.hit(tree, x, y)
        assert (hit.label, hit.bounds) == (row.label if row.label != long[:48] else long, row.bounds)
    # The listed Delete vanished; its twin sits elsewhere: never re-target the twin.
    upper = min(listed(s, "Delete"), key=lambda r: r.bounds[1])
    step = [{"action": "click", "element": upper.id}]
    s.resolve_controls(step)
    with pytest.raises(ValueError, match="Target changed"):
        s.grounded_point(step[0], [tree[0], tree[2], el("Button", "Delete", (2000, 900, 60, 30))], 0, 0)


@pytest.mark.parametrize(("target", "label", "ok"), [
    ("Save", "Save Draft", True),
    ("the Save Draft button", "Save Draft", True),
    ("Add", "Address bar", False),
    ("OK", "Book", False),
    ("Save Draft now", "Save", True),  # extra description around the whole label is fine
    ("Bookmarks", "OK", False),
])
def test_an_id_and_its_target_must_agree_by_whole_words(target, label, ok):
    assert g.target_matches(target, label) is ok


def test_listed_point_lands_inside_the_listed_control_on_any_screen():
    from apps.desktop.scripts.windwalker_native import NativeScreen

    rnd = random.Random(7)
    for size in [(3840, 2160), (2560, 1600), (1512, 982), (5120, 2880)]:
        s = NativeScreen.__new__(NativeScreen)
        s.native_size = size
        for _ in range(400):
            w, h = rnd.randint(3, 40), rnd.randint(3, 40)
            x, y = rnd.randint(0, size[0] - w), rnd.randint(0, size[1] - h)
            rows = g.control_rows([el("Button", "B", (x, y, w, h))], 7, 70, size)
            for r in rows:  # a control no point of the shared frame can reach is not listed
                px, py = s.native_point({"x": r.center[0], "y": r.center[1]})
                assert x <= px < x + w and y <= py < y + h, (size, (x, y, w, h), r.center)


def test_a_listed_tab_is_clicked_clear_of_its_close_button():
    tree = [
        el("TabItem", "Inbox", (100, 10, 60, 40), index=1),
        el("Button", "Close", (118, 18, 24, 24), index=2),  # narrow tab: close sits on the centre
    ]
    s = seat(tree)
    s.controls_snapshot()
    tab = listed(s, "Inbox")[0]
    step = [{"action": "click", "element": tab.id}]
    s.resolve_controls(step)
    x, y = s.grounded_point(step[0], tree, 0, 0)
    assert s.hit(tree, x, y).label == "Inbox"
