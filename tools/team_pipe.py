"""Transport one authorized stdio session to its private controller socket."""

import os
import selectors
import socket
import sys


def main() -> None:
    with (
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as partner,
        selectors.DefaultSelector() as sel,
    ):
        partner.connect(sys.argv[1])
        _ = sel.register(0, selectors.EVENT_READ)
        _ = sel.register(partner, selectors.EVENT_READ)
        while True:
            for key, _events in sel.select():
                if key.fd == 0:
                    data = os.read(0, 65536)
                    if not data:
                        return
                    partner.sendall(data)
                else:
                    data = partner.recv(65536)
                    if not data:
                        return
                    _ = sys.stdout.buffer.write(data)
                    _ = sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
