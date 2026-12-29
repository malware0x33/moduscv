
from __future__ import annotations

import socket
import subprocess
from pathlib import Path


CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]


def locateChrome() -> str:
    from shutil import which

    for p in CHROME_PATHS:
        if Path(p).exists():
            return p
    hit = which("chrome") or which("chrome.exe")
    if hit:
        return hit
    raise FileNotFoundError("chrome.exe not found")


def freePort() -> int:
    """Find an unused loopback TCP port through a temporary socket. Closing the socket releases the port before the caller can use the result."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def launchChrome(start_url: str = "https://www.chess.com/play/", maximize: bool = True) -> subprocess.Popen:
    argv = [locateChrome(), "--profile-directory=Default", "--incognito", "--new-window"]
    if maximize:
        argv.append("--start-maximized")
    argv.append(start_url)
    return subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
