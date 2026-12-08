"""Entry point for the Sheet Music Recognition & Piano Player web app."""
from __future__ import annotations

import socket
import threading
import time
import webbrowser

import uvicorn


def pick_port(preferred: int = 8765) -> int:
    for p in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return preferred


def main():
    port = pick_port(8765)
    url = f"http://127.0.0.1:{port}"

    def open_browser():
        time.sleep(1.2)
        webbrowser.open(url)

    threading.Thread(target=open_browser, daemon=True).start()
    print(f"\n  琴谱识别与钢琴播放软件已启动：{url}")
    print("  关闭此窗口即可退出软件。\n")
    uvicorn.run("app.server:app", host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
