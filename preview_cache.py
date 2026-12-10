"""Small persistent cache for FFmpeg preview frames."""
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
import json


def cached_frame(source, seconds, render, cache_dir):
    """Return a 160x90 PPM, invalidating it when the recording changes."""
    source = Path(source)
    stat = source.stat()
    key = sha256(json.dumps([str(source.resolve()), stat.st_size, stat.st_mtime_ns,
                             f"{seconds:.3f}", 160, 90]).encode()).hexdigest()
    destination = Path(cache_dir) / f"{key}.ppm"
    try:
        data = destination.read_bytes()
        if data.startswith(b"P6\n"):
            return data
    except OSError:
        pass
    data = render(source, seconds)
    if not data.startswith(b"P6\n"):
        return data
    temporary = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=destination.parent, prefix=".frame-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        temporary.replace(destination)
    except OSError:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return data


def preview_cache_dir(settings_file):
    return Path(settings_file).parent / "preview-cache"
