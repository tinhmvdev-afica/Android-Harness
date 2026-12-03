"""Own the process tree, including children left behind after a successful exit."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import tempfile


class WindowsJob:
    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w
        self.c = c
        self.api = c.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([c.c_void_p, w.LPCWSTR], w.HANDLE),
            "SetInformationJobObject": ([w.HANDLE, c.c_int, c.c_void_p, w.DWORD], w.BOOL),
            "QueryInformationJobObject": ([w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p], w.BOOL),
            "AssignProcessToJobObject": ([w.HANDLE, w.HANDLE], w.BOOL),
            "TerminateJobObject": ([w.HANDLE, w.UINT], w.BOOL),
            "CloseHandle": ([w.HANDLE], w.BOOL),
            "OpenProcess": ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            "WaitForSingleObject": ([w.HANDLE, w.DWORD], w.DWORD),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.api, name)
            function.argtypes, function.restype = args, result

        class BasicLimits(c.Structure):
            _fields_ = [("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
                        ("min_ws", c.c_size_t), ("max_ws", c.c_size_t), ("active_limit", w.DWORD),
                        ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]

        class Limits(c.Structure):
            _fields_ = [("basic", BasicLimits), ("io", c.c_uint64 * 6),
                        ("process_memory", c.c_size_t), ("job_memory", c.c_size_t),
                        ("peak_process", c.c_size_t), ("peak_job", c.c_size_t)]

        class Accounting(c.Structure):
            _fields_ = [("times", c.c_int64 * 4), ("faults", w.DWORD), ("total", w.DWORD),
                        ("active", w.DWORD), ("terminated", w.DWORD)]

        self.accounting = Accounting
        self.handle = self.api.CreateJobObjectW(None, None)
        self.check(self.handle)
        limits = Limits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        try:
            self.check(self.api.SetInformationJobObject(self.handle, 9, c.byref(limits), c.sizeof(limits)))
        except BaseException:
            self.close()
            raise

    def check(self, result):
        if not result:
            raise self.c.WinError(self.c.get_last_error())

    def assign(self, process):
        self.check(self.api.AssignProcessToJobObject(self.handle, int(process._handle)))

    def terminate(self):
        # ActiveProcesses can reach zero before terminating children release file handles.
        handles = []
        size = 4096
        try:
            while True:
                buffer = self.c.create_string_buffer(size)
                if self.api.QueryInformationJobObject(self.handle, 3, buffer, size, None):
                    count = self.c.c_uint32.from_buffer(buffer, 4).value
                    pids = (self.c.c_size_t * count).from_buffer(buffer, 8)
                    for pid in pids:
                        handle = self.api.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
                        if handle:
                            handles.append(handle)
                        elif self.c.get_last_error() != 87:  # Already exited.
                            self.check(False)
                    break
                if self.c.get_last_error() != 234:  # ERROR_MORE_DATA
                    self.check(False)
                size *= 2
            self.check(self.api.TerminateJobObject(self.handle, 1))
            deadline = time.monotonic() + 10
            for handle in handles:
                remaining = max(0, int((deadline - time.monotonic()) * 1000))
                if self.api.WaitForSingleObject(handle, remaining) != 0:
                    raise TimeoutError("Job process did not finish termination")
            while True:
                info = self.accounting()
                self.check(self.api.QueryInformationJobObject(self.handle, 1, self.c.byref(info), self.c.sizeof(info), None))
                if info.active == 0:
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError("Job still has active processes")
                time.sleep(0.01)
        finally:
            for handle in handles:
                self.api.CloseHandle(handle)

    def close(self):
        if self.handle:
            handle, self.handle = self.handle, None
            self.check(self.api.CloseHandle(handle))


class ProcessTree:
    def __init__(self):
        self.process = None
        self.job = None

    def start(self, command, cwd, log, *, stderr=None, env=None, input_path=None, interactive=False):
        stderr = subprocess.STDOUT if stderr is None else stderr
        if os.name == "nt":
            self.job = WindowsJob()
            gate = str(Path(__file__).with_name("process_gate.py"))
            forwarded = ["--stdin-file", str(input_path)] if input_path else (["--stdin-pipe"] if interactive else [])
            self.process = subprocess.Popen([sys.executable, gate, *forwarded, *command], cwd=cwd, stdin=subprocess.PIPE,
                                            stdout=log, stderr=stderr, env=env,
                                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
            self.job.assign(self.process)
            # No user command can start before job assignment succeeds.
            self.process.stdin.write(b"G")
            self.process.stdin.flush()
            if not interactive:
                self.process.stdin.close()
        else:
            stream = open(input_path, "rb") if input_path else None
            try:
                self.process = subprocess.Popen(command, cwd=cwd, stdin=stream if stream else (subprocess.PIPE if interactive else subprocess.DEVNULL),
                                                stdout=log, stderr=stderr, env=env, start_new_session=True)
            finally:
                if stream:
                    stream.close()
        return self.process

    def stop(self):
        """Return cleanup errors instead of masking the original stage failure."""
        errors = []
        try:
            if self.job:
                self.job.terminate()
            elif self.process:
                # shortcut: POSIX children can escape with setsid; use cgroups if Linux containment is required.
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
            errors.append(f"tree termination: {exc}")
        finally:
            if self.job:
                try:
                    self.job.close()
                except OSError as exc:
                    errors.append(f"job close: {exc}")
            if self.process:
                try:
                    if self.process.stdin and not self.process.stdin.closed:
                        self.process.stdin.close()
                    if self.process.poll() is None:
                        self.process.kill()
                    self.process.wait(timeout=10)
                except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
                    errors.append(f"process reap: {exc}")
        return "; ".join(errors)


class ProcessCleanupError(RuntimeError):
    pass


def capture_tree(command, *, timeout, env=None, cwd=None):
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        tree = ProcessTree()
        timed_out = False
        try:
            process = tree.start(command, cwd, out, stderr=err, env=env)
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
        finally:
            cleanup = tree.stop()
        out.seek(0)
        err.seek(0)
        stdout, stderr = out.read(), err.read()
        if cleanup:
            raise ProcessCleanupError(("Command timed out; " if timed_out else "") + cleanup)
        if timed_out:
            raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(command, code, stdout, stderr)
