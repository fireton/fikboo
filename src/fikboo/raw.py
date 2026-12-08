"""Atomic no-clobber output, including concurrent writers."""
import os
from pathlib import Path
import re
import tempfile


def default_filename(book, extension='json'):
    stem = f"{', '.join(a.name for a in book.authors)} — {book.title}"
    stem = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', '_', stem).strip(' .')
    # macOS filenames are limited in bytes, not Unicode code points.
    while len(stem.encode('utf-8')) > 220:
        stem = stem[:-1]
    return (stem or 'book') + '.' + extension


def write_raw(book, destination):
    return write_payload(book.to_json().encode('utf-8'), destination)


def write_payload(payload, destination):
    """Publish already validated bytes without replacing an existing file."""
    destination = Path(destination).expanduser().absolute()
    fd, temporary = tempfile.mkstemp(prefix='.fikboo-', suffix='.tmp', dir=destination.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        suffix = 0
        while True:
            candidate = destination if not suffix else destination.with_name(f'{destination.stem} ({suffix}){destination.suffix}')
            try:
                # A hard link atomically publishes the complete file and fails if
                # the destination already exists. Temp lives on the same volume.
                os.link(temporary, candidate)
                return candidate
            except FileExistsError:
                suffix += 1
    finally:
        os.unlink(temporary)
