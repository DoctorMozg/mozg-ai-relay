"""Render the README animations and hero banners from the HTML scenes in this folder.

Usage: python3 assets/brand/render.py [scene ...]   (default: every scene and the hero)
Uses headless Chrome (--remote-debugging-pipe) and ffmpeg; Python 3.12 stdlib only.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import http.server
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from functools import partial
from pathlib import Path

log = logging.getLogger("render")

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
GIF_DIR = REPO / "assets" / "gifs"
HERO_DIR = REPO / "assets" / "hero"
SCENES = ("demo-flow", "roster", "delivery", "hop-budget", "hold-approve")
FPS = 12.5
GIF_SIZE = (1280, 720)
HERO_SIZE = (1280, 440)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


@contextlib.contextmanager
def _serve(directory: Path) -> Iterator[str]:
    handler = partial(_QuietHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def _find_chrome() -> str:
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    raise FileNotFoundError("no Chrome/Chromium binary found on PATH")


class ChromePipe:
    """Minimal CDP driver over --remote-debugging-pipe (fd 3 write, fd 4 read)."""

    def __init__(self, binary: str, profile: Path) -> None:
        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        os.set_inheritable(r_in, True)
        os.set_inheritable(w_out, True)

        # Map r_in -> fd 3 and w_out -> fd 4 in the child via preexec_fn.
        def _bind_fds() -> None:
            if r_in != 3:
                os.dup2(r_in, 3)
            if w_out != 4:
                os.dup2(w_out, 4)

        self._proc = subprocess.Popen(
            [
                binary,
                "--headless=new",
                "--remote-debugging-pipe",
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "about:blank",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(3, 4),
            preexec_fn=_bind_fds,
        )
        os.close(r_in)
        os.close(w_out)
        self._w = w_in
        self._r = r_out
        self._buf = bytearray()
        self._seq = 0
        self._session: str | None = None

    def close(self) -> None:
        try:
            self._proc.terminate()
            self._proc.wait(timeout=5)
        except Exception:
            self._proc.kill()
        for fd in (self._w, self._r):
            with contextlib.suppress(OSError):
                os.close(fd)

    def _send(
        self, method: str, params: dict[str, object] | None = None, *, session: bool = True
    ) -> dict[str, object]:
        self._seq += 1
        msg_id = self._seq
        payload: dict[str, object] = {"id": msg_id, "method": method, "params": params or {}}
        if session and self._session:
            payload["sessionId"] = self._session
        os.write(self._w, json.dumps(payload).encode("utf-8") + b"\0")
        while True:
            nul = self._buf.find(0)
            while nul == -1:
                chunk = os.read(self._r, 65536)
                if not chunk:
                    raise RuntimeError("Chrome pipe closed unexpectedly")
                self._buf.extend(chunk)
                nul = self._buf.find(0)
            raw = bytes(self._buf[:nul])
            del self._buf[: nul + 1]
            msg = json.loads(raw)
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method}: {msg['error']}")
                return msg.get("result", {})

    def attach(self) -> None:
        targets = self._send("Target.getTargets", session=False)["targetInfos"]
        page = next(t for t in targets if t["type"] == "page")  # type: ignore[index]
        res = self._send(
            "Target.attachToTarget",
            {"targetId": page["targetId"], "flatten": True},
            session=False,
        )
        self._session = str(res["sessionId"])
        self._send("Page.enable")
        self._send("Runtime.enable")

    def set_viewport(self, width: int, height: int, scale: float = 1.0) -> None:
        self._send(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": scale, "mobile": False},
        )

    def goto(self, url: str) -> None:
        self._send("Page.navigate", {"url": url})
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if self.eval("window.__ready === true"):
                return
            time.sleep(0.05)
        raise TimeoutError(f"scene did not become ready: {url}")

    def eval(self, expr: str) -> object:
        res = self._send("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return res.get("result", {}).get("value")  # type: ignore[union-attr]

    def screenshot(self, path: Path) -> None:
        res = self._send(
            "Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}
        )
        path.write_bytes(base64.b64decode(str(res["data"])))


def render_gif(chrome: ChromePipe, base_url: str, name: str) -> Path:
    source = HERE / f"{name}.html"
    if not source.is_file():
        raise FileNotFoundError(f"no scene file {source}")
    chrome.set_viewport(*GIF_SIZE, scale=1.0)
    chrome.goto(f"{base_url}/{name}.html?drive=1")
    duration = float(chrome.eval("window.__duration"))  # type: ignore[arg-type]
    frames = round(duration * FPS)
    out = GIF_DIR / f"{name}.gif"
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(frames):
            chrome.eval(f"window.render({i / FPS:.6f})")
            chrome.screenshot(Path(tmp) / f"f{i:04d}.png")
        log.info("scene=%s frames=%d, encoding", name, frames)
        palette = f"{tmp}/palette.png"
        pattern = f"{tmp}/f%04d.png"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-framerate",
                str(FPS),
                "-i",
                pattern,
                "-vf",
                "palettegen=max_colors=48:reserve_transparent=0:stats_mode=full",
                palette,
            ],
            check=True,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-framerate",
                str(FPS),
                "-i",
                pattern,
                "-i",
                palette,
                "-lavfi",
                "paletteuse=dither=none:diff_mode=rectangle",
                "-loop",
                "0",
                str(out),
            ],
            check=True,
        )
    return out


def render_hero(chrome: ChromePipe, base_url: str) -> list[Path]:
    chrome.set_viewport(*HERO_SIZE, scale=2.0)
    HERO_DIR.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    with tempfile.TemporaryDirectory() as tmp:
        for theme in ("paper", "enamel"):
            chrome.goto(f"{base_url}/title.html?drive=1&theme={theme}")
            png = Path(tmp) / f"hero-{theme}.png"
            chrome.screenshot(png)
            out = HERO_DIR / f"mozg-ai-relay-{theme}.webp"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-i",
                    str(png),
                    "-vf",
                    "scale=1440:-1:flags=lanczos",
                    "-c:v",
                    "libwebp",
                    "-quality",
                    "92",
                    str(out),
                ],
                check=True,
            )
            written.append(out)
        # Keep the legacy hero paths updated with the paper hero so existing URLs stay fresh.
        paper = HERO_DIR / "mozg-ai-relay-paper.webp"
        for alias in (HERO_DIR / "mozg-ai-relay.webp", HERO_DIR / "mz-relay.webp"):
            shutil.copyfile(paper, alias)
            written.append(alias)
    return written


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("scenes", nargs="*", help=f"any of {', '.join([*SCENES, 'title'])}")
    scenes = parser.parse_args().scenes or [*SCENES, "title"]
    unknown = sorted(set(scenes) - {*SCENES, "title"})
    if unknown:
        parser.error(f"unknown scene(s) {unknown}; choose from {[*SCENES, 'title']}")
    if shutil.which("ffmpeg") is None:
        log.error("ffmpeg not found on PATH")
        return 1
    binary = _find_chrome()
    with (
        _serve(HERE) as base_url,
        tempfile.TemporaryDirectory(prefix="relay-brand-") as profile,
    ):
        chrome = ChromePipe(binary, Path(profile))
        try:
            chrome.attach()
            for name in scenes:
                outs = (
                    render_hero(chrome, base_url)
                    if name == "title"
                    else [render_gif(chrome, base_url, name)]
                )
                for path in outs:
                    log.info(
                        "wrote %s (%d KiB)", path.relative_to(REPO), path.stat().st_size // 1024
                    )
        finally:
            chrome.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
