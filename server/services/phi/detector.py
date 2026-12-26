"""Shared local process that finds names and addresses in free text.

The model needs about 2 GB of memory and every MCP client starts its own Byaan process, so one detector is shared by
all of them over a private Unix socket. It starts on first use and exits when idle. Text never leaves the machine.

Run ``python -m server.services.phi.detector --download`` once to fetch the model.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import OrderedDict
from pathlib import Path

from server.services.phi.text import Span

MODEL_NAME = "knowledgator/gliner-pii-base-v1.0"
MODEL_REVISION = "5401231a6168725c3e8c7255a8992d6160db4f3d"
THRESHOLD = 0.3
LABELS = {
    "person name": "NAME",
    "street address": "ADDRESS",
    "phone number": "PHONE",
    "email address": "EMAIL",
    "date of birth": "DOB",
}

IDLE_SECONDS = 15 * 60
START_TIMEOUT_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 45
STREAM_LIMIT = 32 * 1024 * 1024
CHUNK_WORDS = 160
CHUNK_OVERLAP = 20
CACHE_SIZE = 5000


class DetectorUnavailable(RuntimeError):
    """The local model cannot be used, so free text must be hidden."""


def _runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    path = Path(base) / f"byaan-phi-{os.getuid()}"
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise DetectorUnavailable("the detector directory is not private to this user")
    return path


def _socket_path() -> Path:
    return _runtime_dir() / "detector.sock"


# --- Client ------------------------------------------------------------------------------------------------------


async def _connect() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    path = str(_socket_path())
    try:
        return await asyncio.open_unix_connection(path, limit=STREAM_LIMIT)
    except OSError:
        pass

    process = subprocess.Popen(
        [sys.executable, "-m", "server.services.phi.detector"],
        cwd=Path(__file__).resolve().parents[3],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(START_TIMEOUT_SECONDS * 4):
        await asyncio.sleep(0.25)
        try:
            return await asyncio.open_unix_connection(path, limit=STREAM_LIMIT)
        except OSError:
            # Exit code 0 means another process won the race to start the detector.
            if process.poll() not in (None, 0):
                raise DetectorUnavailable("the local detector is not installed") from None
    raise DetectorUnavailable("the local detector did not start in time")


async def detect(texts: list[str]) -> list[list[Span]]:
    """Return the identifiers found in each text. Raises DetectorUnavailable on any failure."""
    if not texts:
        return []
    if sys.platform == "win32":
        raise DetectorUnavailable("the local detector needs Unix sockets")
    try:
        reader, writer = await _connect()
        try:
            writer.write(json.dumps(texts).encode() + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), REQUEST_TIMEOUT_SECONDS)
        finally:
            writer.close()
        found = json.loads(line)
        if not isinstance(found, list) or len(found) != len(texts):
            raise DetectorUnavailable("the local detector gave an incomplete answer")
        return [[Span(*span) for span in spans] for spans in found]
    except DetectorUnavailable:
        raise
    except Exception as error:
        raise DetectorUnavailable("the local detector failed") from error


# --- Server ------------------------------------------------------------------------------------------------------


def chunks(text: str) -> list[tuple[int, str]]:
    """Split long text into overlapping windows that fit the model, with their offsets."""
    positions = [(m.start(), m.end()) for m in re.finditer(r"\S+", text)]
    if len(positions) <= CHUNK_WORDS:
        return [(0, text)]
    result = []
    for start in range(0, len(positions), CHUNK_WORDS - CHUNK_OVERLAP):
        window = positions[start : start + CHUNK_WORDS]
        result.append((window[0][0], text[window[0][0] : window[-1][1]]))
        if start + CHUNK_WORDS >= len(positions):
            break
    return result


class _Model:
    def __init__(self) -> None:
        os.environ["HF_HUB_OFFLINE"] = "1"
        import torch
        from gliner import GLiNER

        torch.set_num_threads(max(1, min(4, (os.cpu_count() or 2) // 2)))
        self._model = GLiNER.from_pretrained(MODEL_NAME, revision=MODEL_REVISION)
        self._cache: OrderedDict[str, list[list]] = OrderedDict()

    def find(self, texts: list[str]) -> list[list[list]]:
        results = {t: self._cache[t] for t in texts if t in self._cache}
        missing = [t for t in dict.fromkeys(texts) if t not in results]
        pieces = [(text, offset, piece) for text in missing for offset, piece in chunks(text)]
        pieces.sort(key=lambda item: len(item[2]))
        for text in missing:
            results[text] = []
        if pieces:
            predictions = self._model.inference(
                [piece for _, _, piece in pieces], list(LABELS), threshold=THRESHOLD, batch_size=16
            )
            for (text, offset, _), entities in zip(pieces, predictions, strict=True):
                results[text] += [[e["start"] + offset, e["end"] + offset, LABELS[e["label"]]] for e in entities]
        for text in missing:
            self._cache[text] = results[text]
        while len(self._cache) > CACHE_SIZE:
            self._cache.popitem(last=False)
        return [results[t] for t in texts]


async def _serve() -> None:
    import fcntl

    directory = _runtime_dir()
    # The lock is held while this process serves, so only one copy of the model is loaded.
    with open(directory / "detector.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        await _serve_model()


async def _serve_model() -> None:
    model = await asyncio.to_thread(_Model)
    path = _socket_path()
    path.unlink(missing_ok=True)
    loop = asyncio.get_running_loop()
    last_used = loop.time()
    active = 0
    one_at_a_time = asyncio.Lock()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal last_used, active
        active += 1
        try:
            texts = json.loads(await reader.readline())
            async with one_at_a_time:
                found = await asyncio.to_thread(model.find, texts)
            writer.write(json.dumps(found).encode() + b"\n")
            await writer.drain()
        except Exception:
            # Closing without an answer makes the client hide the text. Nothing is logged: it could contain PHI.
            pass
        finally:
            active -= 1
            last_used = loop.time()
            writer.close()

    previous = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(handle, path=str(path), limit=STREAM_LIMIT)
    finally:
        os.umask(previous)
    async with server:
        while active or loop.time() - last_used < IDLE_SECONDS:
            await asyncio.sleep(5)
    path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="fetch the pinned model and exit")
    if parser.parse_args().download:
        from gliner import GLiNER

        GLiNER.from_pretrained(MODEL_NAME, revision=MODEL_REVISION)
        print(f"Ready: {MODEL_NAME}@{MODEL_REVISION[:8]}")
        return
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
