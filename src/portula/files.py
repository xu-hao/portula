"""Atomic filesystem helpers with symlink refusal."""

import os
from pathlib import Path
import tempfile

from .validation import PortulaError


def refuse_symlink(path: Path, *, label: str = "state") -> None:
    """Raise ``PortulaError`` if *path* itself is a symbolic link."""
    if path.is_symlink():
        raise PortulaError(f"{label}: refusing symlink at {path}")


def atomic_write(path: Path, data: str | bytes, *, label: str = "state") -> None:
    """Write *data* to *path* atomically via a same-directory temporary file."""
    target = Path(path)
    refuse_symlink(target, label=label)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    tmp_name: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False
        ) as handle:
            tmp_name = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        refuse_symlink(target, label=label)
        os.replace(tmp_name, target)
    except OSError as exc:
        raise PortulaError(f"{label}: cannot write {target}: {exc}") from exc
    finally:
        if tmp_name and os.path.exists(tmp_name):
            os.unlink(tmp_name)
