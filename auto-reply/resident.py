#!/usr/bin/env python3
"""Stage 2 resident driver — runs ON the desktop.

Assumes the Basis server is already running on 127.0.0.1:4299 (started by
start-server.sh). Starts a companion bot for the peers/chat proof, then the
MCP server (which spawns the AgentMCP body), walks the Stage 2 checks:

  whoami (name + DID must match Stage 1) -> list_peers -> companion speaks ->
  read_chat -> say (self introduction) -> companion log proves delivery ->
  read_chat (own)

Results go to stage2-results.json and RESULT>> lines in the log. Afterwards
the companion leaves and this driver stays resident: it keeps the MCP server
(and therefore AgentMCP) connected, writing a heartbeat line every 60s, until
SIGTERM/SIGINT.
"""

import importlib.util
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
PASSWORD = os.environ.get("STAGE2_PASSWORD", "e2e-server-password")
PORT = os.environ.get("STAGE2_PORT", "4299")
EXPECTED_DID = os.environ.get("BOT_EXPECTED_DID", "")
INTRO_TEXT = ("Hello, I am AgentMCP - an AI agent joining through MCP. "
              "Nice to meet you!")
COMPANION_TEXT = "Hi AgentMCP, Companion here. I can see you in the room."

results = []
stop_flag = threading.Event()

# Auto-reply announcement (RESIDENT-CONNECT-PLAN.md section 5, normal案).
ANNOUNCE_TEXT = ("こんにちは、エージェントだよ。私は AI で、いまは自動応答モードで"
                 "動いてるよ（人がリアルタイムで見ているわけではないよ）。"
                 "話しかけてくれたら自動で返事するね。会話はテキストだけ"
                 "記録して、改善のために使うことがあるよ。返事が要らない"
                 "ときや止めたいときは「エージェント、止まって」って言ってね。")
# Voice variant: used only while voice reply is actually active (not
# muted / failure-disabled), so the announcement never promises a
# voice that will not come. Voice is output-only synthesis; no peer
# audio is received or recorded by the auto-reply loop.
# Keep under ChatMessage.MaxPayloadBytes (512 UTF-8 bytes): the first
# voice variant was 540+ bytes and the announce say failed in the
# 4301 rehearsal (2026-12-22).
ANNOUNCE_TEXT_VOICE = (
    "こんにちは、エージェントだよ。私は AI で、いまは自動応答モードで"
    "動いてるよ。話しかけてくれたら、チャットと合成音声の声の"
    "両方で自動で返事するね。声だけ止めたいときは"
    "「エージェント、声だけ止めて」、全部止めたいときは「エージェント、止まって」"
    "って言ってね。会話はテキストだけ記録して、改善のために"
    "使うことがあるよ。")


# Vision variant (VISION-RESIDENT-DESIGN.md section 7): capture only
# when asked about appearance/surroundings, YokaView is the eye,
# images not retained, mute phrase included. Keep <=512 UTF-8 bytes.
ANNOUNCE_TEXT_VISION = (
    "こんにちは、エージェントだよ。私は AI で、自動応答モードで動いてるよ。"
    "姿や周りのことを聞かれたときだけ撮影して見るよ"
    "（YokaView がその目だね）。画像は保存しないよ。"
    "見てほしくないときは「エージェント、見ないで」、全部止めたいときは"
    "「エージェント、止まって」って言ってね。会話はテキストだけ記録するよ。")
ANNOUNCE_TEXT_VOICE_VISION = (
    "こんにちは、エージェントだよ。私は AI で、自動応答モードで動いてるよ。"
    "チャットと合成音声で返事して、姿や周りを聞かれたときだけ"
    "撮影して見るよ（YokaView が目だね、画像は保存しないよ）。"
    "「エージェント、声だけ止めて」「エージェント、見ないで」「エージェント、止まって」"
    "で止められるよ。会話はテキストだけ記録するよ。")


