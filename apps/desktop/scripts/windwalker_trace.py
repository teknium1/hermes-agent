"""Opt-in structured diagnostic tracing for the Windwalker worker.

Off by default. Nothing is opened, created or written until ``configure()``
is called with tracing enabled, so importing this module (test discovery,
the parent process) has no side effects.

Enable (any OS, including Windows):
    HERMES_WINDWALKER_TRACE=1            write under <HERMES_HOME>/logs/windwalker/
    HERMES_WINDWALKER_TRACE=<directory>  write under that directory instead
    HERMES_WINDWALKER_TRACE_FRAMES=1     additionally keep captured frames
                                         (screen pixels: private, opt-in twice)
    HERMES_WINDWALKER_TRACE_TEXT=1       keep transcript text verbatim (bounded);
                                         by default only lengths and a digest

Layout of one run::

    <root>/<run-id>/trace.jsonl     one JSON object per line
    <root>/<run-id>/frames/NNNNN.<ext>

Privacy and bounds:
  * directories are created 0700 and files 0600 (best-effort on Windows,
    where the per-user profile ACL is what actually protects them);
  * credentials (authorization, token, key, secret, password, cookie ...) are
    replaced by "[redacted]", bearer tokens and long base64 blobs inside
    strings are scrubbed, audio/image payloads are reduced to size + digest;
  * typed text and transcript text are reduced to length + digest unless
    HERMES_WINDWALKER_TRACE_TEXT=1;
  * trace.jsonl stops at MAX_BYTES / MAX_EVENTS and records one
    ``trace_truncated`` marker; frames stop at MAX_FRAMES / MAX_FRAME_BYTES;
  * old runs beyond KEEP_RUNS are pruned at configure time.

Tracing must never break the worker: every public function swallows its own
I/O errors and becomes a no-op on failure.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

ENV = "HERMES_WINDWALKER_TRACE"
ENV_FRAMES = "HERMES_WINDWALKER_TRACE_FRAMES"
ENV_TEXT = "HERMES_WINDWALKER_TRACE_TEXT"

MAX_BYTES = 8 * 1024 * 1024
MAX_EVENTS = 20_000
MAX_FRAMES = 200
MAX_FRAME_BYTES = 64 * 1024 * 1024
MAX_STRING = 2_000
MAX_TEXT = 4_000
MAX_DEPTH = 6
MAX_ITEMS = 50
KEEP_RUNS = 10

SECRET_KEY = re.compile(
    r"(auth|token|secret|passw|cookie|api[_-]?key|^key$|credential|session[_-]?key|bearer)",
    re.IGNORECASE,
)
TEXT_KEY = re.compile(r"^(text|transcript|typed|value|prompt|instruction|query|reply|target|title|shortcut)$", re.IGNORECASE)
BLOB_KEY = re.compile(r"^(data|audio|pcm|image|png|jpeg|jpg|bytes|inline_data|b64|base64)$", re.IGNORECASE)
BEARER = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}")
LONG_B64 = re.compile(r"[A-Za-z0-9+/=_-]{200,}")
JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")

_FALSY = ("", "0", "false", "no", "off")


def _digest(data) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    return hashlib.sha256(data).hexdigest()[:16]


def _scrub_str(s: str, limit: int = MAX_STRING) -> str:
    s = BEARER.sub("Bearer [redacted]", s)
    s = JWT.sub("[redacted-jwt]", s)
    s = LONG_B64.sub(lambda m: f"[blob len={len(m.group(0))}]", s)
    if len(s) > limit:
        s = s[:limit] + f"…[+{len(s) - limit}]"
    return s


def _blob(value) -> dict:
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return {"blob": True, "len": len(raw), "sha": _digest(raw)}
    if isinstance(value, str):
        return {"blob": True, "len": len(value), "sha": _digest(value)}
    return {"blob": True, "type": type(value).__name__}


def _text(value: str, keep: bool) -> object:
    if keep:
        return _scrub_str(value, MAX_TEXT)
    return {"len": len(value), "sha": _digest(value)}


def sanitize(value, *, keep_text: bool = False, _key: str = "", _depth: int = 0):
    """Return a JSON-safe, credential-free, bounded copy of ``value``."""
    if _key and SECRET_KEY.search(_key):
        return "[redacted]"
    if _depth > MAX_DEPTH:
        return "[depth]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _blob(value)
    if isinstance(value, str):
        if _key and BLOB_KEY.match(_key) and len(value) > 64:
            return _blob(value)
        if _key and TEXT_KEY.match(_key):
            return _text(value, keep_text)
        return _scrub_str(value)
    if isinstance(value, dict):
        out = {}
        mime = str(value.get("mime_type") or value.get("mimeType") or "")
        for i, (k, v) in enumerate(value.items()):
            if i >= MAX_ITEMS:
                out["…"] = f"+{len(value) - MAX_ITEMS} keys"
                break
            k = str(k)
            if mime and k == "data":
                out[k] = _blob(v)
                continue
            out[k] = sanitize(v, keep_text=keep_text, _key=k, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        out = [
            sanitize(v, keep_text=keep_text, _key=_key if TEXT_KEY.match(_key or "-") else "", _depth=_depth + 1)
            for v in items[:MAX_ITEMS]
        ]
        if len(items) > MAX_ITEMS:
            out.append(f"…+{len(items) - MAX_ITEMS}")
        return out
    if isinstance(value, BaseException):
        return {"error": type(value).__name__, "message": _scrub_str(str(value), 500)}
    return _scrub_str(repr(value), 500)


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def _open_private(path: Path, mode: str = "a"):
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if "a" in mode else os.O_TRUNC)
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    fd = os.open(path, flags, 0o600)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
    return fd


def default_root(env=None) -> Path:
    env = os.environ if env is None else env
    home = env.get("HERMES_HOME")
    if not home:
        from hermes_constants import get_hermes_home
        home = str(get_hermes_home())
    return Path(home) / "logs" / "windwalker"


def _prune(root: Path, keep: int) -> None:
    try:
        runs = sorted(
            (p for p in root.iterdir()
             if re.fullmatch(r"\d{8}-\d{6}-\d+-[0-9a-f]{6}", p.name)
             and not p.is_symlink() and p.is_dir() and (p / "trace.jsonl").is_file()),
            key=lambda p: p.stat().st_mtime,
        )
    except OSError:
        return
    for old in runs[: max(0, len(runs) - keep)]:
        shutil.rmtree(old, ignore_errors=True)


class Tracer:
    """One run's trace. Thread-safe; every method is failure-tolerant."""

    def __init__(self, directory: Path, *, frames: bool = False, keep_text: bool = False,
                 max_bytes: int = MAX_BYTES, max_events: int = MAX_EVENTS,
                 max_frames: int = MAX_FRAMES, max_frame_bytes: int = MAX_FRAME_BYTES,
                 run_id: str | None = None):
        self.dir = Path(directory)
        self.run_id = run_id or self.dir.name
        self.frames_enabled = frames
        self.keep_text = keep_text
        self.max_bytes = max_bytes
        self.max_events = max_events
        self.max_frames = max_frames
        self.max_frame_bytes = max_frame_bytes
        self.t0 = time.monotonic()
        self.seq = 0
        self.bytes = 0
        self.events = 0
        self.frames = 0
        self.frame_bytes = 0
        self.truncated = False
        self.frames_truncated = False
        self.closed = False
        self.counts: dict[str, int] = {}
        self._lock = threading.Lock()
        _private_dir(self.dir)
        self._fd = _open_private(self.dir / "trace.jsonl")

    # -- core -------------------------------------------------------------
    def _write(self, record: dict) -> None:
        line = (json.dumps(record, ensure_ascii=False, default=str) + "\n").encode("utf-8", "replace")
        os.write(self._fd, line)
        self.bytes += len(line)
        self.events += 1

    def event(self, kind: str, **fields) -> None:
        if self.closed:
            return
        try:
            with self._lock:
                if self.closed:
                    return
                self.counts[kind] = self.counts.get(kind, 0) + 1
                if self.truncated:
                    return
                self.seq += 1
                record = {
                    "seq": self.seq,
                    "at": round(time.time(), 6),
                    "t": round(time.monotonic() - self.t0, 6),
                    "kind": str(kind),
                    "thread": threading.current_thread().name,
                }
                for k, v in fields.items():
                    record[k] = sanitize(v, keep_text=self.keep_text, _key=k)
                if self.bytes >= self.max_bytes or self.events >= self.max_events - 1:
                    self.truncated = True
                    self._write({"seq": self.seq, "t": record["t"], "kind": "trace_truncated",
                                 "bytes": self.bytes, "events": self.events})
                    return
                self._write(record)
        except (OSError, ValueError, TypeError, RuntimeError, OverflowError):
            return

    @contextlib.contextmanager
    def span(self, stage: str, **fields):
        """Time a stage (driver, policy, model, capture ...). Records start, end
        and outcome; exceptions are recorded and re-raised."""
        sid = uuid.uuid4().hex[:8]
        start = time.monotonic()
        self.event("stage_start", stage=stage, span=sid, **fields)
        result = {"outcome": "ok"}
        try:
            yield result
        except BaseException as exc:
            result["outcome"] = "cancelled" if type(exc).__name__ == "CancelledError" else "error"
            self.event("stage_end", stage=stage, span=sid, outcome=result["outcome"],
                       ms=round((time.monotonic() - start) * 1000, 3), error=exc)
            raise
        else:
            extra = {k: v for k, v in result.items() if k != "outcome"}
            self.event("stage_end", stage=stage, span=sid, outcome=result["outcome"],
                       ms=round((time.monotonic() - start) * 1000, 3), **extra)

    # -- typed helpers ----------------------------------------------------
    def model(self, direction: str, message, **fields) -> None:
        """Real model traffic: direction is "send" or "recv". The message is
        sanitized (audio/image payloads become size+digest)."""
        self.event("model", direction=direction, message=message, **fields)

    def transcript(self, role: str, text: str, **fields) -> None:
        self.event("transcript", role=role, text=text or "", **fields)

    def stage(self, stage: str, outcome: str, ms: float | None = None, **fields) -> None:
        self.event("stage", stage=stage, outcome=outcome, ms=ms, **fields)

    def outcome(self, name: str, ok: bool, **fields) -> None:
        self.event("outcome", name=name, ok=bool(ok), **fields)

    def frame(self, data: bytes | None = None, *, ext: str = "png", **meta) -> str | None:
        """Record frame metadata; store pixels only if frames are enabled and
        within bounds. Returns the stored file name or None."""
        stored = None
        info = dict(meta)
        if data is not None:
            raw = bytes(data)
            info.update(len=len(raw), sha=_digest(raw))
            if self.frames_enabled and not self.closed:
                try:
                    with self._lock:
                        if (self.frames >= self.max_frames
                                or self.frame_bytes + len(raw) > self.max_frame_bytes):
                            if not self.frames_truncated:
                                self.frames_truncated = True
                                info["frames_truncated"] = True
                        else:
                            fdir = self.dir / "frames"
                            _private_dir(fdir)
                            self.frames += 1
                            ext_clean = re.sub(r"[^a-z0-9]", "", ext.lower())[:5] or "bin"
                            stored = f"{self.frames:05d}.{ext_clean}"
                            fd = _open_private(fdir / stored, "w")
                            try:
                                os.write(fd, raw)
                            finally:
                                os.close(fd)
                            self.frame_bytes += len(raw)
                except (OSError, ValueError):
                    stored = None
        self.event("frame", file=stored, **info)
        return stored

    def close(self, **fields) -> None:
        if self.closed:
            return
        self.event("trace_end", counts=dict(self.counts), frames=self.frames,
                   frame_bytes=self.frame_bytes, truncated=self.truncated, **fields)
        with self._lock:
            self.closed = True
            with contextlib.suppress(OSError):
                os.close(self._fd)


