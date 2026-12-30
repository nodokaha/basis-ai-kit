#!/usr/bin/env python3
"""Basis MCP server — Phase 0 prototype (2026-12-07).

Exposes high-level tools over MCP (stdio transport):

    whoami      -> the bot's identity on the connected Basis server
    list_peers  -> players this client knows about (join fill + broadcasts)
    read_chat   -> recent chat this client received (plus its own sends)
    say         -> send one chat message as the bot
    speak       -> play one WAV utterance (48 kHz mono s16) through the
                   voice path, then back to silence. Output only: there
                   is no receive/decode tool (that waits on a consent /
                   notice / retention policy). Needs the body started
                   with BOT_SPEAK=1 (idle-silence source) or a WAV loop.

AI-driven body tools (2026-12-08). The body layer interpolates and executes;
every decision arrives through these tools — in AI mode (BASIS_BODY_MODE=ai)
the body picks no gaze target and composes no idle motion on its own:

    look_at     -> gaze at a peer (name or playerId) or a point "x,y,z";
                   the head leads, the body follows
    look_none   -> release the gaze (head eases back to neutral)
    face        -> turn the body toward a peer or point
    move_to     -> walk to a point (jerk-limited profile, approach scaling)
    move_path   -> walk a waypoint route the AI supplies (pure-pursuit
                   execution; the body never chooses the route)
    stop        -> decelerate to a stop under profile limits
    my_position -> the bot's current position and move state
    nod / shake -> one-shot head gestures
    gesture     -> one-shot limb gesture primitive (wave/raise_hand/point/
                   bow/clap/arms_up/kick); joint-trajectory execution only
    pose        -> free-form partial pose: named joints to named angles
                   (degrees), held then released; fingers too
    pose_trajectory -> keyframed joint trajectory (continuous motion)
    reach       -> hand/foot target in body-local metres (two-bone IK)
    pose_reset  -> release any free pose back to idle (fast fade)
    body_state  -> gaze/body state incl. standing intents and move progress
    body_mode   -> report or switch the decision mode ("ai" | "rule")
    track_peers -> the position sense: where everyone else is, from the wire
    speakers    -> the hearing sense: who has been heard, and how long ago
    see         -> the vision sense: one frame from the modified client's
                   first-person camera (this body's head position/gaze),
                   returned as an MCP image content block plus metadata.
                   The console body cannot render, so this needs the
                   modified Unity client running beside it as a capture
                   service (SEE_CAPTURE_DIR shared directory; see
                   vision/README.md). Without it, see fails cleanly.

Jev judgement tool (2026-12-16). A small local judgement model (System 1)
answers timing/classification questions with calibrated probabilities; the
AI (System 2) still decides what to do. jev_judge only suggests a body
command, and executes it solely when the AI passes execute=true for the
low-risk mappings (backchannel->nod, gesture->nod/shake, gaze->look_at).
end_of_turn / interrupt are signals only — they never trigger speech.

AccountServ tools (2026-12-15). The body carries its own AccountServ
account, like a human user. Credentials live in the body layer's env/file
(BOT_ACCOUNT_NAME / BOT_ACCOUNT_PASSWORD / BOT_ACCOUNT_FILE) and are never
tool arguments:

    account_state    -> AccountServ availability + configured account name
    account_register -> register the configured account (once)
    account_identify -> identify (challenge-response) as the configured account
    account_logout   -> end the AccountServ session
    account_status   -> ask the server who this connection is identified as

Architecture (per design memo v0.3): the MCP server is a sidecar. It owns the
body-layer process (the extended BasisNetworkClientConsole bot in bot mode),
starts/stops it, and relays one-line control commands over the bot's stdin,
reading JSON answers from BOTCTL>> lines in the bot's stdout. All Basis
protocol work stays inside the body layer; the MCP layer only translates
intent. Secrets (server password, DID private key) live in files/env on this
side and are never passed as tool arguments.

The MCP wire protocol is implemented directly on the standard library
(JSON-RPC 2.0, newline-delimited) so the prototype has zero pip dependencies
— it must run in bare verification guests. Tool names follow the task spec
(whoami/list_peers/read_chat/say); the design memo's basis_* prefixed names
are the intended production naming.

Configuration (environment):
    BOT_DLL          path to BasisNetworkClientConsole.dll (required)
    DOTNET           dotnet executable (default: "dotnet")
    BOT_WORKDIR      working directory for the bot (default: ./bot-work)
    BOT_IP           Basis server host (default: 127.0.0.1)
    BOT_PORT         Basis server UDP port (default: 4299)
    BOT_PASSWORD     server password (required)
    BOT_NAME         display name (default: AgentMCP)
    BOT_IDENTITY_FILE  DID key file for this persona (F-002 persistence)
    BOT_ACCOUNT_NAME / BOT_ACCOUNT_PASSWORD / BOT_ACCOUNT_FILE
                     AccountServ credentials for this persona (env or 0600 file;
                     forwarded to the body, never exposed as tool arguments)
    BOT_SPEAK        "1" starts the body's idle-silence voice source so the
                     speak tool can inject utterances (forwarded as
                     BASIS_BOT_SPEAK=1; silent until speak, no buzzer).
                     Without it (and without a WAV loop) speak errors.
    BOT_SPEAK_DIR    optional: if set, speak only accepts WAV files under
                     this directory (realpath-checked)
"""

