"""Single-user, single-host POSIX exclusion; lock inodes must never be unlinked."""

import fcntl
import hashlib
import os
import stat
import threading
from pathlib import Path
from typing import Self

from collider_kvm.journal.models import OwnershipError


def host_root() -> Path:
    """Fixed host scope for exclusion and unresolved-target evidence."""
    root = Path("/tmp").resolve() / f"collider-kvm-owners-{os.getuid()}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OwnershipError("local ownership directory is not owned by this user")
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise OwnershipError("local ownership directory must have mode 0700")
    return root


class LocalOwner:
    def __init__(
        self, *, run_id: str, target_id: str, database: Path | None = None
    ) -> None:
        # Fixed host path, independent of DB location, cwd, TMPDIR or caller config.
        root = host_root()
        self._pid = os.getpid()
        self._thread = threading.get_ident()
        self._fds: list[int] = []
        identities = [f"run:{run_id}", f"target:{target_id}"]
        if database is not None:
            identities.append(f"database:{database}")
        try:
            for identity in sorted(identities):
                name = hashlib.sha256(identity.encode()).hexdigest() + ".lock"
                fd = os.open(root / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                self._fds.append(fd)
                os.set_inheritable(fd, False)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException as error:
            self.close()
            if isinstance(error, OSError):
                raise OwnershipError(
                    "another local executor owns the run/target"
                ) from error
            raise

    def check(self) -> None:
        if (
            not self._fds
            or self._pid != os.getpid()
            or self._thread != threading.get_ident()
        ):
            raise OwnershipError(
                "journal owner is closed or belongs to another process/thread"
            )

    def close(self) -> None:
        # No LOCK_UN: a forked child closing its copies must not unlock its parent.
        for fd in self._fds:
            os.close(fd)
        self._fds.clear()

    def __enter__(self) -> Self:
        self.check()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
