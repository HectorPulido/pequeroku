"""Coordination between a single boot worker and its stop request."""

import subprocess
import threading
from concurrent.futures import CancelledError
from contextlib import contextmanager


class BootAttempt:
    """Guard disk writes, spawning and publication, but never wait for SSH under lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cancelled = threading.Event()
        self.child: subprocess.Popen | None = None

    @contextmanager
    def active(self):
        with self.lock:
            if self.cancelled.is_set():
                raise CancelledError()
            yield

    def cancel(self) -> subprocess.Popen | None:
        """Transfer responsibility for reaping the child to the caller."""
        with self.lock:
            self.cancelled.set()
            return self.child


def terminate_child(child: subprocess.Popen) -> None:
    """A child launched here can be stopped even before QEMU writes its PID."""
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=5)
