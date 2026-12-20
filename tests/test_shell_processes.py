"""Shell-mode process handling: only the proven process tree of a turn is ever signalled.

Every test that can signal replaces os.kill with a recorder that refuses (fails the test) for any PID the test did
not spawn itself, before the real signal is sent. Selections against the real host process table run listing only.
"""
import os
import subprocess
import sys
import time

import pytest

from agy_bridge.adapters import shell_processes

REAL_KILL = os.kill
darwin_only = pytest.mark.skipif(sys.platform != 'darwin', reason='libproc process tracking is macOS only')


class KillRecorder:
    """os.kill stand-in: delegates only for PIDs in `allowed` (the test's own processes), else fails the test."""

    def __init__(self, allowed=(), deliver=True):
        self.allowed, self.deliver, self.calls = set(allowed), deliver, []

    def __call__(self, pid, sig):
        self.calls.append(pid)
        if pid not in self.allowed:
            pytest.fail('a signal was about to go to PID %s, which this test did not spawn' % pid)
        if self.deliver:
            REAL_KILL(pid, sig)


@pytest.fixture
def no_kill(monkeypatch):
    recorder = KillRecorder(deliver=False)
    monkeypatch.setattr(shell_processes.os, 'kill', recorder)
    return recorder


def _tree(seconds):
    """bash with one background sleep; returns (Popen, {bash pid, sleep pid})."""
    process = subprocess.Popen(['/bin/bash', '-c', '/bin/sleep %s & echo $!; wait' % seconds],
                               stdout=subprocess.PIPE, text=True)
    return process, {process.pid, int(process.stdout.readline())}


@darwin_only
def test_with_no_job_running_nothing_on_the_host_is_selected(tmp_path, no_kill):
    marker, other = tmp_path / 'm.marker', tmp_path / 'm.marker.other'
    marker.write_text('')
    other.write_text('')
    # Listing only: the detection predicate over every process of the host, from the beginning of time.
    assert shell_processes.detached(str(marker), str(other), 0) == []
    tracker = shell_processes.Tracker(root=2 ** 30)  # a root PID that does not exist: nothing descends from it
    tracker.poll()
    assert tracker.proven == {} and tracker.alive() == []
    shell_processes.reap(tracker, wait_s=0.2)
    assert no_kill.calls == []


@darwin_only
def test_detection_refuses_a_missing_marker_file(tmp_path):
    (tmp_path / 'm.marker').write_text('')
    with pytest.raises(shell_processes.CleanupError):
        shell_processes.detached(str(tmp_path / 'm.marker'), str(tmp_path / 'missing'), 0)


@darwin_only
def test_the_tracker_records_only_processes_this_test_spawned(no_kill):
    tracker = shell_processes.Tracker().start()
    process, spawned = _tree(0.5)
    time.sleep(0.2)
    tracker.stop()
    assert set(tracker.proven) == spawned
    process.wait()
    assert no_kill.calls == []


@darwin_only
def test_the_guard_refuses_every_pid_it_does_not_prove_and_sends_nothing(no_kill):
    tracker = shell_processes.Tracker().start()
    process, spawned = _tree(1)
    time.sleep(0.2)
    tracker.stop()
    host = next(pid for pid in shell_processes._pids(shell_processes._libproc())
                if pid not in spawned and pid not in (os.getpid(), os.getppid()))
    for pid in (os.getpid(), os.getppid(), 1, host):
        with pytest.raises(shell_processes.ProcessGuardError):
            shell_processes._signal(tracker, pid)
    child = min(spawned - {process.pid})
    recorded = tracker.proven[child]
    tracker.proven[child] = recorded + 1  # not the recorded process any more (PID reuse)
    with pytest.raises(shell_processes.ProcessGuardError):
        shell_processes._signal(tracker, child)
    tracker.proven[child] = tracker.since - 10  # started before the job
    with pytest.raises(shell_processes.ProcessGuardError):
        shell_processes._signal(tracker, child)
    tracker.proven[child] = recorded
    assert no_kill.calls == []
    process.wait()


@darwin_only
def test_reap_stops_the_recorded_tree_and_nothing_else(monkeypatch):
    tracker = shell_processes.Tracker().start()
    process, spawned = _tree(30)
    time.sleep(0.2)
    assert set(tracker.proven) <= spawned  # checked before any signal
    recorder = KillRecorder(allowed=spawned)
    monkeypatch.setattr(shell_processes.os, 'kill', recorder)
    shell_processes.reap(tracker)
    process.wait(timeout=5)
    assert set(recorder.calls) <= spawned and tracker.alive() == []


def test_off_macos_nothing_is_listed_or_signalled(monkeypatch, tmp_path):
    monkeypatch.setattr(shell_processes.sys, 'platform', 'linux')
    tracker = shell_processes.Tracker()
    tracker.poll()
    assert tracker.proven == {} and shell_processes.detached('/x', '/y', 0) == []