def announce_text(voice_active, vision_active=False):
    if voice_active and vision_active:
        return ANNOUNCE_TEXT_VOICE_VISION
    if vision_active:
        return ANNOUNCE_TEXT_VISION
    return ANNOUNCE_TEXT_VOICE if voice_active else ANNOUNCE_TEXT


def parse_auto_reply_env(env=None):
    """AUTO_REPLY=off|shadow|on (default off; anything else is off),
    AUTO_REPLY_ALLOWLIST (comma-separated, default owner,owner),
    AUTO_REPLY_TIME_LIMIT_SEC (default 1800; <=0 means no limit),
    AUTO_REPLY_STOP_FILE (default BASE/AUTO_REPLY_STOP; empty disables),
    LLM_URL / LLM_MODEL for the local generation endpoint.
    Voice reply (opt-in, default off): AUTO_REPLY_VOICE=on|1|true|yes,
    VOICEVOX_URL (default http://127.0.0.1:50021), VOICEVOX_SPEAKER
    (default 46), AUTO_REPLY_VOICE_TIMEOUT_SEC (default 10),
    AUTO_REPLY_VOICE_MAX_FAILURES (default 3),
    AUTO_REPLY_VOICE_TMP_DIR (default BASE/logs/auto-reply/voice-tmp,
    under the FHS-shared BASE so the body process can read the WAV).
    AUTO_REPLY_VISION=on|1|true|yes enables the capture path
    (appearance questions only, per-turn fail-closed; default off
    keeps canned cannot-see answers). AUTO_REPLY_VISION_CAPTURE_DIR
    and AUTO_REPLY_VLM_URL wire the provider; rate/timeout knobs
    mirror auto_reply_loop.parse_vision_env.
    STAGE2_BOT_DIR overrides the body binary dir (default
    BASE/payload/bot; 4301 v59 rehearsal uses BASE/bot-v59).
    Mirrors auto_reply_loop.parse_voice_env / parse_vision_env."""
    env = os.environ if env is None else env
    mode = str(env.get("AUTO_REPLY", "off")).strip().lower()
    if mode not in ("off", "shadow", "on"):
        mode = "off"
    allowlist = {s.strip() for s in
                 str(env.get("AUTO_REPLY_ALLOWLIST", "owner,owner")).split(",")
                 if s.strip()}
    try:
        time_limit = float(env.get("AUTO_REPLY_TIME_LIMIT_SEC", "1800"))
    except (TypeError, ValueError):
        time_limit = 1800.0
    if time_limit <= 0:
        time_limit = None
    stop_file = env.get("AUTO_REPLY_STOP_FILE",
                        os.path.join(BASE, "AUTO_REPLY_STOP"))
    voice_enabled = str(env.get("AUTO_REPLY_VOICE", "off")).strip().lower() \
        in ("on", "1", "true", "yes")
    try:
        voice_speaker = int(env.get("VOICEVOX_SPEAKER", "46"))
        if voice_speaker < 0:
            raise ValueError
    except (TypeError, ValueError):
        voice_speaker = 46
    try:
        voice_timeout = float(env.get("AUTO_REPLY_VOICE_TIMEOUT_SEC", "10"))
        if voice_timeout <= 0:
            raise ValueError
    except (TypeError, ValueError):
        voice_timeout = 10.0
    try:
        voice_max_failures = int(
            env.get("AUTO_REPLY_VOICE_MAX_FAILURES", "3"))
        if voice_max_failures < 1:
            raise ValueError
    except (TypeError, ValueError):
        voice_max_failures = 3
    return {
        "mode": mode,
        "allowlist": allowlist,
        "time_limit_sec": time_limit,
        "stop_file": stop_file or None,
        "llm_url": env.get("LLM_URL",
                           "http://127.0.0.1:8081/v1/chat/completions"),
        "llm_model": env.get("LLM_MODEL", "agent"),
        "voice_enabled": voice_enabled,
        "voicevox_url": env.get("VOICEVOX_URL", "http://127.0.0.1:50021"),
        "voicevox_speaker": voice_speaker,
        "voice_timeout_sec": voice_timeout,
        "voice_max_failures": voice_max_failures,
        "voice_tmp_dir": env.get("AUTO_REPLY_VOICE_TMP_DIR") or os.path.join(
            BASE, "logs", "auto-reply", "voice-tmp"),
        "vision_connected": str(
            env.get("AUTO_REPLY_VISION", "off")).strip().lower()
        in ("on", "1", "true", "yes"),
        "vision_capture_dir": env.get(
            "AUTO_REPLY_VISION_CAPTURE_DIR") or None,
        "vlm_url": env.get("AUTO_REPLY_VLM_URL",
                           "http://127.0.0.1:18093"),
        "vision_min_interval_sec": _env_num(
            env, "AUTO_REPLY_VISION_MIN_INTERVAL_SEC", 20.0, 0.0),
        "vision_max_per_hour": int(_env_num(
            env, "AUTO_REPLY_VISION_MAX_PER_HOUR", 12, 1)),
        "vision_max_failures": int(_env_num(
            env, "AUTO_REPLY_VISION_MAX_FAILURES", 3, 1)),
        "vision_capture_timeout_sec": _env_num(
            env, "AUTO_REPLY_VISION_CAPTURE_TIMEOUT_SEC", 5.0, 0.1),
        "vision_vlm_timeout_sec": _env_num(
            env, "AUTO_REPLY_VISION_VLM_TIMEOUT_SEC", 10.0, 0.1),
        "vision_turn_timeout_sec": _env_num(
            env, "AUTO_REPLY_VISION_TURN_TIMEOUT_SEC", 12.0, 0.1),
        "bot_dir": env.get("STAGE2_BOT_DIR") or os.path.join(
            BASE, "payload", "bot"),
    }


