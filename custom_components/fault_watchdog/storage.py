"""Small private journal with detectable write failures before side effects."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def load(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as handle:
            result = json.load(handle)
    except FileNotFoundError:
        return {"version": 1, "incidents": {}}
    if result["version"] != 1 or not isinstance(result["incidents"], dict):
        raise ValueError("Unsupported watcher journal")
    return result


def save(path: Path, value: dict) -> None:
    path.parent.mkdir(exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".fault_watchdog-", delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(value, handle, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)
