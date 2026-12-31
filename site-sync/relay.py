"""The speed limit: carries an SSH connection no faster than asked.

ssh runs this in place of opening the connection itself (its ProxyCommand),
so everything site-sync sends to the other UNAS or gets from it passes
through here, still encrypted:

    relay.py BYTES_PER_SECOND HOST PORT

Each direction has the whole limit to itself. Standard library only.
"""

import os
import socket
import sys
import threading
import time

BURST = 0.1          # seconds of quiet that may be caught up on afterwards


def chunk(rate):
    """How much to carry at once: small enough to keep the flow even."""
    return max(4096, min(65536, rate // 20))


def carry(read, write, rate, clock=time.monotonic, sleep=time.sleep):
    """Copy until read() has nothing more, at `rate` bytes a second."""
    due = clock()
    while True:
        data = read(chunk(rate))
        if not data:
            return
        write(data)
        now = clock()
        due = max(due, now - BURST) + len(data) / rate
        if due > now:
            sleep(due - now)


def write_all(fd, data):
    while data:
        data = data[os.write(fd, data):]


def main(rate, host, port):
    try:
        s = socket.create_connection((host, port), timeout=20)
    except socket.gaierror:
        sys.exit("Could not resolve the other UNAS's name")
    except OSError as e:
        sys.exit(str(e))
    s.settimeout(None)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def way(read, write):
        # Whichever way ends first ends the connection, and this program.
        try:
            carry(read, write, rate)
        except OSError:
            pass
        os._exit(0)
    threading.Thread(target=way, args=(lambda n: os.read(0, n), s.sendall), daemon=True).start()
    way(s.recv, lambda data: write_all(1, data))


if __name__ == "__main__":
    main(int(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