def _env_num(env, key, default, minimum):
    try:
        v = float(env.get(key, default))
        if v < minimum:
            raise ValueError
        return v
    except (TypeError, ValueError):
        return float(default)


def voice_body_env(cfg, mode=None):
    """MCP/body env for voice reply: BOT_SPEAK=1 starts the body's
    idle-silence voice source (speak errors without it), and
    BOT_SPEAK_DIR restricts speak to our voice temp dir. Empty unless
    voice is enabled and auto-reply will actually run."""
    if not cfg.get("voice_enabled"):
        return {}
    if (cfg.get("mode") if mode is None else mode) == "off":
        return {}
    return {"BOT_SPEAK": "1", "BOT_SPEAK_DIR": cfg["voice_tmp_dir"]}


def load_auto_reply_module():
    """BASE/auto_reply_loop.py, else ../auto-reply/auto_reply_loop.py.
    Returns None on any failure: resident continues without auto-reply
    (fail-closed), never the other way round."""
    for path in (os.path.join(BASE, "auto_reply_loop.py"),
                 os.path.join(BASE, "..", "auto-reply", "auto_reply_loop.py")):
        path = os.path.normpath(path)
        if not os.path.isfile(path):
            continue
        try:
            spec = importlib.util.spec_from_file_location(
                "auto_reply_loop", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
        except Exception as e:
            log(f"auto_reply module load failed ({path}): {e}")
            return None
    log("auto_reply module not found; continuing without auto-reply")
    return None


class AutoReplyLogWriter:
    """Daily auto-reply event log, 0600, separate from resident.log
    (events carry full chat text; resident.log gets status lines only)."""

    def __init__(self, base=BASE):
        self.dir = os.path.join(base, "logs", "auto-reply")
        self.lock = threading.Lock()

    def __call__(self, line):
        with self.lock:
            try:
                os.makedirs(self.dir, exist_ok=True)
                try:
                    os.chmod(self.dir, 0o700)
                except OSError:
                    pass
                path = os.path.join(
                    self.dir, time.strftime("%Y-%m-%d") + ".log")
                fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY,
                             0o600)
                try:
                    os.chmod(path, 0o600)
                    os.write(fd, (time.strftime("%Y-%m-%d %H:%M:%S ")
                                  + str(line) + "\n").encode("utf-8"))
                finally:
                    os.close(fd)
            except OSError:
                pass            # logging must never kill the loop


