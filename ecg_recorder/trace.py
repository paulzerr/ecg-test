"""Optional bounded diagnostic sink, independent of the measurement writer."""

import json
import os
from pathlib import Path
import queue
import threading
import time


def _size(value: object) -> int:
    if isinstance(value, bytes):
        return len(value)
    if isinstance(value, str):
        return len(value) * 4
    if isinstance(value, dict):
        return sum(_size(k) + _size(v) for k, v in value.items())
    if isinstance(value, (tuple, list)):
        return sum(_size(v) for v in value)
    return 64


class DiagnosticLog:
    def __init__(self, path: Path, *, queue_records: int = 1024,
                 queue_bytes: int = 4 * 1024 * 1024, limit_bytes: int = 256 * 1024 * 1024):
        self.path, self.queue_bytes, self.limit_bytes = path, queue_bytes, limit_bytes
        self.queue = queue.Queue(maxsize=queue_records)
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.pending_bytes = self.omitted = self.written = self.bytes = 0
        self.accepted = 0
        self.error = None
        self.finished = False
        self.thread = threading.Thread(target=self._write, name='ecg-diagnostics', daemon=True)
        self.thread.start()

    def emit(self, kind: str, **fields: object) -> None:
        # Bound raw copies without serializing JSON on a callback/writer thread.
        size = 1024 + _size(fields)
        with self.lock:
            if self.done.is_set() or self.error or self.pending_bytes + size > self.queue_bytes:
                self.omitted += 1
                return
            try:
                self.queue.put_nowait((size, {'kind': kind, 'monotonic_ns': time.monotonic_ns(),
                                             'utc_ns': time.time_ns(), **fields}))
            except queue.Full:
                self.omitted += 1
                return
            self.pending_bytes += size
            self.accepted += 1

    def _write(self) -> None:
        try:
            with self.path.open('x', buffering=65536) as file:
                while not self.done.is_set() or not self.queue.empty():
                    try:
                        size, record = self.queue.get(timeout=.02)
                    except queue.Empty:
                        continue
                    encoded = json.dumps(record, default=lambda value: value.hex(), allow_nan=False) + '\n'
                    if self.bytes + len(encoded.encode()) > self.limit_bytes:
                        raise OSError('Diagnostic log size limit reached')
                    file.write(encoded)
                    with self.lock:
                        self.pending_bytes -= size
                        self.written += 1
                        self.bytes += len(encoded.encode())
                file.flush()
                os.fsync(file.fileno())
        except Exception as error:
            with self.lock:
                self.error = f'{type(error).__name__}: {error}'
        finally:
            with self.lock:
                if self.error:
                    while not self.queue.empty():
                        self.queue.get_nowait()
                    self.pending_bytes = 0
                self.finished = True

    def close(self) -> None:
        if self.done.is_set():
            return
        self.done.set()
        self.thread.join(.2)

    def status(self) -> dict:
        with self.lock:
            return {'requested': True, 'written_records': self.written, 'omitted_records': self.omitted,
                    'unwritten_records': self.accepted - self.written,
                    'pending_bytes': self.pending_bytes, 'bytes': self.bytes, 'error': self.error,
                    'finished': self.finished,
                    'complete': self.finished and not self.error and not self.omitted and not self.pending_bytes}
