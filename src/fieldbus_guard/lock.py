"""One write at a time per physical device, across processes of one machine (POSIX ``flock``).

Every application that may write to a device must use the same directory and declare the same identity. The lock does
not reach other machines, and does not stop an application that does not take it.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
from pathlib import Path


class DeviceLock:
    def __init__(self, directory: Path, identity: str) -> None:
        name = hashlib.sha256(identity.strip().casefold().encode()).hexdigest()[:32]
        self.path = Path(directory) / f"{name}.lock"
        self._fd: int | None = None

    def acquire(self) -> bool:
        """Without waiting. False when someone else holds it."""
        if self._fd is not None:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return True

    def release(self) -> None:
        """The file stays: removing it would let two processes lock two different files."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)