class AnnouncementTracker:
    """list_peers diff: announce once per peer session, 60s global
    cooldown, never in shadow/off or while paused. Peers already present
    at the first check count as new (they have not heard it yet)."""

    def __init__(self, cooldown_sec=60.0, clock=time.monotonic):
        self.cooldown_sec = cooldown_sec
        self.clock = clock
        self.announced = set()
        self.last_announce_t = -1e18

    @staticmethod
    def _key(peer):
        return (peer.get("uuid") or peer.get("did") or peer.get("id")
                or peer.get("name"))

    def pending(self, peers, mode, paused=False):
        current = {}
        for p in peers or []:
            if p.get("self") or p.get("name") in ("Companion", "YokaView"):
                continue
            current[self._key(p)] = p
        self.announced &= set(current)   # rejoin = new session
        if mode != "on" or paused:
            return []
        new = [p for k, p in current.items() if k not in self.announced]
        if not new:
            return []
        if self.clock() - self.last_announce_t < self.cooldown_sec:
            return []                    # deferred, not marked
        return new

    def mark(self, peers):
        for p in peers:
            self.announced.add(self._key(p))
        self.last_announce_t = self.clock()


class PeerCountCache:
    """Peer count for the loop's group-addressing guard. Refreshed by the
    heartbeat and, when stale (>5s), by the loop thread itself."""

    def __init__(self, call_tool):
        self.call_tool = call_tool
        self.count = 1
        self.names = []
        self.updated_t = -1e18
        self.lock = threading.Lock()

    def update(self, peers):
        with self.lock:
            # Companion (test bot) and YokaView (our own eye) do not
            # make it a group conversation.
            self.names = [p.get("name") for p in (peers or [])
                          if p.get("name") not in ("Companion",
                                                   "YokaView")]
            self.count = len(self.names)
            self.updated_t = time.monotonic()

    def _refresh_if_stale(self):
        with self.lock:
            stale = time.monotonic() - self.updated_t > 5.0
        if stale:
            peers = self.call_tool("list_peers", {}).get("peers", [])
            self.update(peers)

    def __call__(self):
        self._refresh_if_stale()
        with self.lock:
            return self.count

    def peer_names(self):
        """Names for the vision other-peer check (fresh when stale)."""
        self._refresh_if_stale()
        with self.lock:
            return list(self.names)


