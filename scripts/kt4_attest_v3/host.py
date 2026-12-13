import select
import socket

def pipe(client: socket.socket, upstream: socket.socket, deadline: float) -> str | None:
    import time

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError("timeout")
        return left

    peers = {client: upstream, upstream: client}
    pending: dict[socket.socket, bytes] = {}
    total = 0
    for stream in peers:
        stream.setblocking(False)
    # The caller owns and closes both sockets on every exit.
    while peers:
        reading = [src for src, dest in peers.items() if dest not in pending]
        readable, writable, _ = select.select(reading, list(pending), [], remaining())
        remaining()
        for dest in writable:
            remaining()
            try:
                sent = dest.send(pending[dest])
            except BlockingIOError:
                continue
            except BrokenPipeError:
                # A fully closed UDS cannot receive late TLS records. Only
                # after client EOF and all client bytes have been forwarded.
                # once() must still verify process exit, stdout and result.
                if dest is client and client not in peers:
                    remaining()
                    return "client_closed"
                raise
            if not sent:
                raise ConnectionError
            pending[dest] = pending[dest][sent:]
            if not pending[dest]:
                del pending[dest]
        for src in readable:
            remaining()
            dest = peers[src]
            try:
                chunk = src.recv(min(16384, 262145 - total))
            except BlockingIOError:
                continue
            if not chunk:
                # A source is readable only after its last buffer was flushed.
                dest.shutdown(socket.SHUT_WR)
                del peers[src]
                continue
            total += len(chunk)
            if total > 262144:
                raise RuntimeError("wire_limit")
            pending[dest] = chunk
    remaining()
    return None
