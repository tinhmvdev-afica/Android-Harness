"""Wait until the Windows supervisor has assigned us to its Job Object."""
import os
import subprocess
import sys

if __name__ == "__main__":
    if os.read(sys.stdin.fileno(), 1) != b"G":
        raise SystemExit(125)
    if sys.argv[1:2] == ["--stdin-file"]:
        with open(sys.argv[2], "rb") as stream:
            raise SystemExit(subprocess.call(sys.argv[3:], stdin=stream))
    if sys.argv[1:2] == ["--stdin-pipe"]:
        raise SystemExit(subprocess.call(sys.argv[2:], stdin=sys.stdin.buffer))
    raise SystemExit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL))
