"""Measure how fast THIS VPS can upload to Gofile, and find a good UPLOAD_PARALLEL value.

Usage (on the VPS):   python3 speedtest.py [size_mb_per_connection]
It uploads random data with 1, 2, 4, 8, 16 and 32 connections at the same time and prints the total MB/s
for each. Pick the smallest UPLOAD_PARALLEL after which the speed stops growing.
The test files are guest uploads on Gofile (no token used) and expire by themselves.
"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import backup


def one(path: Path, sent: list, idx: int) -> None:
    n = path.stat().st_size
    try:
        backup.upload_file(path, None, None, lambda f: sent.__setitem__(idx, n * f))
        sent[idx] = n
    except Exception as e:
        print(f"   upload failed: {str(e)[:100]}")


def main() -> None:
    mb = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 64
    with tempfile.TemporaryDirectory(prefix="speedtest-") as tmp:
        src = Path(tmp) / "test.bin"
        src.write_bytes(os.urandom(mb * 2**20))
        print(f"Testing with {mb} MB per connection (random data)...\n")
        for conns in (1, 2, 4, 8, 16, 32):
            sent = [0.0] * conns
            started = time.time()
            threads = [threading.Thread(target=one, args=(src, sent, i)) for i in range(conns)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            took = max(0.001, time.time() - started)
            total = sum(sent) / 2**20
            print(f"{conns:>2} connection(s): {total / took:7.1f} MB/s total  ({total:.0f} MB in {took:.1f}s)")


if __name__ == "__main__":
    main()
