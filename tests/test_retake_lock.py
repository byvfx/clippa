"""#515: a retake run that died without letting go of .retake.lock doesn't block retakes."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

import pytest

from clippa import retake
from clippa.errors import ClipperError

linux = pytest.mark.skipif(retake._pid_space() is None or retake._proc(os.getpid()) is None,
                           reason="needs /proc (Linux)")


@pytest.fixture
def cfg(tmp_path):
    return {"paths": {"streams": tmp_path}}


def held(cfg, text: str, age_s: float = 0.0):
    path = cfg["paths"]["streams"] / ".retake.lock"
    path.write_text(text, encoding="utf-8")
    if age_s:
        t = time.time() - age_s
        os.utime(path, (t, t))
    return path


def gone_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def here(pid: int, start: str) -> str:
    return f"{socket.gethostname()} {pid} {time.time()} {retake._pid_space()} {start}"


@linux
def test_a_dead_runs_lock_on_this_host_is_taken_over_at_once(cfg, capsys):
    held(cfg, here(gone_pid(), "12345"))
    with retake.Lock(cfg) as lock:
        assert (cfg["paths"]["streams"] / ".retake.lock").read_text(encoding="utf-8") == lock.token
    assert "taking over the lock" in capsys.readouterr().out
    assert not (cfg["paths"]["streams"] / ".retake.lock").exists()


@linux
def test_a_live_runs_lock_is_refused_and_says_whose(cfg):
    with retake.Lock(cfg):   # this process holds it, as another run would
        with pytest.raises(ClipperError, match=rf"another clippa retake is running \(.+ pid {os.getpid()}, since"):
            retake.Lock(cfg).__enter__()


@linux
def test_a_reused_pid_is_a_dead_run(cfg):
    """Same pid, but the process now holding it started at another time (the pid was reused)."""
    held(cfg, here(os.getpid(), "1"))
    with retake.Lock(cfg):
        pass


def test_another_hosts_fresh_lock_is_refused_and_an_old_one_taken(cfg):
    held(cfg, f"some-other-host {os.getpid()} {time.time()} boot:pid:[1] 1")
    with pytest.raises(ClipperError, match="another clippa retake is running"):
        retake.Lock(cfg).__enter__()
    held(cfg, f"some-other-host 1 {time.time()} boot:pid:[1] 1", age_s=retake.LOCK_STALE_S + 5)
    with retake.Lock(cfg):
        pass


@linux
def test_another_pid_space_on_this_host_keeps_the_time_rule(cfg):
    """Host networking: serve, the bot and the worker share a hostname, not their pids."""
    held(cfg, f"{socket.gethostname()} {gone_pid()} {time.time()} other-boot:pid:[9] 1")
    with pytest.raises(ClipperError):
        retake.Lock(cfg).__enter__()


def test_a_lock_from_before_515_keeps_the_time_rule(cfg):
    held(cfg, f"{socket.gethostname()} {gone_pid()} {time.time()}")
    with pytest.raises(ClipperError):
        retake.Lock(cfg).__enter__()


def test_a_running_lock_is_touched_and_the_beat_stops_at_exit(cfg, monkeypatch):
    monkeypatch.setattr(retake, "LOCK_BEAT_S", 0.05)
    path = cfg["paths"]["streams"] / ".retake.lock"
    with retake.Lock(cfg):
        old = time.time() - 300
        os.utime(path, (old, old))
        deadline = time.time() + 5
        while path.stat().st_mtime < old + 1 and time.time() < deadline:
            time.sleep(0.02)
        assert path.stat().st_mtime > old + 1
    assert not path.exists()


def test_the_beat_leaves_a_lock_taken_over_by_another_run_alone(cfg, monkeypatch):
    monkeypatch.setattr(retake, "LOCK_BEAT_S", 0.05)
    path = cfg["paths"]["streams"] / ".retake.lock"
    lock = retake.Lock(cfg).__enter__()
    path.write_text("another-run", encoding="utf-8")
    old = time.time() - 300
    os.utime(path, (old, old))
    time.sleep(0.3)
    assert path.stat().st_mtime < old + 1
    lock.__exit__(None, None, None)
    assert path.read_text(encoding="utf-8") == "another-run"


def test_a_run_whose_lock_was_taken_over_stops_at_its_next_item(cfg, monkeypatch):
    monkeypatch.setattr(retake, "LOCK_BEAT_S", 0.05)
    path = cfg["paths"]["streams"] / ".retake.lock"
    lock = retake.Lock(cfg).__enter__()
    lock.touch()   # its own lock: fine
    path.write_text("another-run", encoding="utf-8")
    with pytest.raises(ClipperError, match="taken over by another run"):
        lock.touch()
    lock.__exit__(None, None, None)
    assert path.read_text(encoding="utf-8") == "another-run"


def test_a_hung_run_stops_touching_its_lock(cfg, monkeypatch):
    """No progress for LOCK_HANG_S: the beat lets the lock go stale, as the hour did before."""
    monkeypatch.setattr(retake, "LOCK_BEAT_S", 0.05)
    path = cfg["paths"]["streams"] / ".retake.lock"
    with retake.Lock(cfg) as lock:
        lock.progress -= retake.LOCK_HANG_S + 1
        old = time.time() - 300
        os.utime(path, (old, old))
        time.sleep(0.3)
        assert path.stat().st_mtime < old + 1


def test_a_hung_runs_beat_comes_back_after_a_touch(cfg, monkeypatch):
    monkeypatch.setattr(retake, "LOCK_BEAT_S", 0.05)
    path = cfg["paths"]["streams"] / ".retake.lock"
    with retake.Lock(cfg) as lock:
        lock.progress -= retake.LOCK_HANG_S + 1
        time.sleep(0.15)
        lock.touch()   # moved on
        old = time.time() - 300
        os.utime(path, (old, old))
        deadline = time.time() + 5
        while path.stat().st_mtime < old + 1 and time.time() < deadline:
            time.sleep(0.02)
        assert path.stat().st_mtime > old + 1


def test_a_stale_lock_says_the_run_went_quiet_not_that_it_ended(cfg, capsys):
    held(cfg, f"some-other-host 1 {time.time()} boot:pid:[1] 1", age_s=retake.LOCK_STALE_S + 5)
    with retake.Lock(cfg):
        pass
    assert "has not touched it in over ten minutes" in capsys.readouterr().out


def test_a_lock_whose_beat_never_started_is_still_let_go(cfg, monkeypatch):
    """Copilot on #522: a SIGTERM between making the beat thread and starting it."""
    real = retake.threading.Thread.start

    def boom(self):
        if self.name != "retake-lock":
            return real(self)
        raise SystemExit(143)
    monkeypatch.setattr(retake.threading.Thread, "start", boom)
    with pytest.raises(SystemExit):
        retake.Lock(cfg).__enter__()
    assert not (cfg["paths"]["streams"] / ".retake.lock").exists()


def test_this_processs_own_lock_left_behind_is_taken_by_its_next_run(cfg):
    """The share stuck at the end of a pass: run()'s next pass in this process takes it over."""
    first = retake.Lock(cfg)
    held(cfg, first.token)
    retake.LEFT_BEHIND.add(first.token)
    try:
        with retake.Lock(cfg):
            pass
    finally:
        retake.LEFT_BEHIND.discard(first.token)
