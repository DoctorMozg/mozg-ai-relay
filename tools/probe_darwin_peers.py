"""Exercise Darwin Unix stream peer credentials on the native probe runners."""

from __future__ import annotations

import ctypes
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

SOL_LOCAL = 0
LOCAL_PEERPID = 2


def check_peer(listener: socket.socket, command: list[str], uid: int) -> None:
    getpeereid = ctypes.CDLL(None, use_errno=True).getpeereid
    getpeereid.argtypes = [
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    getpeereid.restype = ctypes.c_int
    with subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE) as client:
        try:
            connection, _ = listener.accept()
            with connection:
                peer_uid = ctypes.c_uint32()
                peer_gid = ctypes.c_uint32()
                if getpeereid(connection.fileno(), ctypes.byref(peer_uid), ctypes.byref(peer_gid)):
                    error = ctypes.get_errno()
                    raise OSError(error, os.strerror(error))
                peer_pid = connection.getsockopt(SOL_LOCAL, LOCAL_PEERPID)
                if peer_uid.value != uid or peer_pid <= 0:
                    raise RuntimeError(
                        f"Expected uid {uid}, got uid {peer_uid.value}, pid {peer_pid}"
                    )
                if uid == os.getuid() and peer_pid != client.pid:
                    raise RuntimeError(f"Expected client pid {client.pid}, got {peer_pid}")
                print(f"Verified peer uid {peer_uid.value}, pid {peer_pid}", flush=True)
        finally:
            try:
                _, stderr = client.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                client.kill()
                raise
            if client.returncode:
                print(stderr.decode(errors="replace"), file=sys.stderr)


def main() -> None:
    if sys.platform != "darwin":
        sys.exit("Darwin peer probe requires macOS")

    with tempfile.TemporaryDirectory(prefix="mz-peer-", dir="/tmp") as directory:
        address = Path(directory) / "probe.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.settimeout(5)
            listener.bind(str(address))
            listener.listen()
            command = ["/usr/bin/nc", "-U", "-w", "3", str(address)]
            check_peer(listener, command, os.getuid())

            # Let the second user reach only this disposable socket so the peer check is exercised.
            Path(directory).chmod(0o755)
            address.chmod(0o666)
            uid = int(subprocess.check_output(["/usr/bin/id", "-u", "nobody"], timeout=5))
            check_peer(listener, ["/usr/bin/sudo", "-n", "-u", "nobody", *command], uid)


if __name__ == "__main__":
    main()