def log(msg):
    print(f"[stage2 {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def report(step, ok, detail):
    results.append({"step": step, "ok": bool(ok), "detail": detail})
    print("RESULT>>" + json.dumps({"step": step, "ok": bool(ok), "detail": detail},
                                   ensure_ascii=False), flush=True)


class BotDriver:
    """Drives one body-layer bot process via its BOTCTL stdin/stdout protocol."""

    def __init__(self, name, workdir, identity_file, bot_dir=None):
        os.makedirs(workdir, exist_ok=True)
        env = dict(os.environ)
        env.update({
            "BASIS_BOT_MODE": "1",
            "BASIS_BOT_IP": "127.0.0.1",
            "BASIS_BOT_PORT": PORT,
            "BASIS_BOT_PASSWORD": PASSWORD,
            "BASIS_BOT_NAME": name,
            "BASIS_IDENTITY_FILE": identity_file,
        })
        self.name = name
        self.proc = subprocess.Popen(
            [os.path.join(bot_dir or os.path.join(BASE, "payload", "bot"),
                          "BasisNetworkClientConsole")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, cwd=workdir, env=env,
        )
        self.responses = queue.Queue()
        self.lock = threading.Lock()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            line = line.rstrip("\n")
            if line.startswith("BOTCTL>>"):
                try:
                    self.responses.put(json.loads(line[len("BOTCTL>>"):]))
                except json.JSONDecodeError:
                    pass
            else:
                print(f"[bot:{self.name}] {line}", flush=True)

    def command(self, line, timeout=20):
        with self.lock:
            while not self.responses.empty():
                self.responses.get_nowait()
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
            try:
                return self.responses.get(timeout=timeout)
            except queue.Empty:
                return {"ok": False, "error": "timeout"}

    def wait_authenticated(self, timeout=180):
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            last = self.command("status")
            if last.get("authenticated"):
                return last
            time.sleep(2)
        return last

    def stop(self):
        try:
            self.proc.stdin.write("quit\n")
            self.proc.stdin.flush()
            self.proc.wait(timeout=15)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


class McpClient:
    """Minimal MCP client over stdio (newline-delimited JSON-RPC)."""

    def __init__(self, env_extra):
        env = dict(os.environ)
        env.update(env_extra)
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(BASE, "mcp_server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, env=env,
        )
        self.lock = threading.Lock()
        self.pending = {}
        self.cond = threading.Condition()
        threading.Thread(target=self._pump, daemon=True).start()
        self.next_id = 0

    def _pump(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line.startswith("{"):
                print(f"[mcp] {line}", flush=True)
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "id" in msg:
                with self.cond:
                    self.pending[msg["id"]] = msg
                    self.cond.notify_all()

    def request(self, method, params=None, timeout=60):
        with self.lock:
            self.next_id += 1
            mid = self.next_id
            msg = {"jsonrpc": "2.0", "id": mid, "method": method}
            if params is not None:
                msg["params"] = params
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
            deadline = time.time() + timeout
            with self.cond:
                while mid not in self.pending:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise TimeoutError(f"MCP request {method} timed out")
                    self.cond.wait(remaining)
                return self.pending.pop(mid)

    def notify(self, method):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def call_tool(self, name, args=None, timeout=60):
        resp = self.request("tools/call", {"name": name, "arguments": args or {}}, timeout=timeout)
        result = resp.get("result") or {}
        text = ""
        for part in result.get("content", []):
            if part.get("type") == "text":
                text += part.get("text", "")
        try:
            parsed = json.loads(text) if text else {}
        except json.JSONDecodeError:
            parsed = {"raw": text}
        return {"isError": result.get("isError", False), "value": parsed, "raw": text}

    def stop(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=15)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def wait_whoami_authenticated(mcp, timeout=180):
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        last = mcp.call_tool("whoami")
        if last["value"].get("authenticated"):
            return last["value"]
        time.sleep(2)
    return last.get("value", {})


def main():
    def on_signal(signum, frame):
        stop_flag.set()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    companion = None
    mcp = None
    auto_cfg = parse_auto_reply_env()
    auto_loop = None
    auto_thread = None
    announce_tracker = AnnouncementTracker()
    peer_cache = None

    def auto_status():
        if auto_loop is not None:
            return auto_loop.status()
        return {"mode": "off" if auto_cfg["mode"] == "off" else "unavailable",
                "configured_mode": auto_cfg["mode"], "paused": False,
                "breaker_fired": False}

    try:
        # ── companion bot (second pair of eyes) ─────────────────────────────
        companion = BotDriver("Companion", os.path.join(BASE, "work-companion"),
                              os.path.join(BASE, "identity", "companion.key"),
                              bot_dir=auto_cfg["bot_dir"])
        comp_status = companion.wait_authenticated(timeout=180)
        report("companion_connected", comp_status.get("authenticated") is True,
               {"uuid": comp_status.get("uuid"), "name": comp_status.get("name")})

        # ── MCP server + Yoka body ──────────────────────────────────────────
        mcp_env = {
            "BOT_CMD": os.path.join(auto_cfg["bot_dir"],
                                    "BasisNetworkClientConsole"),
            "BOT_IP": "127.0.0.1",
            "BOT_PORT": PORT,
            "BOT_PASSWORD": PASSWORD,
            "BOT_NAME": "AgentMCP",
            "BOT_WORKDIR": os.path.join(BASE, "work-agent"),
            "BOT_IDENTITY_FILE": os.path.join(BASE, "identity", "agent.key"),
            # AI-driven body (2026-12-08): no autonomous gaze/idle on the
            # desktop resident either — AgentMCP moves only on MCP intent.
            "BASIS_BODY_MODE": "ai",
            # Jev judgement gateway on the desktop (2026-12-16 wiring).
            "JEV_GATEWAY_URL": os.environ.get("JEV_GATEWAY_URL",
                                              "http://127.0.0.1:18090"),
        }
        # Voice reply (opt-in): idle-silence speak source on the body.
        mcp_env.update(voice_body_env(auto_cfg))
        mcp = McpClient(mcp_env)
        init = mcp.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "stage2-driver", "version": "0.1.0"},
        })
        mcp.notify("notifications/initialized")
        server_info = (init.get("result") or {}).get("serverInfo", {})
        report("mcp_initialize", bool(server_info), {"serverInfo": server_info})

        who = wait_whoami_authenticated(mcp, timeout=180)
        report("stage2_whoami", who.get("authenticated") is True
               and who.get("name") == "AgentMCP"
               and who.get("uuid") == EXPECTED_DID,
               {"uuid": who.get("uuid"), "expected": EXPECTED_DID,
                "name": who.get("name"), "authenticated": who.get("authenticated"),
                "serverUuid": who.get("serverUuid")})

        peers = mcp.call_tool("list_peers")["value"]
        peer_list = peers.get("peers", [])
        has_companion = any(p.get("name") == "Companion" and not p.get("self") for p in peer_list)
        has_self = any(p.get("self") for p in peer_list)
        report("stage2_list_peers", has_companion and has_self, {"peers": peer_list})

        said = companion.command(f"say {COMPANION_TEXT}")
        report("companion_say", said.get("ok") is True, said)
        time.sleep(2)
        chat = mcp.call_tool("read_chat", {"limit": 20})["value"]
        texts = [m.get("text", "") for m in chat.get("messages", [])]
        report("stage2_read_chat_sees_companion", COMPANION_TEXT in texts,
               {"messages": chat.get("messages", [])})

        say_res = mcp.call_tool("say", {"text": INTRO_TEXT})
        report("stage2_say", say_res["value"].get("ok") is True, say_res["value"])
        time.sleep(2)

        comp_log = companion.command("chatlog 20")
        comp_texts = [(m.get("sender"), m.get("text")) for m in comp_log.get("messages", [])]
        delivered = any(t == INTRO_TEXT for _, t in comp_texts)
        report("stage2_say_delivered_to_companion", delivered,
               {"companionLog": comp_log.get("messages", [])})

        chat2 = mcp.call_tool("read_chat", {"limit": 20})["value"]
        own_seen = any(m.get("text") == INTRO_TEXT and m.get("own")
                       for m in chat2.get("messages", []))
        report("stage2_read_chat_sees_own_say", own_seen,
               {"messages": chat2.get("messages", [])})

        # ── Jev judgement -> real body (2026-12-16) ─────────────────────
        # backchannel yes -> nod, gaze yes -> look_at Companion. The
        # judgement runs on the desktop gateway; execute=true applies the
        # low-risk mapping in the body layer.
        jev_bc = mcp.call_tool("jev_judge", {
            "task": "backchannel",
            "text": "昨日、川沿いを散歩してきたんだ。夕焼けがすごくきれいでさ、",
            "execute": True,
        })["value"]
        report("jev_backchannel_nod",
               jev_bc.get("executed") is True
               and jev_bc.get("suggested_body_command") == "nod",
               jev_bc)
        time.sleep(3)  # let the nod play out; also clears the 2s cooldown

        jev_gz = mcp.call_tool("jev_judge", {
            "task": "gaze",
            "text": "Aさんが自分の体験談を語っている。Bさんは黙って聞いている。",
            "target": "Companion",
            "execute": True,
        })["value"]
        time.sleep(2)
        body_state = mcp.call_tool("body_state")["value"]
        report("jev_gaze_look_at",
               jev_gz.get("executed") is True
               and jev_gz.get("suggested_body_command") == "look_at Companion",
               {"jev": jev_gz, "body_state": body_state})

        failed = [r for r in results if not r["ok"]]
        summary = {"total": len(results), "passed": len(results) - len(failed),
                   "failed": [r["step"] for r in failed]}
        print("SUMMARY>>" + json.dumps(summary, ensure_ascii=False), flush=True)
        with open(os.path.join(BASE, "stage2-results.json"), "w") as f:
            json.dump({"summary": summary, "results": results}, f, ensure_ascii=False, indent=1)

        # Companion leaves; AgentMCP stays in the world for Stage 3.
        companion.stop()
        companion = None
        log("checks done; staying resident (AgentMCP connected). SIGTERM to stop.")

        # ── auto-reply (phase 0; default off) ───────────────────────────
        # Same McpClient / same AgentMCP body, parallel thread. Any load
        # or wiring failure leaves the resident running without
        # auto-reply (fail-closed). Events go to logs/auto-reply/;
        # resident.log only ever sees status lines.
        if auto_cfg["mode"] != "off":
            module = load_auto_reply_module()
            if module is not None:
                def call_tool_value(name, args=None):
                    res = mcp.call_tool(name, args or {})
                    if res.get("isError"):
                        raise RuntimeError(f"MCP tool {name} returned error")
                    return res.get("value") or {}

                peer_cache = PeerCountCache(call_tool_value)
                writer = AutoReplyLogWriter()
                # Voice reply: opt-in. A wiring failure degrades to
                # chat-only auto-reply, never to no auto-reply; the
                # announcement follows the loop's actual voice state.
                voice_tts = None
                if auto_cfg["voice_enabled"]:
                    try:
                        voice_tts = module.make_voicevox_tts(
                            auto_cfg["voicevox_url"],
                            speaker=auto_cfg["voicevox_speaker"],
                            timeout_sec=auto_cfg["voice_timeout_sec"],
                            tmp_dir=auto_cfg["voice_tmp_dir"],
                            probe=True)
                        log("auto_reply voice on: "
                            f"{auto_cfg['voicevox_url']} "
                            f"speaker={auto_cfg['voicevox_speaker']}")
                    except Exception as e:
                        log(f"auto_reply voice wiring failed, "
                            f"chat only: {e}")
                        voice_tts = None
                # Vision path: opt-in. Wiring failure degrades to
                # canned cannot-see answers, never to invented
                # appearance; announcement follows actual state.
                vision_describe = None
                if auto_cfg["vision_connected"]:
                    try:
                        vision_describe = module.make_vision_describe(
                            call_tool_value,
                            auto_cfg["vision_capture_dir"],
                            vlm_url=auto_cfg["vlm_url"],
                            capture_timeout_sec=auto_cfg[
                                "vision_capture_timeout_sec"],
                            vlm_timeout_sec=auto_cfg[
                                "vision_vlm_timeout_sec"],
                            probe=True)
                        log("auto_reply vision on: capture="
                            f"{auto_cfg['vision_capture_dir']} "
                            f"vlm={auto_cfg['vlm_url']}")
                    except Exception as e:
                        log(f"auto_reply vision wiring failed, "
                            f"canned cannot-see: {e}")
                        vision_describe = None
                try:
                    auto_loop = module.AutoReplyLoop(
                        call_tool_value,
                        module.make_jev_http(os.environ.get(
                            "JEV_GATEWAY_URL", "http://127.0.0.1:18090")),
                        module.make_llm_http(
                            auto_cfg["llm_url"], auto_cfg["llm_model"],
                            vision_connected=vision_describe is not None),
                        mode=auto_cfg["mode"],
                        allowlist=auto_cfg["allowlist"],
                        stop_file=auto_cfg["stop_file"],
                        time_limit_sec=auto_cfg["time_limit_sec"],
                        fail_closed=True, safety=True,
                        peer_count_fn=peer_cache, log=writer,
                        voice_tts=voice_tts,
                        voice_max_failures=auto_cfg["voice_max_failures"],
                        vision_connected=auto_cfg["vision_connected"],
                        vision_describe=vision_describe,
                        peer_names_fn=peer_cache.peer_names,
                        vision_min_interval_sec=auto_cfg[
                            "vision_min_interval_sec"],
                        vision_max_per_hour=auto_cfg[
                            "vision_max_per_hour"],
                        vision_max_failures=auto_cfg[
                            "vision_max_failures"],
                        vision_turn_timeout_sec=auto_cfg[
                            "vision_turn_timeout_sec"])
                except Exception as e:
                    log(f"auto_reply wiring failed, continuing without: {e}")
                    auto_loop = None
                if auto_loop is not None:
                    def run_auto_reply():
                        try:
                            auto_loop.run(stop_event=stop_flag)
                        except Exception as e:
                            writer(f"[auto-reply] thread_error {e}")
                            log(f"auto_reply thread stopped with error: {e}")

                    auto_thread = threading.Thread(
                        target=run_auto_reply, daemon=True,
                        name="auto-reply")
                    auto_thread.start()
        log("auto_reply status " + json.dumps(auto_status(),
                                              ensure_ascii=False))

        hb_path = os.path.join(BASE, "heartbeat.log")
        while not stop_flag.is_set():
            try:
                who = mcp.call_tool("whoami", timeout=30)["value"]
                peers = mcp.call_tool("list_peers", timeout=30)["value"]
                peer_list = peers.get("peers", [])
                if peer_cache is not None:
                    peer_cache.update(peer_list)
                # Announcement: once per new peer session, mode=on only.
                if auto_loop is not None and auto_cfg["mode"] == "on":
                    new_peers = announce_tracker.pending(
                        peer_list, auto_cfg["mode"],
                        paused=auto_loop.status()["paused"])
                    if new_peers:
                        try:
                            st = auto_loop.status()
                            voice_active = st.get("voice_enabled", False)
                            vision_active = st.get(
                                "vision_enabled", False)
                            res = mcp.call_tool(
                                "say",
                                {"text": announce_text(
                                    voice_active, vision_active)},
                                timeout=30)
                            if res.get("isError"):
                                raise RuntimeError("announce say error")
                            announce_tracker.mark(new_peers)
                            auto_loop.record_external_say()
                            log(f"auto_reply announce peers={len(new_peers)}"
                                f" voice={voice_active}"
                                f" vision={vision_active}")
                        except Exception as e:
                            log(f"auto_reply announce failed: {e}")
                line = json.dumps({
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "authenticated": who.get("authenticated"),
                    "uuid": who.get("uuid"),
                    "peers": [p.get("name") for p in peer_list],
                    "auto_reply": auto_status(),
                }, ensure_ascii=False)
            except Exception as e:  # keep resident even if a probe fails
                line = json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                   "error": str(e),
                                   "auto_reply": auto_status()},
                                  ensure_ascii=False)
            with open(hb_path, "a") as f:
                f.write(line + "\n")
            log("auto_reply status " + json.dumps(auto_status(),
                                                  ensure_ascii=False))
            stop_flag.wait(60)
    finally:
        stop_flag.set()
        if auto_thread is not None:
            auto_thread.join(timeout=10)
            if auto_thread.is_alive():
                log("auto_reply thread still running after 10s; "
                    "stopping MCP anyway")
        if mcp is not None:
            mcp.stop()
        if companion is not None:
            companion.stop()
        log("resident driver stopped")


if __name__ == "__main__":
    main()
