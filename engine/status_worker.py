"""Bounded reusable NDJSON workers for read-only desktop diagnostics.

Requests are never retried: an uncertain response invalidates the worker. Only
the next explicit check may create a replacement. Modeling tools never use it.
"""
import contextlib
import json
import os
import queue
import subprocess
import sys
import threading


class Worker:
    def __init__(self, command, env=None, cwd=None):
        self.command, self.env, self.cwd = command, env, cwd
        self.process = None
        self.lock = threading.Lock()
        self.sequence = 0

    def _start(self):
        self.process = subprocess.Popen(
            self.command, env=self.env, cwd=self.cwd, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", creationflags=0x08000000 if os.name == "nt" else 0)
        self.messages = queue.Queue()
        process, messages = self.process, self.messages

        def read():
            try:
                for line in process.stdout:
                    messages.put(json.loads(line))
            except (OSError, ValueError):
                pass
            finally:
                messages.put(None)
        threading.Thread(target=read, daemon=True).start()

    def request(self, value, timeout=22):
        with self.lock:
            try:
                if self.process is None or self.process.poll() is not None:
                    self.close()
                    self._start()
                self.sequence += 1
                self.process.stdin.write(json.dumps({"id": self.sequence, "params": value}) + "\n")
                self.process.stdin.flush()
                response = self.messages.get(timeout=timeout)
                if response is None or response.get("id") != self.sequence:
                    raise RuntimeError("狀態檢查程序已中斷。")
                if "error" in response:
                    raise RuntimeError(response["error"])
                return response["result"]
            except queue.Empty:
                self.close()
                raise TimeoutError("狀態檢查逾時；下次檢查將重建程序。") from None
            except Exception:
                self.close()
                raise

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        if process.poll() is None:
            try:
                process.stdin.close()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                if os.name == "nt":
                    subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=0x08000000, timeout=5)
                else:
                    process.kill()
                process.wait(timeout=5)
        for stream in (process.stdin, process.stdout):
            if not stream.closed:
                stream.close()


def serve(handler):
    """One request at a time; stdout is reserved for protocol responses."""
    output = sys.stdout
    for line in sys.stdin:
        request = {}
        try:
            request = json.loads(line)
            with contextlib.redirect_stdout(sys.stderr):
                result = handler(request["params"])
            response = {"id": request["id"], "result": result}
        except Exception as exc:
            response = {"id": request.get("id") if isinstance(request, dict) else None, "error": str(exc)}
        output.write(json.dumps(response, ensure_ascii=True) + "\n")
        output.flush()
