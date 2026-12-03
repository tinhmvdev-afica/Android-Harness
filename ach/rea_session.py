"""One sequential MCP connection per static-analysis stage; retain raw RPC replies."""
from contextlib import contextmanager
import json
import os
import queue
import subprocess
import threading
import time

from .engine import HarnessError
from .process import ProcessTree


@contextmanager
def rea_session(config, folder):
    with json_session([config["node"], config["entry"], "mcp"], folder,
                      dict(os.environ, JAVA_HOME=config["java"], REA_JADX_MCP_JAR=config["jadx"])) as request:
        yield request


@contextmanager
def json_session(command, folder, env=None):
    """Own a local JSON-RPC process, including deadlines, shutdown and its stderr."""
    folder.mkdir(parents=True, exist_ok=False)
    tree = ProcessTree()
    with (folder / "stderr.log").open("wb") as err:
        try:
            tree.start(command, None, subprocess.PIPE, stderr=err, interactive=True, env=env)
            replies = queue.Queue()
            def read():
                try:
                    for line in tree.process.stdout:
                        if not line.strip():
                            continue
                        try:
                            replies.put(json.loads(line))
                        except ValueError:
                            with (folder / "stdout-noise.log").open("ab") as noise:
                                noise.write(line)
                except OSError as exc:
                    replies.put(exc)
                finally:
                    replies.put(EOFError("REA MCP closed its output"))
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            counter = 0
            transport_failure = None
            def request(method, params, timeout=600):
                nonlocal counter, transport_failure
                if transport_failure:
                    raise HarnessError("REA MCP unavailable after transport failure; request not sent: " + transport_failure)
                counter += 1
                message = {"jsonrpc": "2.0", "id": counter, "method": method, "params": params}
                try:
                    tree.process.stdin.write((json.dumps(message) + "\n").encode())
                    tree.process.stdin.flush()
                except OSError as exc:
                    transport_failure = str(exc)
                    raise HarnessError("REA MCP transport failed: " + str(exc)) from exc
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise queue.Empty
                        reply = replies.get(timeout=remaining)
                    except queue.Empty as exc:
                        transport_failure = "REA MCP response timed out; request not replayed"
                        raise HarnessError(transport_failure) from exc
                    if isinstance(reply, Exception):
                        transport_failure = str(reply)
                        raise HarnessError("REA MCP transport failed: " + str(reply)) from reply
                    if not isinstance(reply, dict):
                        transport_failure = "Malformed REA MCP response"
                        raise HarnessError(transport_failure)
                    if reply.get("id") != counter:
                        continue
                    if "error" in reply:
                        raise HarnessError("REA MCP error: " + json.dumps(reply["error"]))
                    if "result" not in reply:
                        transport_failure = "REA MCP response has no result"
                        raise HarnessError(transport_failure)
                    return reply["result"]
            request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "android-cloning-harness", "version": "0.1"}}, timeout=60)
            tree.process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            tree.process.stdin.flush()
            yield request
        finally:
            if tree.process and tree.process.stdin and not tree.process.stdin.closed:
                try:
                    tree.process.stdin.close()
                except OSError:
                    pass
                try:
                    tree.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            cleanup = tree.stop()
            if tree.process and tree.process.stdout:
                tree.process.stdout.close()
            if cleanup:
                raise HarnessError("REA MCP cleanup failed: " + cleanup)
