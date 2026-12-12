"""Local handoff only. A complete package appears under root/target/SHA256(key)."""

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path


_MEDIA = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".wmv", ".m4v", ".mpeg",
    ".mp3", ".ogg", ".wav", ".m4a", ".aac", ".opus", ".flac",
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".pdf",
}
_PUBLIC_POST = re.compile(r"https://t\.me/[A-Za-z0-9_]{1,32}/[0-9]+")


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_dir(path: Path) -> None:
    if path.is_symlink():
        raise ValueError("Spool directory cannot be a symbolic link")
    if not path.exists():
        _ensure_dir(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
        _sync_dir(path.parent)
    if not path.is_dir() or path.is_symlink():
        raise ValueError("Invalid spool directory")


def _write(path: Path, content: bytes | Path) -> None:
    with path.open("xb") as dest:
        if isinstance(content, bytes):
            dest.write(content)
        else:
            try:
                fd = os.open(content, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError as exc:
                raise OSError(exc.errno, "Cannot open spool input") from None
            with os.fdopen(fd, "rb") as src:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("Expected a regular media file")
                shutil.copyfileobj(src, dest, length=1024 * 1024)
        dest.flush()
        os.fsync(dest.fileno())


def export(root: Path, target: str, key: str, text: str, media: list[Path], *,
           source_url: str | None = None) -> Path:
    """Atomically stage one immutable version per key in a trusted local POSIX spool.

    Retry the same key after a crash, even if the original media was removed.
    Use a new key for edits. Never embed raw keys, paths or signed URLs in metadata.
    """
    if target not in ("vk", "rutube") or not key.strip():
        raise ValueError("Invalid spool target or empty key")

    folder = root / target
    _ensure_dir(root)
    _ensure_dir(folder)
    final = folder / hashlib.sha256(key.encode()).hexdigest()
    files = []
    for i, path in enumerate(media, 1):
        ext = path.suffix.lower()
        files.append(f"{i:03d}{ext if ext in _MEDIA else '.bin'}")

    title = next((line.strip() for line in text.splitlines() if line.strip()), "")
    metadata = {
        "target": target,
        "title": title[:100].rstrip() or ("Видео" if target == "rutube" else "Публикация"),
        "body": text,
        "source_url": source_url if _PUBLIC_POST.fullmatch(source_url or "") else None,
        "media": files,
    }
    doc = (json.dumps(metadata, ensure_ascii=False, indent=2) + "\n").encode()
    caption = text.encode()

    def existing() -> Path:
        # Never overwrite operator edits, follow links, or accept an incomplete package.
        if (final.is_symlink() or not final.is_dir()
                or any((final / f).is_symlink() or not (final / f).is_file()
                       for f in ["metadata.json", "text.txt", *files])
                or (final / "metadata.json").read_bytes() != doc
                or (final / "text.txt").read_bytes() != caption):
            raise FileExistsError("Conflicting or incomplete spool package")
        _sync_dir(folder)
        return final

    if final.exists() or final.is_symlink():
        return existing()

    # Build privately on the same filesystem. Only the final rename publishes a job.
    with tempfile.TemporaryDirectory(dir=folder, prefix=".staging-") as tmp:
        stage = Path(tmp)
        for name, path in zip(files, media, strict=True):
            _write(stage / name, path)
        _write(stage / "text.txt", caption)
        _write(stage / "metadata.json", doc)
        _sync_dir(stage)
        try:
            stage.rename(final)
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
            return existing()  # another writer finished the same key first
        _sync_dir(folder)
    return final
