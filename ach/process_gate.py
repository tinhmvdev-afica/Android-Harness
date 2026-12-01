"""Wait until the Windows supervisor has assigned us to its Job Object."""
import subprocess
import sys

if __name__ == "__main__":
    if sys.stdin.buffer.read(1) != b"G":
        raise SystemExit(125)
    raise SystemExit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL))
