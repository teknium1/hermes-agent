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

def test_ids_stay_stable_across_reads_and_must_agree_with_the_target():
    ids = {}
    first = {r.label: r.id for r in g.control_rows(TREE, 7, 70, SIZE, ids=ids)}
    again = {r.label: r.id for r in g.control_rows([el("Button", "New", (2000, 1500, 80, 40)), *TREE], 7, 70, SIZE, ids=ids)}
    assert {k: again[k] for k in first} == first and again["New"] not in first.values()
    s = seat()
    s.controls_snapshot()
    submit = next(r.id for r in s._controls.rows.values() if r.label == "Submit")
    with pytest.raises(ValueError, match="Target changed"):
        s.resolve_controls([{"action": "click", "element": submit, "target": "Cancel button"}])


def test_control_list_is_kept_in_context_only_while_idle(monkeypatch):
    import asyncio
    import time

    from tests.desktop.test_windwalker_live import Bench
    from tests.waiting import async_wait_until

    monkeypatch.setattr(worker, "CONTROLS_POLL", 0.01)
    monkeypatch.setattr(worker, "CONTROLS_QUIET", 0.0)

    async def run():
        s = Bench()
        s.lock, s.live, s.ws, sent = asyncio.Lock(), True, object(), []
        s.controls_snapshot = lambda: '1 button "Save Draft" @281,520'

        async def send(**obj):
            sent.append(obj)
        s.send = send
        checks = []
        idle = s.context_idle
        s.context_idle = lambda: checks.append(1) or idle()
        s.turn_open = True  # the user is mid-request: nothing may be injected
        task = asyncio.create_task(s.controls_feed())
        await async_wait_until(lambda: len(checks) >= 3, timeout=2)
        assert sent == []
        s.turn_open = False
        s.last_output = s.duplex.last_speech = time.monotonic() - 5
        await async_wait_until(lambda: sent, timeout=2)
        seen = len(checks)
        await async_wait_until(lambda: len(checks) >= seen + 3, timeout=2)
        s.stop.set()
        await asyncio.wait_for(task, 1)
        assert len(sent) == 1  # unchanged lists are not resent
        update = sent[0]["clientContent"]
        assert update["turnComplete"] is False and "Save Draft" in update["turns"][0]["parts"][0]["text"]

    asyncio.run(run())