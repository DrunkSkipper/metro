"""metro's own API client's failure paths in a real metro process — the one-shot against a local endpoint that
misbehaves on purpose. No network beyond the container's loopback, no key.

    UV_NO_SYNC=1 PYTHONPATH=src uv run python notes/tools/client_failover.py

Three runs of `metro --provider local "…"`, each against the server below:
  A. the first stream dies after `message_start`, before any text — nothing shown: the client retries, the
     second stream answers, the one-shot prints the answer;
  B. a stream dies after its text began — text already on screen is never duplicated: no retry, the partial
     text kept, the turn ends as `StreamInterrupted`;
  C. a response ends at `max_tokens` — a cut step: its text kept, the turn over.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
STATE = {"scenario": "A", "hits": 0}


def frame(name: str, data: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()


START = {
    "type": "message_start",
    "message": {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "local",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
    },
}


def events(stop: str, text: str) -> list[bytes]:
    return [
        frame("message_start", START),
        frame("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        frame("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
        frame("content_block_stop", {"type": "content_block_stop", "index": 0}),
        frame("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 5}}),
        frame("message_stop", {"type": "message_stop"}),
    ]


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_: object) -> None:
        pass

    def do_POST(self) -> None:
        size = int(self.headers.get("Content-Length") or 0)
        if size:
            self.rfile.read(size)
        STATE["hits"] += 1
        hit, scenario = STATE["hits"], STATE["scenario"]
        if scenario == "A" and hit == 1:
            frames = events("end_turn", "")[:1]  # the message starts, then the connection dies: nothing was shown
        elif scenario == "B":
            frames = events("end_turn", "The first words of an answer")[:3]  # the text began, then the stream dies
        elif scenario == "C":
            frames = events("max_tokens", "A cut step keeps its te")
        else:
            frames = events("end_turn", f"answered whole (request {hit})")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for f in frames:
                self.wfile.write(f"{len(f):x}\r\n".encode() + f + b"\r\n")
            self.wfile.flush()
            if len(frames) == 6:
                self.wfile.write(b"0\r\n\r\n")  # the body's end
                self.wfile.flush()
        except OSError:
            pass
        self.close_connection = True  # a short body is left unterminated on purpose: the peer closed mid-stream


def run(label: str, scenario: str, toml: Path, *extra: str) -> None:
    STATE.update(scenario=scenario, hits=0)
    home = Path(tempfile.mkdtemp(prefix="metro-md-"))
    env = {**os.environ, "METRO_DIR": str(home), "LOCAL_KEY": "local-key", "PYTHONPATH": str(REPO / "src"), "NO_COLOR": "1"}
    argv = [sys.executable, "-m", "metro", "--config", str(toml), "--provider", "local", "--no-mcp", "--no-hooks", "--no-status", *extra, "Say it in one short sentence."]
    t0 = time.monotonic()
    try:
        p = subprocess.run(argv, cwd=REPO, env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        code, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        code, out, err = "timeout", "", ""
    print(f"=== {label}: exit {code} in {time.monotonic() - t0:.1f} s · {STATE['hits']} request(s) reached the endpoint")
    print("   stdout:", " ⏎ ".join(ln.strip() for ln in out.splitlines() if ln.strip())[-600:])
    print("   stderr:", " ⏎ ".join(ln.strip() for ln in err.splitlines() if ln.strip())[-500:])
    shutil.rmtree(home, ignore_errors=True)


def main() -> None:
    if not (REPO / "src/metro/__main__.py").is_file():
        sys.exit("metro has no __main__.py: run the one-shot another way")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    work = Path(tempfile.mkdtemp(prefix="metro-failover-", dir="/tmp"))
    toml = work / "config.toml"
    toml.write_text(
        'provider = "local"\n\n[providers.local]\n'
        f'base_url = "http://127.0.0.1:{server.server_address[1]}"\n'
        'key_env = "LOCAL_KEY"\nmodel = "local-model"\ncache_control = false\n'
    )
    try:
        run("A · a stream dies before any text: retried", "A", toml)
        run("B · a stream dies after its text began", "B", toml)
        run("C · a step cut at max_tokens", "C", toml)
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