# -- module-level singleton -------------------------------------------------
_tracer: Tracer | None = None


def configure(env=None, *, root: Path | str | None = None, run_id: str | None = None,
              **meta) -> Tracer | None:
    """Enable tracing if the environment opts in. Idempotent: returns the
    existing tracer if already configured. Never raises."""
    global _tracer
    if _tracer is not None and not _tracer.closed:
        return _tracer
    env = os.environ if env is None else env
    flag = str(env.get(ENV, "")).strip()
    if flag.lower() in _FALSY:
        return None
    try:
        if root is None:
            root = Path(flag) if flag not in ("1", "true", "yes", "on") else default_root(env)
        root = Path(root).expanduser()
        if not root.exists():
            _private_dir(root)
        _prune(root, KEEP_RUNS - 1)
        rid = run_id or time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        tracer = Tracer(
            root / rid,
            frames=str(env.get(ENV_FRAMES, "")).strip().lower() not in _FALSY,
            keep_text=str(env.get(ENV_TEXT, "")).strip().lower() not in _FALSY,
            run_id=rid,
        )
    except (OSError, ImportError, ValueError, TypeError, RuntimeError):
        return None
    _tracer = tracer
    import platform
    import sys

    tracer.event("trace_start", run=rid, pid=os.getpid(), platform=sys.platform,
                 os=f"{platform.system()} {platform.release()}", python=platform.python_version(),
                 frames=tracer.frames_enabled, keep_text=tracer.keep_text, **meta)
    return tracer


