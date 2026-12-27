"""Bounded subprocess I/O for the two local code tools, including on Windows selector loops."""
from __future__ import annotations

import asyncio
import codecs
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

MAX_STREAM = 16_384
_SLOTS = threading.BoundedSemaphore(3)


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    cwd: Path
    env: dict[str, str]
    seconds: float
    # Host code is sent only after the interpreter is in a Windows job.
    source: bytes | None = None
    supervise_tree: bool = False


def _windows_job(process: subprocess.Popen):
    """Kill the whole host job on handle close, including if the desktop backend exits."""
    import ctypes as ct
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR

    class BasicLimits(ct.Structure):
        _fields_ = [('per_process', ct.c_int64), ('per_job', ct.c_int64), ('flags', DWORD),
                    ('min_ws', ct.c_size_t), ('max_ws', ct.c_size_t), ('active', DWORD),
                    ('affinity', ct.c_size_t), ('priority', DWORD), ('scheduling', DWORD)]

    class ExtendedLimits(ct.Structure):
        _fields_ = [('basic', BasicLimits), ('io', ct.c_uint64 * 6), ('process_memory', ct.c_size_t),
                    ('job_memory', ct.c_size_t), ('peak_process', ct.c_size_t), ('peak_job', ct.c_size_t)]

    kernel = ct.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateJobObjectW
    create.argtypes, create.restype = [ct.c_void_p, LPCWSTR], HANDLE
    configure = kernel.SetInformationJobObject
    configure.argtypes, configure.restype = [HANDLE, ct.c_int, ct.c_void_p, DWORD], BOOL
    assign = kernel.AssignProcessToJobObject
    assign.argtypes, assign.restype = [HANDLE, HANDLE], BOOL
    close = kernel.CloseHandle
    close.argtypes, close.restype = [HANDLE], BOOL
    job = create(None, None)
    if not job:
        raise ct.WinError(ct.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000 | 0x8 | 0x200  # KILL_ON_JOB_CLOSE, ACTIVE_PROCESS, JOB_MEMORY
        limits.basic.active = 24
        limits.job_memory = 2 * 1024**3
        if not configure(job, 9, ct.byref(limits), ct.sizeof(limits)) or not assign(job, int(process._handle)):
            raise ct.WinError(ct.get_last_error())
    except BaseException:
        close(job)
        raise
    return lambda: close(job)


def _run(command: Command, stop: threading.Event, emit=None) -> dict:
    if command.source is not None and os.name != 'nt':
        raise OSError('Host execution requires Windows')
    if stop.is_set():
        raise asyncio.CancelledError
    start = time.monotonic()
    process = subprocess.Popen(
        command.argv, cwd=command.cwd, env=command.env, shell=False, bufsize=0,
        stdin=subprocess.PIPE if command.source is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    output, errors = bytearray(), bytearray()
    overflow = threading.Event()
    close_job = None
    workers = []

    def drain(pipe, buffer):
        with pipe:
            while chunk := pipe.read(4096):
                left = MAX_STREAM - len(buffer)
                buffer.extend(chunk[:left])
                if emit and left:
                    emit('stdout' if buffer is output else 'stderr', chunk[:left])
                if len(chunk) > left:
                    overflow.set()
                    break

    def feed():
        with process.stdin:
            try:
                view = memoryview(command.source)
                while view:
                    written = process.stdin.write(view)
                    if not written:
                        break
                    view = view[written:]
            except BrokenPipeError:
                pass

    reason = ''
    try:
        if command.source is not None or (command.supervise_tree and os.name == 'nt'):
            close_job = _windows_job(process)
        for target, args in [(drain, (process.stdout, output)), (drain, (process.stderr, errors)),
                             *([(feed, ())] if command.source is not None else [])]:
            worker = threading.Thread(target=target, args=args, daemon=True)
            worker.start()
            workers.append(worker)
        while process.poll() is None:
            if stop.wait(0.025):
                raise asyncio.CancelledError
            if overflow.is_set() or time.monotonic() - start >= command.seconds:
                reason = 'output_limit' if overflow.is_set() else 'timeout'
                break
    finally:
        if close_job:
            close_job()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        for worker in workers:
            worker.join(timeout=1)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe and not pipe.closed:
                pipe.close()
    if overflow.is_set():
        reason = 'output_limit'
    return {'exit_code': process.returncode, 'duration_ms': round((time.monotonic() - start) * 1000),
            'stdout': output.decode('utf-8', 'replace'), 'stderr': errors.decode('utf-8', 'replace'),
            'status': reason or ('error' if process.returncode else 'ok')}


async def execute(command: Command, progress=None) -> dict:
    """No unbounded queue of pending runs. Cancellation also signals the process supervisor."""
    stop = threading.Event()

    # Coalesce on the event loop. Pipe readers never call async APIs and can
    # never retain more than the per-stream output budget, even on slow clients.
    guard = threading.Lock()
    pending = {'stdout': bytearray(), 'stderr': bytearray()}
    decoders = {stream: codecs.getincrementaldecoder('utf8')('replace') for stream in pending}

    def emit(stream, chunk):
        with guard:
            pending[stream].extend(chunk)

    async def flush(final=False):
        for stream, decoder in decoders.items():
            with guard:
                buf = bytes(pending[stream])
                pending[stream].clear()
            chunk = decoder.decode(buf, final=final)
            if not command.source and stream == 'stderr':
                # Monty encodes the final expression and timing here.
                continue
            for pos in range(0, len(chunk), 1024):
                await progress(detail=stream + ' · ' + chunk[pos:pos + 1024])

    def supervise():
        if not _SLOTS.acquire(blocking=False):
            raise BlockingIOError
        try:
            return _run(command, stop, emit if progress else None)
        finally:
            _SLOTS.release()

    task = asyncio.create_task(asyncio.to_thread(supervise))
    try:
        if progress:
            while not task.done():
                await asyncio.wait([task], timeout=.08)
                await flush()
            await flush(final=True)
        return await asyncio.shield(task)
    except BaseException:
        stop.set()
        await asyncio.gather(task, return_exceptions=True)
        raise
