"""Prepare a complete, stable task-config directory before a Hive instance starts."""

import hashlib
from pathlib import Path
import shutil
from uuid import uuid4


async def prepare_configs(instance_dir: Path, source: str, cache: Path, is_dsh: bool, download) -> Path:
    if is_dsh:
        # QC publishes new task bindings at the same URI. Isolate inputs between
        # instances, and reuse the complete snapshot for retries of this run.
        source_id = hashlib.sha256(source.encode()).hexdigest()
        snapshot = instance_dir / f"dsh-configs-{source_id}"
        if not snapshot.is_dir():
            # The production instance volume supports symlink creation but rejects
            # rename. Only link a completed download; concurrent starters share the winner.
            attempt = instance_dir / f".dsh-configs-{uuid4().hex}"
            attempt.mkdir()
            published = False
            try:
                await download(attempt)
                try:
                    snapshot.symlink_to(attempt.name, target_is_directory=True)
                    published = True
                except FileExistsError:
                    if not snapshot.is_dir():
                        raise
            finally:
                if not published:
                    shutil.rmtree(attempt)
    else:
        snapshot = cache
        if not cache.is_dir() or not any(cache.iterdir()):
            cache.mkdir(parents=True, exist_ok=True)
            try:
                await download(cache)
            except Exception:
                shutil.rmtree(cache, ignore_errors=True)
                raise

    # The platform's config browser uses this link as well as the runner.
    link = instance_dir / "configs"
    target = snapshot.name if is_dsh else snapshot.absolute()
    while True:
        try:
            link.symlink_to(target, target_is_directory=True)
            break
        except FileExistsError:
            if link.resolve() == snapshot.resolve():
                break
            # Migrate a legacy shared-cache link or downloaded directory on restart.
            if link.is_dir() and not link.is_symlink():
                try:
                    shutil.rmtree(link)
                except FileNotFoundError:
                    pass
            else:
                link.unlink(missing_ok=True)

    directory = link
    while True:
        entries = list(directory.iterdir())
        if len(entries) != 1 or not entries[0].is_dir():
            return directory
        directory = entries[0]