def get() -> Tracer | None:
    return _tracer if _tracer is not None and not _tracer.closed else None


def enabled() -> bool:
    return get() is not None


def event(kind: str, **fields) -> None:
    t = get()
    if t is not None:
        t.event(kind, **fields)


def model(direction: str, message, **fields) -> None:
    t = get()
    if t is not None:
        t.model(direction, message, **fields)


def transcript(role: str, text: str, **fields) -> None:
    t = get()
    if t is not None:
        t.transcript(role, text, **fields)


def stage(stage_name: str, outcome: str, ms: float | None = None, **fields) -> None:
    t = get()
    if t is not None:
        t.stage(stage_name, outcome, ms, **fields)


def outcome(name: str, ok: bool, **fields) -> None:
    t = get()
    if t is not None:
        t.outcome(name, ok, **fields)


def frame(data: bytes | None = None, *, ext: str = "png", **meta) -> str | None:
    t = get()
    return t.frame(data, ext=ext, **meta) if t is not None else None


@contextlib.contextmanager
def span(stage_name: str, **fields):
    t = get()
    if t is None:
        yield {"outcome": "ok"}
        return
    with t.span(stage_name, **fields) as result:
        yield result


def close(**fields) -> None:
    global _tracer
    t = _tracer
    _tracer = None
    if t is not None:
        t.close(**fields)


def decode_b64_frame(value: str) -> bytes | None:
    """Helper for callers holding a base64 frame (as sent to the model)."""
    try:
        return base64.b64decode(value, validate=False)
    except (OSError, ImportError, ValueError, TypeError, RuntimeError):
        return None