import base64
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request

PROTOCOL_VERSION = "2024-11-05"
BOTCTL_PREFIX = "BOTCTL>>"

TOOLS = [
    {
        "name": "whoami",
        "description": "Report the bot's identity on the connected Basis server: DID (uuid), display name, whether DID authentication completed, and the permissions the server granted. Right after startup authentication is still in flight; pass wait_seconds to block until it completes instead of polling (F-007).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 120, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_peers",
        "description": "List the players currently in the same Basis server as the bot (including the bot itself, marked self).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "read_chat",
        "description": "Read recent chat messages the bot has received, plus its own sent messages (marked own). Each message carries a seq; pass since=<seq> to get only messages after it (differential read), and use the returned nextSeq as the next since.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
                "since": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "say",
        "description": "Send one chat message to the room as the bot, through the normal chat channel. The server never echoes a sender's own message and ChatChannel has no delivery ack (F-005), so delivery cannot be confirmed from this side: the result carries ownSeq (the local chat-log record) and delivery=\"unconfirmed_no_ack\". Pass wait_seconds to hold a delivery window open for that long before returning (e.g. so a peer's reply can land in read_chat); it does not turn into a confirmation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": 500},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 120, "default": 0},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "speak",
        "description": "Speak one utterance aloud in the room: play a WAV file once through the body's voice path, then return to silence. The file must be 48 kHz mono 16-bit PCM WAV (the body rejects anything else, naming the actual format; convert with: ffmpeg -i in.wav -ar 48000 -ac 1 -sample_fmt s16 out.wav), at most 32 MiB. wav_path is resolved on this machine (relative to the MCP server's cwd) and validated before relay. Requires the body started with BOT_SPEAK=1 (idle-silence source; silent until speak — no synthetic buzzer) or a WAV loop; otherwise this errors. Returns durationSec; playback is queued, not waited on, and a second speak replaces the current utterance. Output only — no voice receive/decode tool exists.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "wav_path": {"type": "string", "minLength": 1, "maxLength": 4096},
            },
            "required": ["wav_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "look_at",
        "description": "Command the body to gaze at a target: a peer's display name, a numeric playerId, or a world point as \"x,y,z\". The head turns first and the body follows; the gaze then tracks the target (a peer target follows the person). Stays in effect until look_none or another look_at. Pass wait_seconds to block until the gaze converges (errorDeg < 10) instead of polling body_state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "minLength": 1, "maxLength": 100},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 120, "default": 0},
            },
            "required": ["target"],
            "additionalProperties": False,
        },
    },
    {
        "name": "look_none",
        "description": "Release the current gaze command. The head eases back to neutral; the body keeps its heading.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "face",
        "description": "Command the body to turn and face a target: a peer's display name, a numeric playerId, or a world point as \"x,y,z\". Turns the body itself; the head is unaffected (it keeps its look_at target, or stays neutral). The body obeys whichever of face / look_at was commanded most recently. Pass wait_seconds to block until the body yaw converges (bodyErrorDeg < 10) instead of polling body_state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "minLength": 1, "maxLength": 100},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 120, "default": 0},
            },
            "required": ["target"],
            "additionalProperties": False,
        },
    },
    {
        "name": "move_to",
        "description": "Command the body to walk to a world point. Execution is robotics-style: jerk-limited acceleration, braking-curve approach, rotate-to-heading when the goal is far off-axis, body turns toward travel unless face/look_at stands, and a proxemic governor slows near tracked peers (slow-only, never steers; see slowedByPeer in my_position). Pass wait_seconds to block until arrival instead of polling my_position.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "z": {"type": "number"},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 300, "default": 0},
            },
            "required": ["x", "y", "z"],
            "additionalProperties": False,
        },
    },
    {
        "name": "move_path",
        "description": "Walk a route of waypoints the AI supplies (the body never chooses the route; it executes along it with regulated pure pursuit, rounding corners without stopping). Use for going around things: pick the waypoints from what you can see/know. Pass wait_seconds to block until arrival.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "waypoints": {
                    "type": "array", "minItems": 1, "maxItems": 64,
                    "items": {"type": "array", "minItems": 3, "maxItems": 3,
                              "items": {"type": "number"}},
                },
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 300, "default": 0},
            },
            "required": ["waypoints"],
            "additionalProperties": False,
        },
    },
    {
        "name": "stop",
        "description": "Stop walking: decelerate to rest under the same profile limits (not an instant freeze).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "my_position",
        "description": "Report the bot's current world position, plus the active move_to target and arrival state if a move is in progress.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "nod",
        "description": "Perform one nod (a single down-and-back head gesture).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "shake",
        "description": "Perform one head shake (a side-to-side head gesture).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "gesture",
        "description": "Perform one limb gesture primitive: wave (right hand up, forearm oscillating), raise_hand, point (right arm forward, index extended), bow, clap, arms_up, kick (right leg), or off to cancel. The AI picks the primitive; the body interpolates joint angles under a smooth envelope and layers it over standing pose/gait, so it can wave while walking. Optional duration_seconds (0.8-15, default per gesture).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "gesture": {"type": "string",
                    "enum": ["wave", "raise_hand", "point", "bow", "clap", "arms_up", "kick", "off"]},
                "duration_seconds": {"type": "number", "minimum": 0.8, "maximum": 15},
            },
            "required": ["gesture"],
            "additionalProperties": False,
        },
    },

    {
        "name": "pose",
        "description": "Free-form body pose: set named joints to named angles in degrees (partial poses fine — unnamed joints keep standing pose/gait, so you can pose while walking), hold, then auto-release to idle. Angles are from T-pose in the anatomical frame (x right, y up, z forward) with the SAME sign meaning on both sides: arm down at side upper_arm z=+68, T-pose z=0, overhead z=-150, arm forward upper_arm [0,85,5], elbow flexion forearm/elbow y=+90, knee flexion knee/shin x=+90, thigh forward x=-60, bow spine x=+30. ALL joints: hips [pitch,yaw,roll] (pelvis tilt/turn, pitch forward+), hips_offset [x,y,z] metres (pelvis local delta; y=-0.4 crouches — combine with knee/thigh flexion), spine, chest, upper_chest, neck, head, left/right_shoulder, left/right_upper_arm, left/right_elbow (forearm), left/right_hand (wrist), left/right_thigh (upper_leg), left/right_knee (shin), left/right_foot, left/right_toes. Example: raise right arm and bend left knee: {'right_upper_arm':[0,0,-150],'left_knee':[60,0,0]}. Fingers: {'right_index':0,'right_middle':1} curl 0=open..1=closed (or [curl,splay]). Safety in the body layer: anatomical clamps (reported in clamped[]), angular-speed limit stretches transition_seconds if needed, hold capped at 30s. weight<1 blends with gait/base. Re-commanding mid-pose continues from the current pose without a cut.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "joints": {"type": "object",
                    "additionalProperties": {"type": "array",
                        "items": {"type": "number"}, "minItems": 3, "maxItems": 3}},
                "hips_offset": {"type": "array", "items": {"type": "number"},
                    "minItems": 3, "maxItems": 3,
                    "description": "Pelvis local offset metres [x,y,z]; y negative crouches/sits. Sugar for joints.hips_offset."},
                "fingers": {"type": "object"},
                "transition_seconds": {"type": "number", "minimum": 0.05, "maximum": 10, "default": 0.6},
                "hold_seconds": {"type": "number", "minimum": 0, "maximum": 30, "default": 3},
                "weight": {"type": "number", "minimum": 0.01, "maximum": 1, "default": 1},
                "max_deg_per_sec": {"type": "number", "minimum": 30, "maximum": 540, "default": 240},
            },
            "required": ["joints"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pose_trajectory",
        "description": "Continuous free-form motion: keyframes [{at_seconds, joints, fingers?}, ...] with the same joint/angle convention as pose (hips/hips_offset included, per keyframe). Smoothstep interpolation per segment (joint velocity zero at each key, no cuts); partial keyframes carry unnamed joints forward. Max 64 keyframes / 60s total; segments that would exceed max_deg_per_sec are stretched in time. Releases to idle after the last key. Example dance-ish wave: keyframes at 0s right_upper_arm [0,0,68], 0.8s [0,0,-140] + right_elbow [0,60,0], 1.2s right_elbow [0,110,0], 1.6s right_elbow [0,60,0], 2.4s right_upper_arm [0,0,68].",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyframes": {"type": "array", "minItems": 1, "maxItems": 64,
                    "items": {"type": "object",
                        "properties": {
                            "at_seconds": {"type": "number", "minimum": 0, "maximum": 60},
                            "joints": {"type": "object"},
                            "hips_offset": {"type": "array",
                                "items": {"type": "number"},
                                "minItems": 3, "maxItems": 3},
                            "fingers": {"type": "object"},
                        },
                        "required": ["at_seconds", "joints"],
                        "additionalProperties": False}},
                "weight": {"type": "number", "minimum": 0.01, "maximum": 1, "default": 1},
                "max_deg_per_sec": {"type": "number", "minimum": 30, "maximum": 540, "default": 240},
            },
            "required": ["keyframes"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reach",
        "description": "Reach one hand or foot to a target in body-local metres from hips centre (x right, y up, z forward); the body solves two-bone IK (elbow/knee) and poses that limb. Examples: right hand forward at shoulder height target [0.2,0.45,0.55]; right hand up [0.35,0.95,0.1]; left foot step forward [-0.1,-0.75,0.35]; standing foot is about [+-0.1,-0.85,0]. Out-of-range distances are clamped to arm/leg length (reachClamped in the reply). Hold/release and safety limits as in pose. One limb per call; use pose/pose_trajectory to combine limbs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limb": {"type": "string",
                    "enum": ["left_hand", "right_hand", "left_foot", "right_foot"]},
                "target": {"type": "array", "items": {"type": "number"},
                    "minItems": 3, "maxItems": 3},
                "transition_seconds": {"type": "number", "minimum": 0.05, "maximum": 10, "default": 0.8},
                "hold_seconds": {"type": "number", "minimum": 0, "maximum": 30, "default": 3},
                "weight": {"type": "number", "minimum": 0.01, "maximum": 1, "default": 1},
                "max_deg_per_sec": {"type": "number", "minimum": 30, "maximum": 540, "default": 240},
            },
            "required": ["limb", "target"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pose_reset",
        "description": "Release any free pose/trajectory/reach back to idle with a fast fade. (stop also cancels pose and gesture, with priority over all motion.)",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "emote",
        "description": "Set the standing facial expression (neutral/smile/grin/sad/surprised/angry, or off to stop sending). Rides AdditionalAvatarData messageIndex 1 on every avatar frame. Caveat: AdditionalAvatarData payloads are per-avatar-behaviour data with no universal expression semantics on the wire — a receiving avatar behaviour must map the code onto its own blendshapes, so a stock avatar may show nothing. The transport itself is real and peer-verifiable.",
        "inputSchema": {
            "type": "object",
            "properties": {"expression": {"type": "string",
                "enum": ["neutral", "smile", "grin", "sad", "surprised", "angry", "off"]}},
            "required": ["expression"],
            "additionalProperties": False,
        },
    },
    {
        "name": "body_state",
        "description": "Report the body's state: decision mode, current gaze target and error, standing look/face intents, any running gesture, and move progress.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "body_mode",
        "description": "Report the body's decision mode, or switch it: \"ai\" (only commanded intents move the body; no autonomous gaze or idle) or \"rule\" (Phase 1 autonomous gaze + idle). Switching clears standing intents.",
        "inputSchema": {
            "type": "object",
            "properties": {"mode": {"type": "string", "enum": ["ai", "rule"]}},
            "additionalProperties": False,
        },
    },
    {
        "name": "track_peers",
        "description": "The position sense: every peer this client has decoded avatar frames from, with their world position and head direction. Perception only — the body never acts on it by itself in AI mode.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "account_state",
        "description": "Report whether the connected server offers AccountServ and whether this body's account credentials are configured (account name only; the password never leaves the body layer).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "account_register",
        "description": "Register this body's configured AccountServ account on the connected server. One-time per account; the server binds it to this connection's DID identity.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "account_identify",
        "description": "Identify to AccountServ as this body's configured account (challenge-response; the password itself is never sent).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "account_logout",
        "description": "End this connection's AccountServ session.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "account_status",
        "description": "Ask AccountServ who this connection is currently identified as.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "jev_judge",
        "description": "Ask the local Jev judgement model (System 1) a timing/classification question and get a calibrated probability. Tasks: end_of_turn (has the speaker finished?), backchannel (nod along now?), gaze (look at A in this situation?), gesture (nod/shake/still), interrupt (may I start speaking?). The result includes a suggested body command; nothing moves unless execute=true, and execution is limited to backchannel->nod, gesture->nod/shake, and gaze->look_at (needs target). end_of_turn and interrupt are signals for the AI's own decision and never trigger speech. Requires the Jev gateway (JEV_GATEWAY_URL, default http://127.0.0.1:18090).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "enum": ["end_of_turn", "backchannel", "gaze", "gesture", "interrupt"]},
                "text": {"type": "string", "minLength": 1, "maxLength": 2000},
                "target": {"type": "string", "maxLength": 100},
                "execute": {"type": "boolean", "default": False},
            },
            "required": ["task", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "speakers",
        "description": "The hearing sense: peers whose voice frames have arrived, freshest first, with seconds since the last frame and whether they count as speaking right now. Perception only.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "see",
        "description": "The vision sense: capture one frame of what this body currently sees, from the modified Unity client's first-person camera at the body's head position looking along the body layer's current gaze direction (facingDeg/headPitchDeg from body_state — where look_at/face/look_none have actually turned the head and body, never auto-aimed at a peer), and return it as an image the AI can read (name tags, speech bubbles, who is in front). The result metadata carries the gaze snapshot the shot was taken with, so an empty frame reads as 'nobody in the direction I am facing', not as a capture failure. The console body layer cannot render, so this requires the modified client capture service beside it (SEE_CAPTURE_DIR); without it the tool errors cleanly. One shot per call — call again for a fresh frame. Perception only; the body never acts on the image by itself.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 120, "default": 30},
            },
            "additionalProperties": False,
        },
    },
]


