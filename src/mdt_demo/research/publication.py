"""Publish a group of local files with serialized writers and rollback on errors."""

from contextlib import contextmanager
import os
from pathlib import Path


@contextmanager
def _publication_lock(directory):
    """Serialize writers without adding a lock file to the published pack."""
    if os.name == "posix":
        import fcntl

        fd = os.open(directory, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)
    else:
        lock = directory / ".archive-publication"
        lock.mkdir()
        try:
            yield
        finally:
            lock.rmdir()


def publish_files(staged: Path, directory: Path, names: tuple[str, ...], *, withdraw_first: str | None = None):
    """Replace selected files together. Withdraw stale consensus until all supporting files are ready."""
    if (not names or len(set(names)) != len(names) or any(not name or Path(name).name != name for name in names)
            or (withdraw_first is not None and withdraw_first != names[-1])):
        raise ValueError("发布文件名须独立且唯一，需先撤回的文件应在最后写入。")
    with _publication_lock(directory):
        backup = staged / "previous"
        backup.mkdir()
        for name in names:
            target = directory / name
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise ValueError("输出目标与已有目录或符号链接冲突。")
            if target.is_file():
                os.link(target, backup / name)
        changed = []
        try:
            if withdraw_first and (directory / withdraw_first).exists():
                (directory / withdraw_first).unlink()
                changed.append(withdraw_first)
            for name in names:
                source = staged / name
                if name == withdraw_first and not source.exists():
                    continue
                source.replace(directory / name)
                if name not in changed:
                    changed.append(name)
        except BaseException:
            for name in reversed(changed):
                if (backup / name).exists():
                    os.replace(backup / name, directory / name)
                else:
                    (directory / name).unlink(missing_ok=True)
            raise
