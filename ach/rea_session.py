"""One sequential MCP connection per static-analysis stage; retain raw RPC replies."""
from contextlib import contextmanager
import json
import os
import queue
import subprocess
import threading
import time

from .engine import HarnessError
from .process import ProcessTree, WindowsJob


@contextmanager
def rea_session(config, folder):
    folder.mkdir(parents=True, exist_ok=False)
    tree = ProcessTree()
    with (folder / "stderr.log").open("wb") as err:
        try:
            if os.name == "nt":
                tree.job = WindowsJob()
            tree.process = subprocess.Popen([config["node"], config["entry"], "mcp"], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=err, start_new_session=os.name != "nt",
                env=dict(os.environ, JAVA_HOME=config["java"], REA_JADX_MCP_JAR=config["jadx"]))
            if tree.job:
                tree.job.assign(tree.process)
            replies = queue.Queue()
            def read():
                try:
                    for line in tree.process.stdout:
                        replies.put(json.loads(line))
                except (ValueError, OSError) as exc:
                    replies.put(exc)
                finally:
                    replies.put(EOFError("REA MCP closed its output"))
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            counter = 0
            def request(method, params, timeout=600):
                nonlocal counter
                counter += 1
                message = {"jsonrpc": "2.0", "id": counter, "method": method, "params": params}
                tree.process.stdin.write((json.dumps(message) + "\n").encode())
                tree.process.stdin.flush()
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        reply = replies.get(timeout=max(0, deadline-time.monotonic()))
                    except queue.Empty as exc:
                        raise HarnessError("REA MCP response timed out; request not replayed") from exc
                    if isinstance(reply, Exception):
                        raise HarnessError(str(reply)) from reply
                    if reply.get("id") != counter:
                        continue
                    if "error" in reply:
                        raise HarnessError("REA MCP error: " + json.dumps(reply["error"]))
                    return reply["result"]
            request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "android-cloning-harness", "version": "0.1"}}, timeout=60)
            tree.process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            tree.process.stdin.flush()
            yield request
        finally:
            if tree.process and tree.process.stdin and not tree.process.stdin.closed:
                tree.process.stdin.close()
                try:
                    tree.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            cleanup = tree.stop()
            if tree.process and tree.process.stdout:
                tree.process.stdout.close()
            if cleanup:
                raise HarnessError("REA MCP cleanup failed: " + cleanup)