def log(*args):
    print("[mcp-server]", *args, file=sys.stderr, flush=True)


class BotBody:
    """Owns the body-layer (bot) process and the BOTCTL command relay."""

    def __init__(self):
        dll = os.environ.get("BOT_DLL")
        cmd = os.environ.get("BOT_CMD")
        if not dll and not cmd:
            raise RuntimeError("BOT_DLL or BOT_CMD must be set")
        workdir = os.environ.get("BOT_WORKDIR", os.path.join(os.getcwd(), "bot-work"))
        os.makedirs(workdir, exist_ok=True)
        env = dict(os.environ)
        env["BASIS_BOT_MODE"] = "1"
        env["BASIS_BOT_IP"] = os.environ.get("BOT_IP", "127.0.0.1")
        env["BASIS_BOT_PORT"] = os.environ.get("BOT_PORT", "4299")
        env["BASIS_BOT_PASSWORD"] = os.environ.get("BOT_PASSWORD", "")
        env["BASIS_BOT_NAME"] = os.environ.get("BOT_NAME", "AgentMCP")
        identity_file = os.environ.get("BOT_IDENTITY_FILE")
        if identity_file:
            env["BASIS_IDENTITY_FILE"] = identity_file
        for src, dst in (("BOT_ACCOUNT_NAME", "BASIS_ACCOUNT_NAME"),
                         ("BOT_ACCOUNT_PASSWORD", "BASIS_ACCOUNT_PASSWORD"),
                         ("BOT_ACCOUNT_FILE", "BASIS_ACCOUNT_FILE")):
            if os.environ.get(src):
                env[dst] = os.environ[src]
        # speak: idle-silence voice source in the body (silent until the
        # speak tool injects an utterance; never the synthetic buzzer).
        if os.environ.get("BOT_SPEAK") == "1":
            env["BASIS_BOT_SPEAK"] = "1"
        dotnet = os.environ.get("DOTNET", "dotnet")
        argv = [cmd] if cmd else [dotnet, dll]
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            cwd=workdir,
            env=env,
        )
        self.responses = queue.Queue()
        self.lock = threading.Lock()
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()
        log(f"body started pid={self.proc.pid} name={env['BASIS_BOT_NAME']} -> {env['BASIS_BOT_IP']}:{env['BASIS_BOT_PORT']}")

    def _pump(self):
        for line in self.proc.stdout:
            line = line.rstrip("\n")
            if line.startswith(BOTCTL_PREFIX):
                payload = line[len(BOTCTL_PREFIX):]
                try:
                    self.responses.put(json.loads(payload))
                except json.JSONDecodeError:
                    self.responses.put({"ok": False, "error": f"unparsable bot response: {payload[:200]}"})
            else:
                # Body log stream: keep it off the JSON-RPC channel.
                print(f"[body] {line}", file=sys.stderr, flush=True)

    def command(self, line, timeout=20):
        with self.lock:
            if self.proc.poll() is not None:
                return {"ok": False, "error": "body process is not running"}
            # Drain stale responses so pairing stays 1:1.
            while not self.responses.empty():
                self.responses.get_nowait()
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
            try:
                return self.responses.get(timeout=timeout)
            except queue.Empty:
                return {"ok": False, "error": f"body did not answer '{line.split(' ')[0]}' within {timeout}s"}

    def stop(self):
        try:
            if self.proc.poll() is None:
                self.proc.stdin.write("quit\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=10)
        except Exception:
            pass
        if self.proc.poll() is None:
            self.proc.kill()


class McpServer:
    def __init__(self, body):
        self.body = body
        self.jev_url = os.environ.get("JEV_GATEWAY_URL", "http://127.0.0.1:18090")
        # CPU judgement (VM-local gateway) takes seconds per call and the
        # first call after gateway start can exceed 10 s; the desktop GPU
        # gateway answers in ~15 ms. Default must cover the slow case.
        self.jev_timeout = float(os.environ.get("JEV_TIMEOUT_SEC", "30"))
        self.jev_last_execute = {}  # task -> monotonic time (nod spam guard)

    def jev_judge(self, args):
        task = str(args.get("task", ""))
        text = str(args.get("text", "")).strip()
        target = str(args.get("target", "")).replace("\r", " ").replace("\n", " ").strip()
        execute = bool(args.get("execute", False))
        if task not in ("end_of_turn", "backchannel", "gaze", "gesture", "interrupt"):
            return None, f"unknown jev task: {task}"
        if not text:
            return None, "text is empty"
        req = urllib.request.Request(
            self.jev_url + "/judge",
            data=json.dumps({"task": task, "text": text}).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.jev_timeout) as r:
                judgement = json.loads(r.read())
        except Exception as e:
            return None, f"jev gateway unreachable at {self.jev_url}: {e}"
        decision = judgement.get("decision")
        # 対応表（提案）。判断は AI 側に残し、execute は低リスク対応のみ。
        suggested = None
        if task == "backchannel" and decision == "yes":
            suggested = "nod"
        elif task == "gesture" and decision in ("nod", "shake"):
            suggested = decision
        elif task == "gaze" and decision == "yes" and target:
            suggested = f"look_at {target}"
        result = {"ok": True, "judgement": judgement,
                  "suggested_body_command": suggested, "executed": False}
        if execute and suggested:
            now = time.monotonic()
            if now - self.jev_last_execute.get(task, 0) < 2.0:
                result["execute_skipped"] = "cooldown 2s"
            else:
                self.jev_last_execute[task] = now
                body_result = self.body.command(suggested)
                result["executed"] = bool(body_result.get("ok"))
                result["body_result"] = body_result
        elif execute and not suggested:
            result["execute_skipped"] = (
                "no executable mapping (signal-only task or negative judgement)")
        return result, None

    # ── tool implementations ────────────────────────────────────────────────

    def _gaze_snapshot(self):
        """The body's current gaze direction, for the see camera.

        The camera must look where the body is actually facing — not
        auto-aim at a peer. facingDeg (bodyYaw + headYaw, world yaw with
        0 = +Z, positive toward +X; the GazeController convention
        atan2(dx, dz)) plus headPitchDeg (+ = looking down) fully
        determine that direction, whatever produced it: a look_at target
        (head leads, body follows), a face command (body turns, head
        neutral), or look_none (head eased back to neutral on the body's
        current heading). The standing intents ride along as metadata so
        the caller can tell WHY the camera points that way.

        Returns (gaze_dict_or_None, query_secs). A body that cannot
        answer yields None and the capture service falls back to its
        last known direction / neutral — see still works, it just cannot
        claim the direction is the body's current one, and the result
        metadata says so (gaze: null).
        """
        body = getattr(self, "body", None)
        if body is None:
            return None, 0.0
        t0 = time.monotonic()
        try:
            state = body.command("gaze")
        except Exception:
            return None, round(time.monotonic() - t0, 3)
        query_secs = round(time.monotonic() - t0, 3)
        if not isinstance(state, dict) or not state.get("ok"):
            return None, query_secs
        try:
            facing = float(state["facingDeg"])
            pitch = float(state.get("headPitchDeg", 0.0))
        except (KeyError, TypeError, ValueError):
            return None, query_secs
        gaze = {
            "facingDeg": facing,
            "headPitchDeg": pitch,
            "bodyYawDeg": state.get("bodyYawDeg"),
            "headYawDeg": state.get("headYawDeg"),
            "target": state.get("target"),
            "lookIntent": state.get("lookIntent"),
            "faceIntent": state.get("faceIntent"),
            "errorDeg": state.get("errorDeg"),
            "bodyErrorDeg": state.get("bodyErrorDeg"),
        }
        return gaze, query_secs

    def see(self, args):
        """Vision: ask the modified-client capture service for one frame.

        Protocol (vision/README.md): SEE_CAPTURE_DIR is a directory shared
        with the modified Unity client. We write see-request.json
        {"seq": N, "requested_at": epoch, "gaze": {...}} where gaze is
        the body layer's current facing (see _gaze_snapshot); the client
        renders its first-person camera at the body's head along that
        direction — never auto-aimed at a peer — and answers
        view-<seq>.jpg plus view-<seq>.json (camera pos/direction/
        timing). The reply carries the JPEG as an MCP image content
        block (via _image_b64, stripped in handle()) and the metadata
        as text, including the gaze the shot was taken with.
        """
        cap_dir = os.environ.get("SEE_CAPTURE_DIR", "").strip()
        if not cap_dir:
            return None, ("see needs the modified client capture service: "
                          "SEE_CAPTURE_DIR is not set")
        if not os.path.isdir(cap_dir):
            return None, f"SEE_CAPTURE_DIR is not a directory: {cap_dir}"
        timeout = max(1.0, min(120.0, float(args.get("timeout_seconds", 30) or 30)))
        seq = int(time.time() * 1000)
        req_path = os.path.join(cap_dir, "see-request.json")
        img_path = os.path.join(cap_dir, f"view-{seq}.jpg")
        meta_path = os.path.join(cap_dir, f"view-{seq}.json")
        t0 = time.monotonic()
        gaze, gaze_query_secs = self._gaze_snapshot()
        tmp = req_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"seq": seq, "requested_at": time.time(),
                       "gaze": gaze}, f)
        os.replace(tmp, req_path)
        deadline = t0 + timeout
        while time.monotonic() < deadline:
            if os.path.isfile(img_path) and os.path.getsize(img_path) > 0:
                # Let the writer finish before reading.
                size1 = os.path.getsize(img_path)
                time.sleep(0.05)
                if os.path.getsize(img_path) != size1:
                    continue
                with open(img_path, "rb") as f:
                    data = f.read()
                meta = {}
                if os.path.isfile(meta_path):
                    try:
                        with open(meta_path) as f:
                            meta = json.load(f)
                    except (OSError, json.JSONDecodeError):
                        meta = {}
                result = {
                    "ok": True,
                    "seq": seq,
                    "mimeType": "image/jpeg",
                    "bytes": len(data),
                    "latency_secs": round(time.monotonic() - t0, 3),
                    "gaze": gaze,
                    "gaze_query_secs": gaze_query_secs,
                    "capture": meta,
                    "_image_b64": base64.b64encode(data).decode("ascii"),
                }
                return result, None
            time.sleep(0.05)
        return None, (f"capture service did not answer within {timeout:.0f}s "
                      "(is the modified client running?)")

    # 32 MiB ≈ 5.8 min at 48 kHz mono s16 — far past one utterance. The
    # body enforces the same cap, so a direct BOTCTL caller is bounded too.
    SPEAK_MAX_BYTES = 32 * 1024 * 1024

    def speak(self, args):
        """Validate wav_path on this side, then relay BOTCTL speak.

        The body re-validates the WAV format strictly (PCM16/48k/mono) and
        names the actual format on mismatch; here we only gate what must
        never reach the one-line BOTCTL channel or the body's loader:
        newline injection, non-.wav, missing/non-file, empty/oversize,
        non-RIFF, and (if BOT_SPEAK_DIR is set) paths outside that tree.
        The resolved absolute path is sent because the body's cwd is
        BOT_WORKDIR, not this server's cwd.
        """
        raw = args.get("wav_path")
        if not isinstance(raw, str) or not raw.strip():
            return None, "wav_path is empty"
        if "\n" in raw or "\r" in raw:
            return None, "wav_path must not contain newlines"
        path = os.path.realpath(os.path.expanduser(raw.strip()))
        if not path.lower().endswith(".wav"):
            return None, f"speak needs a .wav file: {path}"
        speak_dir = os.environ.get("BOT_SPEAK_DIR", "").strip()
        if speak_dir:
            root = os.path.realpath(os.path.expanduser(speak_dir))
            if os.path.commonpath([path, root]) != root:
                return None, f"speak wav_path is outside BOT_SPEAK_DIR ({root}): {path}"
        if not os.path.isfile(path):
            return None, f"speak wav file not found: {path}"
        size = os.path.getsize(path)
        if size <= 44:
            return None, f"speak wav file is empty/too small ({size} bytes): {path}"
        if size > self.SPEAK_MAX_BYTES:
            return None, (f"speak wav file is {size} bytes "
                          f"(cap is {self.SPEAK_MAX_BYTES} = 32 MiB): {path}")
        try:
            with open(path, "rb") as f:
                header = f.read(12)
        except OSError as e:
            return None, f"speak wav file unreadable: {e}"
        if len(header) < 12 or header[0:4] != b"RIFF" or header[8:12] != b"WAVE":
            return None, f"speak file is not a RIFF/WAVE file: {path}"
        result = self.body.command(f"speak {path}")
        if not result.get("ok"):
            return None, result.get("error", "body error")
        result = dict(result)
        result["wav_path"] = path
        result["bytes"] = size
        return result, None

    def call_tool(self, name, args):
        args = args or {}
        if name == "whoami":
            wait = max(0.0, min(120.0, float(args.get("wait_seconds", 0) or 0)))
            t0 = time.monotonic()
            result = self.body.command("status")
            polls = 1
            while wait and not result.get("authenticated") \
                    and time.monotonic() - t0 < wait:
                time.sleep(0.5)
                result = self.body.command("status")
                polls += 1
            if wait:
                result = dict(result)
                result["waited_secs"] = round(time.monotonic() - t0, 2)
                result["status_polls"] = polls
        elif name == "list_peers":
            result = self.body.command("peers")
        elif name == "read_chat":
            limit = max(1, min(200, int(args.get("limit", 20))))
            since = max(0, int(args.get("since", 0) or 0))
            result = self.body.command(f"chatlog {limit} {since}")
        elif name == "say":
            text = str(args.get("text", "")).replace("\r", " ").replace("\n", " ").strip()
            if not text:
                result = {"ok": False, "error": "text is empty"}
            else:
                result = self.body.command(f"say {text}")
                wait = max(0.0, min(120.0, float(args.get("wait_seconds", 0) or 0)))
                if wait and result.get("ok"):
                    # No ack exists to wait FOR (F-005); this holds a delivery
                    # window open and says so, rather than faking confirmation.
                    t0 = time.monotonic()
                    time.sleep(wait)
                    result = dict(result)
                    result["waited_secs"] = round(time.monotonic() - t0, 2)
                    result["delivery"] = "unconfirmed_no_ack"
        elif name == "speak":
            return self.speak(args)
        elif name in ("look_at", "face"):
            target = str(args.get("target", "")).replace("\r", " ").replace("\n", " ").strip()
            if not target:
                result = {"ok": False, "error": "target is empty"}
            else:
                result = self.body.command(f"{name} {target}")
                wait = max(0.0, min(120.0, float(args.get("wait_seconds", 0) or 0)))
                if wait and result.get("ok"):
                    # look_at converges on the head error; face on the body error
                    # (errorDeg is head-vs-target and reads 0 for a bare face).
                    key = "errorDeg" if name == "look_at" else "bodyErrorDeg"
                    resolved_key = "lookResolved" if name == "look_at" else "bodyResolved"
                    t0 = time.monotonic(); polls = 0
                    state = result
                    while time.monotonic() - t0 < wait:
                        state = self.body.command("gaze"); polls += 1
                        if state.get("ok") and state.get(resolved_key, True) \
                                and abs(state.get(key, 999)) < 10:
                            break
                        time.sleep(0.5)
                    result = dict(state)
                    result["waited_secs"] = round(time.monotonic() - t0, 2)
                    result["wait_polls"] = polls
                    result["converged"] = bool(result.get(resolved_key, True)) \
                        and abs(result.get(key, 999)) < 10
        elif name == "look_none":
            result = self.body.command("look_none")
        elif name == "move_to":
            try:
                x = float(args["x"]); y = float(args["y"]); z = float(args["z"])
            except (KeyError, TypeError, ValueError):
                return None, "move_to needs numeric x, y, z"
            result = self.body.command(f"move_to {x!r},{y!r},{z!r}")
            wait = max(0.0, min(300.0, float(args.get("wait_seconds", 0) or 0)))
            if wait and result.get("ok"):
                t0 = time.monotonic(); polls = 0
                while time.monotonic() - t0 < wait:
                    pos = self.body.command("pos"); polls += 1
                    if pos.get("ok") and pos.get("arrived") is True:
                        result = pos; break
                    time.sleep(0.5)
                else:
                    result = pos
                result = dict(result)
                result["waited_secs"] = round(time.monotonic() - t0, 2)
                result["wait_polls"] = polls
        elif name == "move_path":
            try:
                legs = []
                for w in args["waypoints"]:
                    legs.append(",".join(repr(float(v)) for v in w))
                if not legs or len(legs) > 64:
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                return None, "move_path needs waypoints [[x,y,z],...] (1..64)"
            result = self.body.command("move_path " + ";".join(legs))
            wait = max(0.0, min(300.0, float(args.get("wait_seconds", 0) or 0)))
            if wait and result.get("ok"):
                t0 = time.monotonic(); polls = 0
                while time.monotonic() - t0 < wait:
                    pos = self.body.command("pos"); polls += 1
                    if pos.get("ok") and pos.get("arrived") is True:
                        result = pos; break
                    time.sleep(0.5)
                else:
                    result = pos
                result = dict(result)
                result["waited_secs"] = round(time.monotonic() - t0, 2)
                result["wait_polls"] = polls
        elif name == "stop":
            result = self.body.command("stop")
        elif name == "my_position":
            result = self.body.command("pos")
        elif name == "nod":
            result = self.body.command("nod")
        elif name == "shake":
            result = self.body.command("shake")
        elif name == "gesture":
            g = args.get("gesture", "")
            dur = args.get("duration_seconds")
            line = "gesture " + g + ("" if dur is None else " " + str(float(dur)))
            result = self.body.command(line)

        elif name in ("pose", "pose_trajectory", "reach"):
            # Free-form body control: validate shape/finiteness here,
            # body layer enforces anatomical/speed limits authoritatively.
            import math as _math
            def _finite(obj):
                if isinstance(obj, bool):
                    return False
                if isinstance(obj, (int, float)):
                    return _math.isfinite(obj)
                if isinstance(obj, dict):
                    return all(_finite(v) for v in obj.values())
                if isinstance(obj, list):
                    return all(_finite(v) for v in obj)
                return isinstance(obj, str)
            if not _finite(args):
                return None, name + " arguments must be finite numbers"
            verb = {"pose": "pose", "pose_trajectory": "trajectory",
                    "reach": "reach"}[name]
            result = self.body.command(
                verb + " " + json.dumps(args, ensure_ascii=False))
        elif name == "pose_reset":
            result = self.body.command("pose_reset")
        elif name == "emote":
            expr = str(args.get("expression", "")).strip().lower()
            if expr not in ("neutral", "smile", "grin", "sad", "surprised", "angry", "off"):
                return None, "expression must be neutral/smile/grin/sad/surprised/angry/off"
            result = self.body.command(f"emote {expr}")
        elif name == "body_state":
            result = self.body.command("gaze")
        elif name == "body_mode":
            mode = str(args.get("mode", "")).strip().lower()
            if not mode:
                result = self.body.command("mode")
            elif mode in ("ai", "rule"):
                result = self.body.command(f"mode {mode}")
            else:
                return None, "mode must be \"ai\" or \"rule\""
        elif name == "track_peers":
            result = self.body.command("track")
        elif name == "jev_judge":
            return self.jev_judge(args)
        elif name == "speakers":
            result = self.body.command("speakers")
        elif name == "see":
            return self.see(args)
        elif name in ("account_state", "account_register", "account_identify",
                      "account_logout", "account_status"):
            result = self.body.command(name, timeout=30)
        else:
            return None, f"unknown tool: {name}"
        if not result.get("ok"):
            return None, result.get("error", "body error")
        return result, None

    # ── JSON-RPC plumbing ───────────────────────────────────────────────────

    def handle(self, msg):
        method = msg.get("method", "")
        mid = msg.get("id")
        if method == "initialize":
            return self._reply(mid, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "basis-mcp-phase0", "version": "0.1.0"},
            })
        if method in ("notifications/initialized", "notifications/cancelled"):
            return None
        if method == "ping":
            return self._reply(mid, {})
        if method == "tools/list":
            return self._reply(mid, {"tools": TOOLS})
        if method == "tools/call":
            params = msg.get("params") or {}
            result, error = self.call_tool(params.get("name", ""), params.get("arguments"))
            if error is not None:
                # Machine-readable error body (same JSON shape as success),
                # so clients do not have to parse "Error: ..." text.
                return self._reply(mid, {
                    "content": [{"type": "text", "text": json.dumps(
                        {"ok": False, "error": error}, ensure_ascii=False)}],
                    "isError": True,
                })
            image_b64 = result.pop("_image_b64", None) \
                if isinstance(result, dict) else None
            content = [{"type": "text",
                        "text": json.dumps(result, ensure_ascii=False)}]
            if image_b64:
                content.append({"type": "image", "data": image_b64,
                                "mimeType": result.get("mimeType", "image/jpeg")})
            return self._reply(mid, {"content": content, "isError": False})
        if mid is not None:
            return {
                "jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": f"method not found: {method}"},
            }
        return None

    @staticmethod
    def _reply(mid, result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def serve(self):
        out = sys.stdout
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("method") == "exit":
                break
            response = self.handle(msg)
            if response is not None:
                out.write(json.dumps(response) + "\n")
                out.flush()


def main():
    body = BotBody()
    server = McpServer(body)
    try:
        server.serve()
    finally:
        body.stop()
        log("body stopped")


if __name__ == "__main__":
    main()
