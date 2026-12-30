#!/usr/bin/env python3
"""Host-side MCP `see` caller for the gaze-linked vision run (2026-12-22).

The body (AgentMCP) lives in the QEMU guest, driven by guest_driver.py;
the MCP server + capture service live here on the host. In production
the MCP server queries its own body process for the gaze snapshot
(mcp_server._gaze_snapshot). Here the guest driver POSTs each beat's
fresh `gaze` state to this process (port 18082), and a stand-in body
object answers command("gaze") with it — so the production see() path
(body query -> gaze embedded in see-request.json -> SeeView camera
direction) is exercised exactly, only the body transport differs
(HTTP from the guest instead of the bot's stdin pipe).

Per beat: wait for the label, call MCP see, copy the frame to
view-gaze-<label>.jpg beside this script, record latency/metadata to
gaze-results.json, then ack the guest driver to play the next beat.
"""
import json
import os
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
CAP = os.path.join(HERE, "capture")
os.environ["SEE_CAPTURE_DIR"] = CAP
sys.path.insert(0, os.path.join(HERE, "..", "mcp-server"))
import mcp_server  # noqa: E402

LABELS = ["look-companion", "look-companion2", "face-companion",
          "look-none-east", "face-south-none"]

state = {"gaze_by_label": {}, "acked": set()}
lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if urlparse(self.path).path != "/gaze":
            self.send_response(404); self.end_headers(); return
        n = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(n) or b"{}")
        with lock:
            state["gaze_by_label"][payload["label"]] = payload["gaze"]
        print(f"gaze received: {payload['label']} "
              f"facing={payload['gaze'].get('facingDeg')}", flush=True)
        self.send_response(200); self.end_headers()
        self.wfile.write(b"ok")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/ack":
            label = parse_qs(u.query).get("label", [""])[0]
            with lock:
                done = label in state["acked"]
            self.send_response(200 if done else 404); self.end_headers()
            self.wfile.write(b"ok" if done else b"wait")
            return
        self.send_response(404); self.end_headers()


class GuestBody:
    """Stand-in for BotBody: answers `gaze` with the guest-posted state
    for the beat currently being shot."""

    def __init__(self):
        self.current_label = None

    def command(self, line, timeout=20):
        if line.strip() == "gaze":
            with lock:
                gaze = state["gaze_by_label"].get(self.current_label)
            if gaze is not None:
                return dict(gaze)
            return {"ok": False, "error": "no gaze posted for beat"}
        return {"ok": False, "error": f"guest body stub: {line}"}


httpd = ThreadingHTTPServer(("0.0.0.0", 18082), Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
print("gaze receiver on 18082", flush=True)

body = GuestBody()
srv = mcp_server.McpServer.__new__(mcp_server.McpServer)
srv.body = body
results = []

# Wait for the capture service (first auto frame), up to 8 minutes:
# Unity import/compile + connect under llvmpipe is slow.
deadline = time.time() + 480
while time.time() < deadline:
    if os.path.isdir(CAP) and any(
            n.startswith("view-auto-") for n in os.listdir(CAP)):
        print("capture service up", flush=True)
        break
    time.sleep(2)
else:
    print("capture service never came up", flush=True)
    sys.exit(1)

for i, label in enumerate(LABELS):
    deadline = time.time() + 600
    while time.time() < deadline:
        with lock:
            ready = label in state["gaze_by_label"]
        if ready:
            break
        time.sleep(1)
    else:
        print(f"beat {label} never arrived", flush=True)
        results.append({"label": label, "error": "beat never arrived"})
        break
    body.current_label = label
    t0 = time.monotonic()
    resp = srv.handle({"jsonrpc": "2.0", "id": i + 1, "method": "tools/call",
                       "params": {"name": "see",
                                  "arguments": {"timeout_seconds": 60}}})
    wall = round(time.monotonic() - t0, 3)
    content = resp["result"]["content"]
    meta = json.loads(content[0]["text"])
    has_image = len(content) > 1 and content[1].get("type") == "image"
    saved = None
    if meta.get("ok"):
        src = os.path.join(CAP, f"view-{meta['seq']}.jpg")
        saved = os.path.join(HERE, f"view-gaze-{label}.jpg")
        shutil.copyfile(src, saved)
    entry = {"label": label, "wall_secs": wall, "has_image": has_image,
             "saved": os.path.basename(saved) if saved else None,
             "meta": meta}
    results.append(entry)
    print(json.dumps(entry, ensure_ascii=False), flush=True)
    with lock:
        state["acked"].add(label)

# Keep the ack endpoint alive briefly: the guest polls every 2s and
# would otherwise wait out its ack timeout after the final beat.
time.sleep(15)
with open(os.path.join(HERE, "gaze-results.json"), "w") as f:
    json.dump(results, f, ensure_ascii=False, indent=2)
print("done", flush=True)
