"""Windwalker opt-in diagnostic tracing: off by default, private, bounded."""

import json
import os
import sys

import pytest

from apps.desktop.scripts import windwalker_trace as wt


@pytest.fixture(autouse=True)
def _reset():
    wt.close()
    yield
    wt.close()


def _lines(t):
    return [json.loads(l) for l in (t.dir / "trace.jsonl").read_text().splitlines()]


def test_disabled_by_default_writes_nothing(tmp_path):
    assert wt.configure({"HERMES_HOME": str(tmp_path)}) is None
    assert not wt.enabled()
    wt.event("x", a=1)
    assert wt.frame(b"png") is None
    with wt.span("driver") as r:
        assert r["outcome"] == "ok"
    assert not (tmp_path / "logs").exists()


def test_enabled_under_hermes_home(tmp_path):
    t = wt.configure({"HERMES_WINDWALKER_TRACE": "1", "HERMES_HOME": str(tmp_path)})
    assert t is not None and t.dir.parent == tmp_path / "logs" / "windwalker"
    assert wt.configure({"HERMES_WINDWALKER_TRACE": "1"}) is t  # idempotent
    wt.event("http", status=200)
    wt.close()
    recs = _lines(t)
    assert recs[0]["kind"] == "trace_start" and recs[0]["platform"] == sys.platform
    assert recs[1]["kind"] == "http" and recs[1]["status"] == 200
    assert recs[-1]["kind"] == "trace_end" and recs[-1]["counts"]["http"] == 1
    assert [r["seq"] for r in recs] == sorted(r["seq"] for r in recs)


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_private_permissions(tmp_path):
    t = wt.configure({"HERMES_WINDWALKER_TRACE": str(tmp_path / "tr"),
                      "HERMES_WINDWALKER_TRACE_FRAMES": "1"})
    name = wt.frame(b"\x89PNGdata", w=10, h=10)
    assert (t.dir.stat().st_mode & 0o777) == 0o700
    assert ((t.dir / "trace.jsonl").stat().st_mode & 0o777) == 0o600
    assert ((t.dir / "frames" / name).stat().st_mode & 0o777) == 0o600


def test_secrets_audio_and_text_redacted(tmp_path):
    t = wt.configure({"HERMES_WINDWALKER_TRACE": str(tmp_path)})
    tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop"
    wt.model("send", {
        "headers": {"Authorization": "Bearer sk-live-abcdefghijkl"},
        "realtime_input": {"audio": {"mime_type": "audio/pcm", "data": "A" * 5000}},
        "note": f"token {tok} and Bearer abcdefghijklmnop",
        "api_key": "xyz",
    })
    wt.transcript("user", "type my password hunter2")
    wt.event("act", op={"action": "type", "text": "hunter2"})
    wt.close()
    raw = (t.dir / "trace.jsonl").read_text()
    for secret in ("sk-live", tok, "abcdefghijklmnop", "xyz", "hunter2", "A" * 300):
        assert secret not in raw
    recs = _lines(t)
    model = next(r for r in recs if r["kind"] == "model")
    assert model["message"]["realtime_input"]["audio"]["data"]["len"] == 5000
    tr = next(r for r in recs if r["kind"] == "transcript")
    assert tr["text"]["len"] == len("type my password hunter2")


def test_keep_text_is_explicit_and_bounded(tmp_path):
    t = wt.configure({"HERMES_WINDWALKER_TRACE": str(tmp_path), "HERMES_WINDWALKER_TRACE_TEXT": "1"})
    wt.transcript("model", "Opening Downloads now." + "x" * 10_000)
    wt.close()
    tr = next(r for r in _lines(t) if r["kind"] == "transcript")
    assert tr["text"].startswith("Opening Downloads now.") and len(tr["text"]) < wt.MAX_TEXT + 20


def test_frames_metadata_only_unless_opted_in(tmp_path):
    t = wt.configure({"HERMES_WINDWALKER_TRACE": str(tmp_path)})
    assert wt.frame(b"pixels", w=1, h=1, monitor=0) is None
    wt.close()
    assert not (t.dir / "frames").exists()
    fr = next(r for r in _lines(t) if r["kind"] == "frame")
    assert fr["len"] == 6 and fr["w"] == 1 and fr["file"] is None and "sha" in fr


def test_frames_bounded(tmp_path):
    t = wt.Tracer(tmp_path / "run", frames=True, max_frames=2)
    assert t.frame(b"a") and t.frame(b"b")
    assert t.frame(b"c") is None
    t.close()
    assert sorted(p.name for p in (t.dir / "frames").iterdir()) == ["00001.png", "00002.png"]
    assert any(r.get("frames_truncated") for r in _lines(t))


def test_event_log_bounded(tmp_path):
    t = wt.Tracer(tmp_path / "run", max_events=10)
    for i in range(100):
        t.event("tick", i=i)
    t.close()
    recs = _lines(t)
    assert len(recs) <= 10
    assert sum(r["kind"] == "trace_truncated" for r in recs) == 1
    assert t.counts["tick"] == 100


def test_span_timings_and_errors(tmp_path):
    t = wt.configure({"HERMES_WINDWALKER_TRACE": str(tmp_path)})
    with wt.span("policy", op="click") as r:
        r["outcome"] = "refused"
        r["reason"] = "target changed"
    with pytest.raises(ValueError):
        with wt.span("driver", op="type"):
            raise ValueError("boom")
    wt.close()
    ends = [r for r in _lines(t) if r["kind"] == "stage_end"]
    assert ends[0]["stage"] == "policy" and ends[0]["outcome"] == "refused" and ends[0]["ms"] >= 0
    assert ends[0]["reason"] == "target changed"
    assert ends[1]["outcome"] == "error" and ends[1]["error"]["error"] == "ValueError"


def test_prunes_old_runs(tmp_path):
    other = tmp_path / "unrelated"
    other.mkdir()
    (other / "trace.jsonl").write_text("keep")
    os.utime(other, (0, 0))
    for i in range(wt.KEEP_RUNS + 3):
        d = tmp_path / f"20260101-101010-{i}-abcdef"
        d.mkdir()
        (d / "trace.jsonl").write_text("")
        os.utime(d, (i, i))
    wt.configure({"HERMES_WINDWALKER_TRACE": str(tmp_path)})
    runs = [p for p in tmp_path.iterdir() if p != other and (p / "trace.jsonl").exists()]
    assert (other / "trace.jsonl").read_text() == "keep"
    assert len(runs) == wt.KEEP_RUNS


def test_unwritable_root_is_noop(tmp_path):
    f = tmp_path / "file"
    f.write_text("")
    assert wt.configure({"HERMES_WINDWALKER_TRACE": str(f / "sub")}) is None
    wt.event("x")


def test_worker_log_forwards_to_trace(tmp_path):
    ww = pytest.importorskip("apps.desktop.scripts.windwalker")
    t = wt.configure({"HERMES_WINDWALKER_TRACE": str(tmp_path)})
    ww.log("http", status=503, op="POST")
    wt.close()
    assert any(r["kind"] == "http" and r["status"] == 503 for r in _lines(t))
