"""The processes of one shell-mode turn: proven by parentage, stopped only when proven (macOS, libproc).

A Tracker polls the process table during the turn and records a process as the job's only when it was observed
as a child of the worker or of a process already recorded, has the worker's user ID, and started after the
tracker. reap() signals only recorded processes, and checks each one again (recorded, same start time, same
user, started after the tracker) immediately before the signal; anything else raises ProcessGuardError and is
never signalled. No process is ever chosen by a host-wide search.

A process that detached quickly (fork, setsid, fork, exit) can escape the parent chain before a poll sees it.
detached() looks for such processes without signalling them: it lists processes of this user started since the
turn that run under the turn's sandbox policy (they may stat the run's marker file and may not stat a second
existing file beside it, which no other policy on the host tells apart). A match fails the job closed; it is
never signalled, because it is not proven.
"""
from __future__ import annotations

import ctypes
import os
import signal
import sys
import threading
import time

from ..port.edit_sandbox import CleanupError

_PROC_PIDTBSDINFO = 3
_BSDINFO_SIZE = 136
_ZOMBIE = 5
_FILTER_NONE, _FILTER_PATH = 0, 1
POLL_S = 0.02
DETECTION_PASSES = 5
DETECTION_GAP_S = 0.05


class ProcessGuardError(RuntimeError):
    """A signal was about to go to a process that is not proven to belong to the job; nothing was sent."""


def _libproc():
    library = ctypes.CDLL('/usr/lib/libproc.dylib')
    library.proc_listallpids.restype = ctypes.c_int
    library.proc_pidinfo.restype = ctypes.c_int
    return library


def _pids(library):
    count = max(library.proc_listallpids(None, 0), 64)
    for _ in range(4):
        buffer = (ctypes.c_int * (count + 512))()
        found = library.proc_listallpids(buffer, ctypes.sizeof(buffer))
        if 0 <= found < len(buffer):
            return [pid for pid in buffer[:found] if pid > 1]
        count = found * 2
    raise CleanupError('could not list processes')


def _info(library, pid):
    """(parent PID, user ID, start time in microseconds, zombie) of a live process, or None."""
    data = ctypes.create_string_buffer(_BSDINFO_SIZE)
    if library.proc_pidinfo(ctypes.c_int(pid), _PROC_PIDTBSDINFO, ctypes.c_uint64(0), data,
                            _BSDINFO_SIZE) != _BSDINFO_SIZE:
        return None
    raw = data.raw
    status, ppid, uid = (int.from_bytes(raw[offset:offset + 4], sys.byteorder) for offset in (4, 16, 20))
    seconds, micros = (int.from_bytes(raw[offset:offset + 8], sys.byteorder) for offset in (120, 128))
    return ppid, uid, seconds * 1_000_000 + micros, status == _ZOMBIE


class Tracker:
    """The proven process tree of one turn: descendants of `root` (the worker) started after the tracker."""

    def __init__(self, root=None):
        self.root = os.getpid() if root is None else root
        self.since = int(time.time() * 1_000_000) - 1_000
        self.proven = {}
        self._others = {}
        self._library = _libproc() if sys.platform == 'darwin' else None
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

    def poll(self):
        """Record every new descendant visible now (repeated until no new one is found in the listing).

        A parent counts only while it is alive with its recorded start time: a recorded process that exited, or
        whose PID now belongs to another process, is dropped, so a reused PID never vouches for its children.
        """
        if self._library is None:
            return
        with self._lock:
            current = {}
            for pid in _pids(self._library):
                info = _info(self._library, pid)
                if info is not None:
                    current[pid] = info
            for pid, start in list(self.proven.items()):
                if pid not in current or current[pid][2] != start:
                    del self.proven[pid]
            pending = {pid: info for pid, info in current.items()
                       if pid not in self.proven and pid != self.root and self._others.get(pid) != info[2]}
            parents = set(self.proven) | {self.root}
            changed = True
            while changed:
                changed = False
                for pid, (ppid, uid, start, _zombie) in list(pending.items()):
                    if ppid in parents and uid == os.getuid() and start >= self.since:
                        self.proven[pid] = start
                        parents.add(pid)
                        del pending[pid]
                        changed = True
            self._others.update((pid, info[2]) for pid, info in pending.items())

    def _loop(self):
        while not self._stop.wait(POLL_S):
            try:
                self.poll()
            except CleanupError:
                pass

    def start(self):
        self.poll()
        self._thread = threading.Thread(target=self._loop, name='agy-bridge-shell-tracker', daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        self.poll()

    def check(self, pid):
        """Raise ProcessGuardError unless `pid` is a live, recorded process of this turn (same start time)."""
        start = self.proven.get(pid)
        if start is None or pid <= 1 or pid in (os.getpid(), self.root) or start < self.since:
            raise ProcessGuardError('refusing to signal PID %s: not a recorded process of this job' % pid)
        info = _info(self._library, pid) if self._library is not None else None
        if info is None:
            return False
        if info[1] != os.getuid() or info[2] != start:
            raise ProcessGuardError('refusing to signal PID %s: it is no longer the recorded process' % pid)
        return not info[3]

    def alive(self):
        found = []
        for pid in sorted(self.proven):
            try:
                if self.check(pid):
                    found.append(pid)
            except ProcessGuardError:
                continue
        return found


def _signal(tracker, pid):
    """The only place shell mode sends a signal: a PID the tracker proves, checked again right before."""
    if tracker.check(pid):
        os.kill(pid, signal.SIGKILL)


def reap(tracker, wait_s=3.0):
    """SIGKILL the recorded processes of the turn that are still running; CleanupError when one stays."""
    tracker.stop()
    end = time.monotonic() + wait_s
    while True:
        tracker.poll()
        alive = tracker.alive()
        if not alive:
            return
        if time.monotonic() >= end:
            raise CleanupError('%d process(es) of the shell job could not be stopped' % len(alive))
        for pid in alive:
            try:
                _signal(tracker, pid)
            except (OSError, ProcessGuardError):
                pass
        time.sleep(0.05)


def detached(marker, other, since_us, passes=DETECTION_PASSES):
    """PIDs of this user's processes started at or after `since_us` that run under the policy allowing `marker`.

    Detection only: the result is never signalled. Both files must exist; a missing file reads as denied under
    most policies, which would match unrelated sandboxed processes.
    """
    if sys.platform != 'darwin':
        return []
    if not (os.path.isfile(marker) and os.path.isfile(other)):
        raise CleanupError('the job process marker files are missing')
    check = ctypes.CDLL('/usr/lib/libSystem.B.dylib').sandbox_check
    check.restype = ctypes.c_int
    library = _libproc()
    marker, other = os.path.realpath(marker).encode(), os.path.realpath(other).encode()
    found = set()
    for number in range(passes):  # several passes: a process that keeps forking new PIDs is caught in one of them
        if number:
            time.sleep(DETECTION_GAP_S)
        for pid in _pids(library):
            info = _info(library, pid)
            if pid == os.getpid() or info is None or info[3] or info[1] != os.getuid() or info[2] < since_us:
                continue
            pid_c = ctypes.c_int(pid)
            if (check(pid_c, None, ctypes.c_int(_FILTER_NONE)) == 1
                    and check(pid_c, b'file-read-metadata', ctypes.c_int(_FILTER_PATH), ctypes.c_char_p(marker)) == 0
                    and check(pid_c, b'file-read-metadata', ctypes.c_int(_FILTER_PATH), ctypes.c_char_p(other)) == 1):
                found.add(pid)
    return sorted(found)
