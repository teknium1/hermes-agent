from types import SimpleNamespace

import pytest

import websockets
from websockets.frames import Close

from apps.desktop.scripts import windwalker as worker, windwalker_grounding as g, windwalker_live as live

SIZE = (3840, 2160)


def el(role, label, bounds, wid=7, pid=70):
    return SimpleNamespace(role=role, label=label, bounds=bounds, window_id=wid, pid=pid, index=0)


TREE = [
    el("Button", "Save Draft", (1000, 1100, 160, 48)),
    el("Text", "Saved 3 min ago", (1000, 1160, 300, 30)),
    el("Button", "Submit", (1300, 1100, 140, 48)),
    el("TabItem", "Budget Q1 - Sheet", (10, 12, 260, 54)),
    el("Button", "Hidden", (5000, 5000, 40, 40)),
    el("Button", "Other window", (100, 100, 40, 40), wid=8),
]


def test_rows_list_only_visible_controls_of_the_window_with_frame_coordinates():
    rows = g.control_rows(TREE, 7, 70, SIZE)
    assert [r.label for r in rows] == ["Budget Q1 - Sheet", "Save Draft", "Submit"]
    save = rows[1]
    assert save.role == "button" and save.center == (281, 520)
    assert g.format_controls(rows).split("; ")[1] == '2 button "Save Draft" @281,520'


def test_named_control_snaps_a_near_miss_but_never_guesses_between_twins():
    hit = g.named_control("the Save Draft button", TREE, 1050, 1175, SIZE)  # landed on the status text below
    assert hit.label == "Save Draft"
    assert g.named_control("Save", TREE, 1050, 1175, SIZE) is None
    twins = TREE + [el("Button", "Save Draft", (1000, 1300, 160, 48))]
    assert g.named_control("Save Draft", twins, 1050, 1230, SIZE) is None
    assert g.named_control("Save Draft", twins, 1050, 1120, SIZE).bounds[1] == 1100


def test_listed_control_is_found_again_in_the_live_tree():
    listed = {"role": "button", "label": "Submit", "bounds": [1300, 1100, 140, 48]}
    moved = [el("Button", "Submit", (1310, 1140, 140, 48))]
    assert g.same_control(listed, moved, SIZE).bounds[0] == 1310
    assert g.same_control(listed, [el("Button", "Cancel", (1300, 1100, 140, 48))], SIZE) is None


def seat():
    from apps.desktop.scripts.windwalker_native import NativeScreen

    s = NativeScreen.__new__(NativeScreen)
    s.native_size = SIZE
    s.b = SimpleNamespace(capture=lambda **kw: SimpleNamespace(elements=TREE))
    s.current = lambda: (7, 70)
    s.rt = lambda: SimpleNamespace(log=lambda *a, **k: None)
    return s


def test_element_ids_resolve_to_exact_points_and_stale_ids_never_click():
    s = seat()
    assert '2 button "Save Draft"' in s.controls_snapshot()
    steps = [{"action": "click", "element": 2}]
    s.resolve_controls(steps)
    assert (steps[0]["x"], steps[0]["y"], steps[0]["target"]) == (281, 520, "Save Draft")
    assert s.grounded_point(steps[0], TREE, 1, 1) == (1080, 1124)
    with pytest.raises(ValueError, match="Target changed"):
        s.grounded_point(steps[0], TREE[1:], 1, 1)  # the listed control vanished: nothing is sent
    with pytest.raises(ValueError, match="Target changed"):
        s.resolve_controls([{"action": "click", "element": 99}])
    fallback = [{"action": "click", "element": 99, "x": 5, "y": 6}]
    s.resolve_controls(fallback)
    assert fallback == [{"action": "click", "x": 5, "y": 6}]
    assert s.grounded_point({"action": "click", "target": "Save Draft"}, TREE, 1050, 1175) == (1080, 1124)


def test_media_resolution_is_requested_and_a_refusal_falls_back(monkeypatch):
    cfg = live.google_setup(worker.session_spec())
    assert cfg["generationConfig"]["mediaResolution"] == "MEDIA_RESOLUTION_HIGH"
    monkeypatch.setattr(live, "_part_media_refused", False)
    monkeypatch.delenv("HUD_WINDWALKER_PART_MEDIA", raising=False)
    parts = live.media_parts([{"inlineData": {"mimeType": "image/jpeg", "data": "x"}}])
    assert parts[0]["mediaResolution"] == {"level": "MEDIA_RESOLUTION_ULTRA_HIGH"}
    other = websockets.ConnectionClosedError(Close(1007, "Policy"), None)
    assert not live.part_media_refused(other)
    refused = websockets.ConnectionClosedError(Close(1007, 'Invalid JSON payload received. Unknown name "mediaResolution"'), None)
    assert live.part_media_refused(refused) and live.part_media() is None
    assert "mediaResolution" not in live.media_parts([{"inlineData": {}}])[0]


def test_schema_offers_element_ids():
    step = worker.session_spec()["tools"][0]["parameters"]["properties"]["steps"]["items"]["properties"]
    assert step["element"]["type"] == "INTEGER"