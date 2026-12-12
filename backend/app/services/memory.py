"""Hand freed memory back to the operating system after a memory-heavy job.

CPython frees objects into glibc's malloc, which keeps the pages for reuse rather than
returning them, so the process's memory stays at the job's peak. On a host that restarts
the service above a fixed limit (Render free: 512 MB), that peak then becomes the baseline.
malloc_trim gives the free pages back; it does nothing on non-glibc systems (macOS).
"""
import ctypes
import ctypes.util
import gc
import logging

logger = logging.getLogger(__name__)

try:
    _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
    _malloc_trim = _libc.malloc_trim
except (OSError, AttributeError):
    _malloc_trim = None


def release_memory() -> None:
    gc.collect()
    if _malloc_trim is not None:
        try:
            _malloc_trim(0)
        except Exception:  # pragma: no cover - never let cleanup fail the caller
            logger.debug("malloc_trim failed", exc_info=True)
