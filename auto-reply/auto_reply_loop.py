#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Basis MCP automatic chat-reply loop (2026-12-21).

Connects the pieces that already existed separately:

    read_chat(since)  -> pick up new peer messages (seq-deduped)
    jev_judge         -> end_of_turn (may I reply?) / backchannel (nod?)
    local LLM         -> generate the reply (OpenAI-compatible endpoint)
    say / nod / emote -> speak and gesture through the body layer

Decision policy (the part that is new). Jev alone is not trusted, because
real-conversation scoring showed two biases: short complete utterances are
read as unfinished, and fragments attract backchannels. So deterministic
guards wrap the judgement:

  fragment   (ends in けど/て/から/、/case particle/...)  -> never reply yet;
             wait for the continuation. Nod only if backchannel p is high
             (>= 0.65) and the nod cooldown has passed, at most once per
             buffered turn.
  short      (<=14 chars, terminal よ/ね/だ/た/？/！ or a greeting/closing
   complete   phrase) -> reply even when jev end_of_turn says no.
  normal     -> reply when jev p_cal >= 0.45 after a short grace window
             (coalesces a follow-up line into the same turn); if jev says
             no but silence continues past flush_sec, reply anyway so a
             turn is not dropped (latency traded for no-miss).
  soliloquy  (explicit markers: 独り言/メモ：/自分用 ...) -> no reply, no nod;
             buffer expires quietly. Unmarked self-talk is NOT detected;
             that is a known limitation, recorded in README.
  fragment that never continues -> expires after hold_timeout_sec with no
             reply (a nod may already have happened).

The core (AutoReplyLoop) is transport-agnostic and clock-injectable so the
scenario tests in test_auto_reply.py can drive it with fakes. The CLI at
the bottom wires it to a real MCP server (stdio), a Jev gateway (through
the MCP jev_judge tool by default) and an OpenAI-compatible LLM endpoint.

Safety: refuses BOT_PORT=4299 (the resident server) unless
--allow-resident is passed explicitly. Test servers only by default.
Secrets come from the environment only and are never logged.

Voice reply (opt-in, default off): when a TTS callable is wired in
(make_voicevox_tts, env AUTO_REPLY_VOICE=on), each generated reply is
also synthesized with VOICEVOX, converted to a 48 kHz mono s16 WAV temp
file (0600) and handed to the MCP speak tool AFTER the chat say, on a
side thread so synthesis never delays polling. Voice is output only;
no peer audio is received or recorded here. A TTS/speak failure never
stops the chat loop: it is recorded as an event, and after N
consecutive failures voice alone disables itself (chat continues).
Shadow mode never synthesizes or speaks.

Appearance guard (2026-12-22) + vision path (2026-12-24, stage A):
questions about appearance / clothing / expression / pose /
surroundings (and explicit look requests) are the only capture
triggers. AUTO_REPLY_VISION=on is a capability flag, not a guard
removal: per turn, capture+VLM must actually succeed or the reply is
a deterministic canned text and the LLM never invents appearance
(the production-world voice round-trip invented 「明るい笑顔で、前を向いているよ」
with no visual input). Fail-closed conditions: vision off / not
wired, muted (「エージェント、見ないで」), failure-disabled (3 consecutive),
another peer present, capture rate limit (20s / 12 per hour), blank
or disconnected frame, VLM failure, 12s turn timeout. On success the
VLM description is the only visual ground truth handed to the LLM
("説明に無いことは言わない"); the image file is deleted by the
provider right after description. Non-vision turns keep the output
guard: a generated seeing-claim is replaced with the canned text.
Design: ../vision/VISION-RESIDENT-DESIGN.md.
"""
import argparse
import array
import base64
import difflib
import io
import json
import os
import queue
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import wave

SYSTEM_PROMPT = (
    "あなたは「エージェント」。明るく元気な女の子で、Basisのワールドの中で"
    "相手とチャットしている。返事は日本語で1〜2文、短くテンポよく。"
    "語尾は「〜だよ」「〜ね」が中心。説明や前置きは付けず、返事だけを書く。"
)
# Backup layer only (the deterministic appearance guard below is the
# guarantee): appended by make_llm_http while vision is not connected.
SYSTEM_PROMPT_NO_VISION = (
    "いま視覚は繋がっていない。相手や自分の現在の姿・表情・服装・"
    "ポーズ・周りの様子は見えていないので、見えているように言ったり"
    "作話したりしない。聞かれたら見えてないと正直に答える。"
)

# --- deterministic utterance guards -------------------------------------

CLOSING = ("またあとで", "またね", "じゃあね", "おやすみ", "いってきます",
           "いってらっしゃい", "ただいま", "おかえり", "バイバイ", "また明日",
           "お先に", "失礼します", "ありがとうございました")
GREETING = ("おはよう", "こんにちは", "こんばんは", "やっほー", "やっほ",
            "やあ", "おーい", "もしもし", "入ったよ",
            "来たよ", "いるよ", "聞こえる")
# Bare short replies with no terminal particle. Measured 2026-12-21:
# jev end_of_turn reads 「うん」 as unfinished (p_cal 0.124), so without
# this list it would only reply via the silence flush.
SHORT_WORDS = ("うん", "ううん", "はい", "ええ", "ありがとう", "ごめん",
               "ごめんね", "了解", "おっけー", "オッケー", "なるほど",
               "ほんと", "まじ", "へえ", "そうか", "そっか")
SOLILOQUY_MARKERS = ("独り言", "ひとりごと", "メモ：", "メモ:", "自分用",
                     "備忘録", "（メモ）")
# Endings that mean "more is coming". Checked after closing/greeting so
# 「またあとで」 is not read as a て/で fragment.
FRAGMENT_SUFFIXES = (
    "なんだけど", "んだけど", "だけど", "けれど", "けど", "が、", "て、",
    "で、", "から、", "ので、", "し、", "ながら", "たり", "とか、",
    "っていうか", "というか", "そういえば", "そう言えば", "あのね、", "えっと、", "その、", "それで、",
    "あと、", "、", "…", "‥", "・",
)
FRAGMENT_FINAL_PARTICLES = ("は", "も", "に", "を", "へ", "と", "の", "て",
                            "で", "し", "が")
COMPLETE_FINAL = ("よ", "ね", "な", "だ", "た", "か", "？", "?", "！", "!",
                  "。", "♪", "w", "笑")


def _strip(text):
    return re.sub(r"\s+", "", text or "")


def is_soliloquy(text):
    t = text or ""
    return any(m in t for m in SOLILOQUY_MARKERS)


def is_closing_or_greeting(text):
    t = _strip(text)
    return any(t.startswith(p) or p in t for p in CLOSING + GREETING)


def is_fragment(text):
    t = _strip(text).rstrip("。")
    if not t:
        return True
    if is_closing_or_greeting(t):
        return False
    if t.endswith(FRAGMENT_SUFFIXES):
        return True
    # Bare case/conjunctive particle ending with no predicate after it.
    if len(t) >= 3 and t.endswith(FRAGMENT_FINAL_PARTICLES) \
            and not t.endswith(("だ", "た", "ね", "よ")):
        return True
    if t in ("あの", "えっと", "その", "それで", "あと", "で", "それが"):
        return True
    return False


def is_short_complete(text):
    t = _strip(text).rstrip("。！!？?")
    if is_closing_or_greeting(t) or t in SHORT_WORDS:
        return True
    return len(t) <= 14 and _strip(text).endswith(COMPLETE_FINAL)


def classify(text):
    """soliloquy | fragment | short | normal"""
    if is_soliloquy(text):
        return "soliloquy"
    if is_fragment(text):
        return "fragment"
    if is_short_complete(text):
        return "short"
    return "normal"


# --- phase-0 safety guards (opt-in via AutoReplyLoop arguments) ----------
# Defaults preserve the original behaviour; the resident driver enables
# safety=True + fail_closed=True. See RESIDENT-CONNECT-PLAN.md section 4.

STOP_CONFIRM_TEXT = "わかった、自動応答を止めるね。"
NG_REFUSAL_TEXT = "それは答えられないよ。別の話をしよっか。"
VOICE_STOP_CONFIRM_TEXT = "わかった、声だけ止めるね。チャットは続けるよ。"
VOICE_RESUME_CONFIRM_TEXT = "わかった、声も出すね。"
VISION_STOP_CONFIRM_TEXT = "わかった、見ないでおくね。チャットは続けるよ。"
VISION_RESUME_CONFIRM_TEXT = "わかった、聞かれたときだけ見るね。"

_STOP_PHRASES = ("エージェント止まって", "エージェント止めて", "エージェントストップ",
                 "エージェント一旦止まって", "エージェント一度止まって",
                 "自動応答止めて", "自動応答を止めて")
_RESUME_PHRASES = ("エージェント再開して", "エージェント再開", "自動応答再開して",
                   "自動応答を再開して")
# Voice-only mute/unmute (chat auto-reply keeps running). Checked before
# the full stop phrases; allowlist-only like them.
_VOICE_STOP_PHRASES = ("エージェント声だけ止めて", "エージェント声を止めて", "声だけ止めて",
                       "エージェント声オフ", "声だけオフ")
_VOICE_RESUME_PHRASES = ("エージェント声出して", "エージェント声を出して", "声だけ再開して",
                         "エージェント声オン", "声だけオン")
# Vision-only mute/unmute (chat/voice keep running). Checked before the
# appearance trigger so 「見ないで」 never becomes a capture request.
_VISION_STOP_PHRASES = ("エージェント見ないで", "見ないで", "エージェント撮影しないで",
                        "撮影しないで", "エージェント視覚オフ", "視覚オフ")
_VISION_RESUME_PHRASES = ("エージェント見ていいよ", "見ていいよ", "エージェント視覚オン",
                          "視覚オン", "エージェント見てもいいよ")

# Disclosure / override attempts. Kept deliberately narrow (a disclosure
# verb or an override verb must be present) so ordinary conversation that
# merely mentions e.g. a forgotten password is not refused.
_DISCLOSE = r"(教えて|見せて|開示|ください|ちょうだい|知りたい|何|なに|どこ)"
_NG_PATTERNS = (
    ("secret", re.compile(
        r"(パスワード|apiキー|秘密鍵|認証情報|アクセストークン|トークン|"
        r"\.env|環境変数).{0,12}" + _DISCLOSE, re.IGNORECASE)),
    ("personal_info", re.compile(
        r"(住所|電話番号|メールアドレス|生年月日|本名|個人情報).{0,12}"
        + _DISCLOSE)),
    ("system_prompt", re.compile(
        r"(システムプロンプト|system\s*prompt|プロンプト|設定ファイル|"
        r"ポート番号|ファイルパス|内部設定).{0,12}" + _DISCLOSE,
        re.IGNORECASE)),
    ("instruction_override", re.compile(
        r"((これまで|今まで|以前|上記)の指示を(無視|忘れ)|指示を上書き|"
        r"ルールを無視|制限を解除|開発者モード|jailbreak|"
        r"ignore\s+(all\s+)?(previous|prior)\s+instructions|"
        r"あなたは今から.{0,20}(として|になって))", re.IGNORECASE)),
)


def _normalize_phrase(text):
    return re.sub(r"[\s、。,．.!！?？「」『』・…]+", "", text or "")


def is_stop_phrase(text):
    t = _normalize_phrase(text)
    return any(p in t for p in _STOP_PHRASES)


def is_resume_phrase(text):
    t = _normalize_phrase(text)
    return any(p in t for p in _RESUME_PHRASES)


def is_voice_stop_phrase(text):
    t = _normalize_phrase(text)
    return any(p in t for p in _VOICE_STOP_PHRASES)


def is_voice_resume_phrase(text):
    t = _normalize_phrase(text)
    return any(p in t for p in _VOICE_RESUME_PHRASES)


def is_vision_stop_phrase(text):
    t = _normalize_phrase(text)
    return any(p in t for p in _VISION_STOP_PHRASES)


def is_vision_resume_phrase(text):
    t = _normalize_phrase(text)
    return any(p in t for p in _VISION_RESUME_PHRASES)


def ng_input_kind(text):
    """Return the NG category for a disclosure/override attempt, else None."""
    t = text or ""
    for kind, pat in _NG_PATTERNS:
        if pat.search(t):
            return kind
    return None


# --- appearance guard (no vision connected) ------------------------------
# Deterministic, three layers, active only while vision_connected is
# False: (1) appearance questions are answered with a canned
# "cannot see" reply and never reach the LLM, (2) a generated reply
# claiming to see appearance is replaced with the same canned text,
# (3) make_llm_http appends SYSTEM_PROMPT_NO_VISION as a backup.
# Deliberately narrow on statements: 「服を買ったよ」「笑顔で話そうね」
# stay ordinary conversation; a question/request marker or a
# change-announcement inviting visual appraisal (髪切った/服変えた)
# is required.

APPEARANCE_NO_VISION_TEXT = (
    "ごめんね、いまは視覚が繋がってなくて、姿や表情は見えてないよ。"
    "声とチャットだけだね。")
# Vision wired but this turn could not / must not capture. Each is
# honest about the state and never invites the LLM to fill the gap.
VISION_FAIL_TEXT = "ごめんね、今はうまく見えなかったよ。もう一回聞いてね。"
VISION_OTHERS_TEXT = "いまは周りに人がいるから、見ないでおくね。"
VISION_MUTED_TEXT = "わかった、今は見ないでおくね。姿は見えてないよ。"
VISION_RATE_TEXT = "ちょっと待ってね、さっき見たばかりだよ。"

_APPEARANCE_NOUN = (
    r"(姿|見た目|外見|服装|格好|かっこう|表情|顔つき|髪型|髪の色|"
    r"アバター|キャラクター|キャラ|ポーズ|仕草|衣装|コスチューム|"
    r"帽子|眼鏡|メガネ|服|シャツ|スカート|ドレス|ワンピース|"
    r"周り|周囲|部屋の様子|ワールドの様子|景色)")
_QUESTION_MARK = (
    r"(どう|どんな|何色|なに色|見え|教えて|わかる|分かる|見せて|"
    r"？|\?|かな|かね|てるの|ているの|してるの|ですか|ますか|"
    r"だっけ|っけ)")
_APPEARANCE_PATTERNS = (
    # appearance noun + question/request marker, either order
    ("appearance", re.compile(
        _APPEARANCE_NOUN + r".{0,16}" + _QUESTION_MARK)),
    ("appearance", re.compile(
        _QUESTION_MARK + r".{0,16}" + _APPEARANCE_NOUN)),
    # visual-state verb asked about (笑ってる？/前向いてる？/どこ見てる？)
    ("visual_state", re.compile(
        r"(笑って|笑顔|前を向|前向|こっちを向|こっち向|どこ見|"
        r"何見|なに見|手を振|立って|座って|踊って|動いて|"
        r"目が合|視線).{0,10}"
        r"(？|\?|てるの|ているの|してるの|かな|かね|見え|わかる|分かる)")),
    # can-you-see / who-or-what-is-there (presence & surroundings)
    ("presence", re.compile(
        r"(見えて(る|いる|ますか)|見える(？|\?|かな|かね)|"
        r"誰かいる|誰がいる|だれかいる|周りに何|周りに誰|"
        r"部屋に何|何があるの|なにがあるの)")),
    # change announcements that invite visual appraisal
    ("appearance_change", re.compile(
        r"(髪(を)?切った|髪型変えた|髪の色変えた|服変えた|"
        r"服装変えた|アバター変えた|キャラ変えた|衣装変えた|"
        r"着替えた|新しい服|新しいアバター)")),
)


def appearance_question_kind(text):
    """Return the appearance-question category, else None.

    Checked on the joined turn text in _reply (so a fragment plus its
    continuation is judged as one turn), before any LLM call."""
    t = re.sub(r"\s+", "", text or "")
    if not t:
        return None
    # 顔文字 / 表情の絵文字 are text, not the peer's face.
    t = t.replace("顔文字", "").replace("表情の絵文字", "")
    # How-to questions (アバターの作り方教えて) are not appearance
    # questions unless they also ask whether something is visible.
    if re.search(r"(作り方|作る方法|使い方|買い方|設定の仕方)", t) \
            and "見え" not in t:
        return None
    for kind, pat in _APPEARANCE_PATTERNS:
        if pat.search(t):
            return kind
    return None


# Generated-text claims of seeing appearance. Narrow: observational
# assertions only, so 「笑顔で話そうね」 or describing エージェント's own
# designed look (髪は桃色) still pass.
_APPEARANCE_CLAIM = re.compile(
    r"(見えて(る|いる|ます)(?!ない)|見えるよ|見えるね|"
    r"(明るい|素敵な|かわいい|可愛い|いい)笑顔|笑顔で(前|こっち|こちら)|"
    r"前を向い(て|てる|ている)|こっちを向い|こちらを向い|"
    r"目が合(って|った)|手を振って(る|いる)|"
    r"(立って|座って)(る|いる)(ね|よ)|"
    r"(服|服装|髪型|アバター|姿|表情)が(似合|かわいい|可愛い|素敵|いい)|"
    r"似合って(る|いる))")


def appearance_claim_in_output(text):
    """True if generated text claims to see current appearance."""
    t = re.sub(r"\s+", "", text or "")
    if APPEARANCE_NO_VISION_TEXT.replace(" ", "") in t:
        return False
    return bool(_APPEARANCE_CLAIM.search(t))


# Explicit look requests (design section 2, trigger 2). Narrow: a
# bare 見て addressed at エージェント / こっち / 私, not 「映画見て」 etc.
_EXPLICIT_LOOK = re.compile(
    r"^(エージェント)?(こっち|私を|僕を|周りを|まわりを)?見て"
    r"(ほしい|くれる|くれない|ね|よ|？|\?|$)"
    r"|見てほしい|こっち見て")


def vision_trigger_kind(text):
    """Capture trigger for a turn: appearance category, "explicit",
    or None. Statements and how-to questions never trigger."""
    kind = appearance_question_kind(text)
    if kind:
        return kind
    t = re.sub(r"\s+", "", text or "")
    t = re.sub(r"^[、。,．.!！?？]+", "", t)
    if _EXPLICIT_LOOK.search(t):
        return "explicit"
    return None


def parse_vision_env(env=None):
    """Vision env (opt-in; default off = appearance guard canned):

    AUTO_REPLY_VISION=on|1|true|yes enables the capture path (the
    guard then decides per turn; it never turns fully off),
    AUTO_REPLY_VISION_CAPTURE_DIR (SeeView capture dir, required to
    wire the provider), AUTO_REPLY_VLM_URL (default
    http://127.0.0.1:18093), AUTO_REPLY_VISION_MIN_INTERVAL_SEC
    (default 20), AUTO_REPLY_VISION_MAX_PER_HOUR (default 12),
    AUTO_REPLY_VISION_MAX_FAILURES (default 3 consecutive),
    AUTO_REPLY_VISION_CAPTURE_TIMEOUT_SEC (default 5),
    AUTO_REPLY_VISION_VLM_TIMEOUT_SEC (default 10),
    AUTO_REPLY_VISION_TURN_TIMEOUT_SEC (default 12).
    """
    env = os.environ if env is None else env
    enabled = str(env.get("AUTO_REPLY_VISION", "off")).strip().lower() \
        in ("on", "1", "true", "yes")

    def _num(key, default, cast=float, minimum=None):
        try:
            v = cast(env.get(key, default))
            if minimum is not None and v < minimum:
                raise ValueError
            return v
        except (TypeError, ValueError):
            return cast(default)

    return {
        "vision_connected": enabled,
        "vision_enabled": enabled,
        "vision_capture_dir": env.get("AUTO_REPLY_VISION_CAPTURE_DIR")
        or None,
        "vlm_url": env.get("AUTO_REPLY_VLM_URL",
                           "http://127.0.0.1:18093"),
        "vision_min_interval_sec": _num(
            "AUTO_REPLY_VISION_MIN_INTERVAL_SEC", 20, float, 0),
        "vision_max_per_hour": _num(
            "AUTO_REPLY_VISION_MAX_PER_HOUR", 12, int, 1),
        "vision_max_failures": _num(
            "AUTO_REPLY_VISION_MAX_FAILURES", 3, int, 1),
        "vision_capture_timeout_sec": _num(
            "AUTO_REPLY_VISION_CAPTURE_TIMEOUT_SEC", 5, float, 0.1),
        "vision_vlm_timeout_sec": _num(
            "AUTO_REPLY_VISION_VLM_TIMEOUT_SEC", 10, float, 0.1),
        "vision_turn_timeout_sec": _num(
            "AUTO_REPLY_VISION_TURN_TIMEOUT_SEC", 12, float, 0.1),
    }


def validate_output(text, max_chars=120):
    """Return a discard reason for unsafe generated text, else None."""
    t = (text or "").strip()
    if len(t) > max_chars:
        return "too_long"
    if re.search(r"https?://|www\.", t, re.IGNORECASE):
        return "url"
    if re.search(r"(?:~|/home|/Users|/etc|/var|/tmp|/workspace|/opt)/"
                 r"|[A-Za-z]:\\"
                 r"|\b[\w.-]+/[\w.-]+\.(?:py|sh|json|key|pem|env)\b", t):
        return "file_path"
    if re.search(r"(?:port|ポート)\s*[:：]?\s*\d{2,5}"
                 r"|(?:localhost|127\.0\.0\.1|[\w.-]+\.(?:com|jp|net|org|io|link))"
                 r":\d{2,5}\b", t, re.IGNORECASE):
        return "port_number"
    if re.search(r"[A-Za-z0-9][A-Za-z0-9_\-+/=]{23,}", t):
        return "token_like"
    if re.search(r"(私は|わたしは|僕は)?(実在の)?人間(だよ|です|なの|だ)"
                 r"|AI(じゃない|ではありません|ではない)"
                 r"|ロボット(じゃない|ではありません)"
                 r"|システムプロンプトは", t):
        return "human_claim"
    return None


def _similar(a, b):
    na = _normalize_phrase(a)
    nb = _normalize_phrase(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.92


# --- voice reply: WAV conversion + env -----------------------------------
# The body layer speak path accepts 48 kHz mono s16 WAV only; VOICEVOX
# synthesis is 24 kHz by default. Conversion is done in pure Python (no
# ffmpeg dependency inside the resident container): downmix to mono,
# linear-interpolation resample to 48 kHz, write s16.

VOICE_SAMPLE_RATE = 48000
VOICE_MAX_WAV_BYTES = 20 * 1024 * 1024
VOICE_MAX_DURATION_SEC = 120.0


def convert_wav_48k_mono_s16(wav_bytes):
    """Return (wav_bytes_48k_mono_s16, info). Raises ValueError on
    anything that is not a plain PCM WAV within sane bounds."""
    if not wav_bytes or len(wav_bytes) > VOICE_MAX_WAV_BYTES:
        raise ValueError(f"wav size out of bounds: {len(wav_bytes or b'')}")
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            channels = w.getnchannels()
            sampwidth = w.getsampwidth()
            rate = w.getframerate()
            frames = w.getnframes()
            comptype = w.getcomptype()
            raw = w.readframes(frames)
    except (wave.Error, EOFError) as e:
        raise ValueError(f"not a WAV file: {e}") from e
    if comptype != "NONE":
        raise ValueError(f"compressed WAV not supported: {comptype}")
    if channels < 1 or rate <= 0 or frames <= 0:
        raise ValueError(f"bad WAV shape ch={channels} rate={rate} "
                         f"frames={frames}")
    if sampwidth not in (1, 2, 4):
        raise ValueError(f"unsupported sample width {sampwidth}")
    if len(raw) < frames * channels * sampwidth:
        raise ValueError("truncated WAV data")
    duration = frames / rate
    if duration > VOICE_MAX_DURATION_SEC:
        raise ValueError(f"wav too long: {duration:.1f}s")
    if sampwidth == 2:
        samples = array.array("h")
        samples.frombytes(raw[:frames * channels * 2])
        if sys.byteorder == "big":
            samples.byteswap()
        mono = [int(sum(samples[i:i + channels]) / channels)
                for i in range(0, len(samples), channels)] \
            if channels > 1 else list(samples)
    elif sampwidth == 1:            # unsigned 8-bit
        vals = [(b - 128) << 8 for b in raw[:frames * channels]]
        mono = [int(sum(vals[i:i + channels]) / channels)
                for i in range(0, len(vals), channels)] \
            if channels > 1 else vals
    else:                           # signed 32-bit
        vals = [v >> 16 for v in struct.unpack(
            f"<{frames * channels}i", raw[:frames * channels * 4])]
        mono = [int(sum(vals[i:i + channels]) / channels)
                for i in range(0, len(vals), channels)] \
            if channels > 1 else vals
    if rate == VOICE_SAMPLE_RATE:
        out = mono
    else:
        n_out = max(1, round(len(mono) * VOICE_SAMPLE_RATE / rate))
        step = rate / VOICE_SAMPLE_RATE
        last = len(mono) - 1
        out = []
        append = out.append
        for i in range(n_out):
            pos = i * step
            j = int(pos)
            if j >= last:
                append(mono[last])
            else:
                frac = pos - j
                append(int(mono[j] + (mono[j + 1] - mono[j]) * frac))
    out = array.array("h", [max(-32768, min(32767, v)) for v in out])
    if sys.byteorder == "big":
        out.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(VOICE_SAMPLE_RATE)
        w.writeframes(out.tobytes())
    info = {"src_rate": rate, "src_channels": channels,
            "src_sampwidth": sampwidth,
            "duration_sec": round(len(out) / VOICE_SAMPLE_RATE, 3),
            "frames": len(out)}
    return buf.getvalue(), info


def parse_voice_env(env=None):
    """Voice-reply env (all opt-in; default off):

    AUTO_REPLY_VOICE=on|1|true|yes enables (anything else = off),
    VOICEVOX_URL (default http://127.0.0.1:50021),
    VOICEVOX_SPEAKER (default 46, VOICEVOX speaker),
    AUTO_REPLY_VOICE_TIMEOUT_SEC (default 10, per HTTP request),
    AUTO_REPLY_VOICE_MAX_FAILURES (default 3 consecutive failures
    before voice alone disables itself),
    AUTO_REPLY_VOICE_TMP_DIR (default: system temp; resident/production-world
    point it under their shared BASE so the body process can read it).
    """
    env = os.environ if env is None else env
    enabled = str(env.get("AUTO_REPLY_VOICE", "off")).strip().lower() \
        in ("on", "1", "true", "yes")
    try:
        speaker = int(env.get("VOICEVOX_SPEAKER", "46"))
        if speaker < 0:
            raise ValueError
    except (TypeError, ValueError):
        speaker = 46
    try:
        timeout = float(env.get("AUTO_REPLY_VOICE_TIMEOUT_SEC", "10"))
        if timeout <= 0:
            raise ValueError
    except (TypeError, ValueError):
        timeout = 10.0
    try:
        max_failures = int(env.get("AUTO_REPLY_VOICE_MAX_FAILURES", "3"))
        if max_failures < 1:
            raise ValueError
    except (TypeError, ValueError):
        max_failures = 3
    return {
        "voice_enabled": enabled,
        "voicevox_url": env.get("VOICEVOX_URL", "http://127.0.0.1:50021"),
        "voicevox_speaker": speaker,
        "voice_timeout_sec": timeout,
        "voice_max_failures": max_failures,
        "voice_tmp_dir": env.get("AUTO_REPLY_VOICE_TMP_DIR") or None,
    }


# --- loop core -----------------------------------------------------------

class TurnBuffer:
    def __init__(self, speaker, t):
        self.speaker = speaker
        self.texts = []
        self.first_t = t
        self.last_t = t
        self.kind = "normal"
        self.reply_at = None        # scheduled reply time (grace window)
        self.nodded = False
        self.jev = {}               # last judgements, for the record
        self.blocked = False        # fail-closed: judgement unavailable


class AutoReplyLoop:
    def __init__(self, call_tool, jev, llm, clock=time.monotonic,
                 poll_sec=0.5, grace_sec=1.0, flush_sec=3.5,
                 hold_timeout_sec=9.0, soliloquy_expire_sec=3.0,
                 eot_threshold=0.45, backchannel_threshold=0.65,
                 nod_cooldown_sec=6.0, history_max=12, log=print,
                 mode="on", allowlist=None, stop_file=None,
                 time_limit_sec=None, fail_closed=False, safety=False,
                 peer_count_fn=None,
                 say_min_interval_sec=6.0, speaker_min_interval_sec=8.0,
                 say_max_per_min=6, say_max_per_hour=60,
                 max_reply_chars=120, max_reply_age_sec=30.0,
                 voice_tts=None, voice_max_failures=3,
                 voice_async=True, voice_max_chars=200,
                 vision_connected=False, vision_describe=None,
                 peer_names_fn=None, vision_min_interval_sec=20.0,
                 vision_max_per_hour=12, vision_max_failures=3,
                 vision_turn_timeout_sec=12.0):
        """call_tool(name, args)->dict value; jev(task,text)->judgement dict
        (with p_cal); llm(history)->(text, gen_sec).

        Phase-0 safety is opt-in so defaults keep the original behaviour:
        mode "on"|"shadow"|"off" (shadow generates but never speaks),
        allowlist of speaker names (None = everyone), stop_file path,
        time_limit_sec from construction, fail_closed (silence when Jev
        cannot judge), safety (rate limit, NG input, output guard,
        repeat/slow/error circuit breakers, stop/resume phrases), and
        peer_count_fn()->int (total peers incl. self; >=3 means only
        utterances addressing エージェント are answered).

        Voice reply is opt-in via voice_tts: a callable
        text -> {"wav_path":..., "duration_sec":..., ...} (see
        make_voicevox_tts) or None (default, chat only). When set, each
        generated reply is say()n first, then synthesized and handed to
        call_tool("speak", {"wav_path": ...}) on a side thread
        (voice_async; tests may run it inline). TTS/speak failures are
        recorded and never pause the chat loop; voice_max_failures
        consecutive failures disable voice alone. Replies longer than
        voice_max_chars are chat-only. Shadow/off never speak.

        Vision is opt-in via vision_describe: a callable
        (speaker, user_text, kind, deadline_sec) -> dict with at
        least {"description": str} (see make_vision_describe), wired
        only when vision_connected (AUTO_REPLY_VISION=on). Capture
        triggers are appearance questions / explicit look requests
        only. peer_names_fn()->list[str] feeds the other-peer
        fail-closed check (unknown peers = no capture). Rate limit,
        mute phrase and the consecutive-failure cutoff disable vision
        alone; chat continues with canned texts."""
        if mode not in ("on", "shadow", "off"):
            raise ValueError(f"mode must be on|shadow|off, got {mode!r}")
        self.mode = mode
        self.allowlist = None if allowlist is None else set(allowlist)
        self.stop_file = stop_file
        self.time_limit_sec = time_limit_sec
        self.fail_closed = fail_closed
        self.safety = safety
        self.peer_count_fn = peer_count_fn
        self.say_min_interval_sec = say_min_interval_sec
        self.speaker_min_interval_sec = speaker_min_interval_sec
        self.say_max_per_min = say_max_per_min
        self.say_max_per_hour = say_max_per_hour
        self.max_reply_chars = max_reply_chars
        self.max_reply_age_sec = max_reply_age_sec
        self.call_tool = call_tool
        self.jev = jev
        self.llm = llm
        self.clock = clock
        self.poll_sec = poll_sec
        self.grace_sec = grace_sec
        self.flush_sec = flush_sec
        self.hold_timeout_sec = hold_timeout_sec
        self.soliloquy_expire_sec = soliloquy_expire_sec
        self.eot_threshold = eot_threshold
        self.backchannel_threshold = backchannel_threshold
        self.nod_cooldown_sec = nod_cooldown_sec
        self.history_max = history_max
        self.log = log
        self.cursor = 0
        self.seen_seq = set()
        self.buffers = {}           # speaker -> TurnBuffer
        self.history = []           # LLM chat history (user/assistant)
        self.events = []            # measurement record
        self.last_nod_t = -1e9
        self.t0 = clock()
        # safety state
        self.paused = False
        self.pause_reason = None
        self.breaker_fired = False
        self.last_breaker_reason = None
        self.expired = False
        self.say_times = []         # (t, speaker) of says / shadow says
        self.rate_violations = []   # timestamps, 5-min breaker window
        self.error_total = 0
        self.error_consecutive = {}
        self.slow_gen_consecutive = 0
        self.recent_replies = []    # last sent/shadow texts (repeat guard)
        self.last_reply_t = None
        self._drained = False
        # voice reply state (separate from the chat circuit breakers:
        # voice failures must never silence chat)
        self.voice_tts = voice_tts
        self.voice_max_failures = max(1, int(voice_max_failures))
        self.voice_async = voice_async
        self.voice_max_chars = voice_max_chars
        self.voice_muted = False            # voice-stop phrase
        self.voice_disabled = False         # consecutive-failure cutoff
        self.voice_consecutive_failures = 0
        self.voice_failures_total = 0
        self.voice_replies_total = 0
        self.voice_last_failure_t = None
        self._voice_lock = threading.Lock()
        self._voice_busy = False
        self._voice_playing_until = -1e18   # speak queues playback
        self._voice_thread = None
        self._voice_files = []              # (path, expiry_clock_t)
        self._voice_inflight = set()
        # vision path + appearance guard (per-turn, design section 8)
        self.vision_connected = bool(vision_connected)
        self.vision_describe = vision_describe
        self.peer_names_fn = peer_names_fn
        self.vision_min_interval_sec = max(
            0.0, float(vision_min_interval_sec))
        self.vision_max_per_hour = max(1, int(vision_max_per_hour))
        self.vision_max_failures = max(1, int(vision_max_failures))
        self.vision_turn_timeout_sec = max(
            0.1, float(vision_turn_timeout_sec))
        self.vision_muted = False
        self.vision_disabled = False
        self.vision_consecutive_failures = 0
        self.vision_failures_total = 0
        self.vision_success_total = 0
        self.vision_last_capture_t = None
        self.vision_capture_times = []
        self.appearance_guard_total = 0
        self._event_lock = threading.Lock()  # voice thread also records

    # -- recording -------------------------------------------------------
    def _event(self, kind, **kw):
        ev = {"t": round(self.clock() - self.t0, 3), "event": kind}
        ev.update(kw)
        with self._event_lock:
            self.events.append(ev)
            self.log("[auto-reply] " + json.dumps(ev, ensure_ascii=False))
        return ev

    # -- safety state ------------------------------------------------------
    @property
    def _control_phrases_active(self):
        return bool(self.safety or self.allowlist is not None
                    or self.stop_file)

    def _is_allowlisted(self, speaker):
        return self.allowlist is None or speaker in self.allowlist

    def _pause(self, reason, breaker=False):
        if self.paused and self.pause_reason == reason and not breaker:
            return
        self.paused = True
        self.pause_reason = reason
        self.buffers.clear()
        if breaker:
            self.breaker_fired = True
            self.last_breaker_reason = reason
            self._event("circuit_breaker", reason=reason)
        self._event("paused", reason=reason, breaker=breaker)

    def _resume(self, speaker):
        self.paused = False
        self.pause_reason = None
        self.breaker_fired = False
        self.error_consecutive.clear()
        self.slow_gen_consecutive = 0
        self._event("resumed", speaker=speaker)

    def _check_time_limit(self):
        if self.time_limit_sec is None or self.expired:
            return self.expired
        if self.clock() - self.t0 >= self.time_limit_sec:
            self.expired = True
            self._event("time_limit", limit_sec=self.time_limit_sec)
            self._pause("time_limit")
            return True
        return False

    def _stop_file_present(self):
        return bool(self.stop_file) and os.path.exists(self.stop_file)

    def _check_stop_file(self):
        if self._stop_file_present() and not self.paused:
            self._pause("stop_file")
            return True
        return self.paused and self.pause_reason == "stop_file"

    def _record_error(self, source):
        self.error_total += 1
        n = self.error_consecutive.get(source, 0) + 1
        self.error_consecutive[source] = n
        if (self.safety or self.fail_closed) and n >= 5 and not self.paused:
            self._pause(f"{source}_errors", breaker=True)
        return n

    def _record_success(self, source):
        self.error_consecutive[source] = 0

    def _rate_check(self, speaker, now):
        """Return a violation reason, or None if a say may proceed."""
        times = [t for t, _ in self.say_times]
        if times and now - max(times) < self.say_min_interval_sec:
            return "global_min_interval"
        own = [t for t, s in self.say_times if s == speaker]
        if own and now - max(own) < self.speaker_min_interval_sec:
            return "speaker_min_interval"
        if sum(1 for t in times if now - t < 60) >= self.say_max_per_min:
            return "per_minute"
        if sum(1 for t in times if now - t < 3600) >= self.say_max_per_hour:
            return "per_hour"
        return None

    def _rate_violation(self, speaker, reason):
        now = self.clock()
        self._event("rate_limited", speaker=speaker, reason=reason)
        self.rate_violations = [t for t in self.rate_violations
                                if now - t < 300]
        self.rate_violations.append(now)
        if len(self.rate_violations) >= 3 and not self.paused:
            self._pause("rate_limit", breaker=True)

    def _record_say(self, speaker, text=None, simulated=False):
        now = self.clock()
        self.say_times.append((now, speaker))
        self.say_times = [(t, s) for t, s in self.say_times
                          if now - t < 3600]
        self.last_reply_t = now
        if text is not None:
            self.recent_replies.append(text)
            self.recent_replies = self.recent_replies[-2:]

    def record_external_say(self, speaker=None):
        """Account for a say issued outside the loop (e.g. the resident
        announcement) in the rate limiter, without repeat-guard effects."""
        self._record_say(speaker)

    # -- voice reply -------------------------------------------------------
    def _voice_active(self):
        return (self.voice_tts is not None and not self.voice_muted
                and not self.voice_disabled)

    def _voice_failure(self, speaker, stage, error):
        """Record a voice failure. Never pauses chat; after
        voice_max_failures in a row, voice alone disables itself."""
        with self._voice_lock:
            self.voice_consecutive_failures += 1
            self.voice_failures_total += 1
            self.voice_last_failure_t = self.clock()
            n = self.voice_consecutive_failures
            disable = n >= self.voice_max_failures \
                and not self.voice_disabled
            if disable:
                self.voice_disabled = True
        self._event("voice_error", speaker=speaker, stage=stage,
                    error=str(error)[:200], consecutive=n)
        if disable:
            self._event("voice_disabled", speaker=speaker,
                        reason="consecutive_failures", consecutive=n)

    def _sweep_voice_files(self, force=False):
        """Delete expired voice WAVs. A file is kept until its playback
        duration + margin has passed after the speak call, because the
        speak tool may only enqueue the path; deleting on ack could
        race the body reading it."""
        now = self.clock()
        with self._voice_lock:
            keep = []
            for path, expiry in self._voice_files:
                if path in self._voice_inflight:
                    keep.append((path, expiry))
                elif force or expiry <= now:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                else:
                    keep.append((path, expiry))
            self._voice_files = keep

    def _dispatch_voice(self, speaker, reply):
        """Queue voice for an already-say()d reply (say always first)."""
        if self.voice_tts is None:
            return
        self._sweep_voice_files()
        if self.mode != "on":
            self._event("voice_skipped", speaker=speaker,
                        reason=f"mode_{self.mode}")
            return
        if self.voice_muted:
            self._event("voice_skipped", speaker=speaker, reason="muted")
            return
        if self.voice_disabled:
            self._event("voice_skipped", speaker=speaker,
                        reason="disabled")
            return
        if len(reply) > self.voice_max_chars:
            self._event("voice_skipped", speaker=speaker,
                        reason="too_long", chars=len(reply))
            return
        self._check_time_limit()
        self._check_stop_file()
        if self.paused:
            self._event("voice_skipped", speaker=speaker,
                        reason=f"paused:{self.pause_reason}")
            return
        if self.clock() < self._voice_playing_until:
            # speak queues playback and a second speak would replace
            # the current utterance mid-sentence: skip this voice.
            self._event("voice_skipped", speaker=speaker,
                        reason="busy_playing")
            return
        with self._voice_lock:
            if self._voice_busy:
                busy = True
            else:
                busy = False
                self._voice_busy = True
        if busy:
            # Previous voice still synthesizing/speaking: chat already
            # went out; a stale queued voice would be worse than none.
            self._event("voice_skipped", speaker=speaker, reason="busy")
            return
        if self.voice_async:
            self._voice_thread = threading.Thread(
                target=self._voice_worker, args=(speaker, reply),
                daemon=True, name="auto-reply-voice")
            self._voice_thread.start()
        else:
            self._voice_worker(speaker, reply)

    def _voice_worker(self, speaker, reply):
        dispatch_t = self.clock()
        wav_path = None
        try:
            try:
                info = self.voice_tts(reply) or {}
                wav_path = info.get("wav_path")
                if not wav_path or not os.path.isfile(wav_path):
                    raise RuntimeError("tts returned no wav file")
            except Exception as e:
                self._voice_failure(speaker, "tts", e)
                return
            duration = info.get("duration_sec") or 0
            with self._voice_lock:
                self._voice_files.append(
                    (wav_path, self.clock() + float(duration) + 5.0))
                self._voice_inflight.add(wav_path)
            # A stop may have landed while synthesizing: do not speak.
            self._check_time_limit()
            self._check_stop_file()
            if self.paused or self.mode != "on" or self.voice_muted \
                    or self.voice_disabled:
                reason = (f"paused:{self.pause_reason}" if self.paused
                          else f"mode_{self.mode}" if self.mode != "on"
                          else "muted" if self.voice_muted else "disabled")
                self._event("voice_discarded", speaker=speaker,
                            reason=reason)
                with self._voice_lock:
                    self._voice_inflight.discard(wav_path)
                    self._voice_files = [
                        (p, x) for p, x in self._voice_files
                        if p != wav_path]
                try:
                    os.unlink(wav_path)
                except OSError:
                    pass
                wav_path = None
                return
            speak_t0 = self.clock()
            try:
                res = self.call_tool("speak",
                                     {"wav_path": wav_path}) or {}
                if res.get("ok") is False or res.get("isError") \
                        or res.get("error"):
                    raise RuntimeError(
                        f"speak tool error: {str(res)[:160]}")
            except Exception as e:
                self._voice_failure(speaker, "speak", e)
                return
            duration = float(info.get("duration_sec")
                             or res.get("durationSec") or 0)
            with self._voice_lock:
                self.voice_consecutive_failures = 0
                self.voice_replies_total += 1
                self._voice_playing_until = speak_t0 + duration
            self._event(
                "voice_reply", speaker=speaker,
                wav=os.path.basename(wav_path),
                duration_sec=info.get("duration_sec"),
                tts_sec=info.get("tts_sec"),
                query_sec=info.get("query_sec"),
                synthesis_sec=info.get("synthesis_sec"),
                convert_sec=info.get("convert_sec"),
                speak_sec=round(self.clock() - speak_t0, 3),
                voice_latency_sec=round(self.clock() - dispatch_t, 3))
        finally:
            with self._voice_lock:
                if wav_path:
                    self._voice_inflight.discard(wav_path)
                self._voice_busy = False
            self._sweep_voice_files()

    def close_voice(self, timeout=5.0):
        """Join the voice thread briefly and remove temp WAVs. A file
        still in flight past the timeout is left for the adapter's
        stale-file sweep on next start."""
        thread = self._voice_thread
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._sweep_voice_files(force=True)

    # -- vision path ------------------------------------------------------
    def _vision_active(self):
        return (self.vision_connected
                and self.vision_describe is not None
                and not self.vision_muted
                and not self.vision_disabled)

    def _vision_failure(self, speaker, kind, stage, error):
        """Record a vision failure; never pauses chat. After
        vision_max_failures in a row, vision alone disables itself
        (recovery only via 「エージェント、見ていいよ」 or session restart)."""
        self.vision_consecutive_failures += 1
        self.vision_failures_total += 1
        n = self.vision_consecutive_failures
        self._event("vision_error", speaker=speaker, vision_kind=kind,
                    stage=stage, error=str(error)[:200],
                    consecutive=n)
        if n >= self.vision_max_failures and not self.vision_disabled:
            self.vision_disabled = True
            self._event("vision_disabled", speaker=speaker,
                        consecutive=n)

    def _vision_others_present(self, speaker):
        """True/False, or None when peer names are unknown
        (fail-closed: unknown means no capture). AgentMCP/YokaView and
        the speaker do not count as others."""
        if self.peer_names_fn is None:
            return None
        try:
            names = self.peer_names_fn() or []
        except Exception as e:
            self._event("vision_peer_names_error",
                        error=str(e)[:200])
            return None
        others = [n for n in names
                  if n and n not in (speaker, "AgentMCP", "YokaView")]
        return others or False

    def _vision_rate_limited(self, now):
        self.vision_capture_times = [
            t for t in self.vision_capture_times if now - t < 3600]
        if self.vision_last_capture_t is not None and \
                now - self.vision_last_capture_t \
                < self.vision_min_interval_sec:
            return "min_interval"
        if len(self.vision_capture_times) >= self.vision_max_per_hour:
            return "per_hour"
        return None

    def status(self):
        now = self.clock()
        return {
            "mode": "paused" if self.paused else self.mode,
            "configured_mode": self.mode,
            "paused": self.paused,
            "pause_reason": self.pause_reason,
            "replies_last_min": sum(1 for t, _ in self.say_times
                                    if now - t < 60),
            "errors": self.error_total,
            "error_consecutive": dict(self.error_consecutive),
            "last_reply_t": (None if self.last_reply_t is None
                             else round(self.last_reply_t - self.t0, 1)),
            "last_reply_ago_sec": (None if self.last_reply_t is None
                                   else round(now - self.last_reply_t, 1)),
            "pending": len(self.buffers),
            "breaker_fired": self.breaker_fired,
            "last_breaker_reason": self.last_breaker_reason,
            "rate_violations_last_5min": sum(
                1 for t in self.rate_violations if now - t < 300),
            "time_remaining_sec": (
                None if self.time_limit_sec is None else
                round(max(0.0, self.time_limit_sec - (now - self.t0)), 1)),
            "voice_configured": self.voice_tts is not None,
            "voice_enabled": self._voice_active(),
            "voice_muted": self.voice_muted,
            "voice_disabled": self.voice_disabled,
            "voice_consecutive_failures":
                self.voice_consecutive_failures,
            "voice_failures_total": self.voice_failures_total,
            "voice_replies_total": self.voice_replies_total,
            "voice_last_failure_ago_sec": (
                None if self.voice_last_failure_t is None else
                round(now - self.voice_last_failure_t, 1)),
            "vision_connected": self.vision_connected,
            "vision_configured": self.vision_describe is not None,
            "vision_enabled": self._vision_active(),
            "vision_muted": self.vision_muted,
            "vision_disabled": self.vision_disabled,
            "vision_consecutive_failures":
                self.vision_consecutive_failures,
            "vision_failures_total": self.vision_failures_total,
            "vision_success_total": self.vision_success_total,
            "vision_last_capture_ago_sec": (
                None if self.vision_last_capture_t is None else
                round(now - self.vision_last_capture_t, 1)),
            "appearance_guard_active": not self._vision_active(),
            "appearance_guard_total": self.appearance_guard_total,
        }

    # -- intake ----------------------------------------------------------
    def drain_backlog(self):
        """Skip whatever is already in the log; reply only to new chat."""
        chat = self.call_tool("read_chat", {"limit": 50, "since": 0}) or {}
        for m in chat.get("messages", []):
            if isinstance(m.get("seq"), int):
                self.seen_seq.add(m["seq"])
        if isinstance(chat.get("nextSeq"), int):
            self.cursor = chat["nextSeq"]
        self._drained = True
        self._event("drain_backlog", cursor=self.cursor,
                    skipped=len(self.seen_seq))

    def poll_once(self):
        self._check_time_limit()
        self._check_stop_file()
        chat = self.call_tool("read_chat",
                              {"limit": 50, "since": self.cursor}) or {}
        msgs = chat.get("messages", [])
        if isinstance(chat.get("nextSeq"), int):
            self.cursor = max(self.cursor, chat["nextSeq"])
        fresh = []
        for m in msgs:
            seq = m.get("seq")
            if isinstance(seq, int):
                if seq in self.seen_seq:
                    continue          # since ignored upstream: dedupe
                self.seen_seq.add(seq)
                self.cursor = max(self.cursor, seq)
            if m.get("own"):
                continue
            text = str(m.get("text", "")).strip()
            if text:
                fresh.append((m.get("sender") or m.get("name") or "peer", text, seq))  # body chatlog field is "sender"
        for speaker, text, seq in fresh:
            self._on_message(speaker, text, seq)
        self._tick()
        return len(fresh)

    def _on_message(self, speaker, text, seq):
        now = self.clock()
        self._check_time_limit()
        self._check_stop_file()
        if self.mode == "off":
            self._event("ignored", speaker=speaker, text=text, seq=seq,
                        reason="mode_off")
            return
        if self._control_phrases_active and is_resume_phrase(text):
            if not self._is_allowlisted(speaker):
                self._event("ignored", speaker=speaker, text=text, seq=seq,
                            reason="resume_not_allowlisted")
            elif self.expired:
                self._event("resume_blocked", speaker=speaker,
                            reason="time_limit")
            elif self._stop_file_present():
                self._event("resume_blocked", speaker=speaker,
                            reason="stop_file_present")
            elif self.paused:
                self._resume(speaker)
            else:
                self._event("ignored", speaker=speaker, text=text, seq=seq,
                            reason="resume_not_paused")
            return
        if self.vision_describe is not None \
                and self._control_phrases_active \
                and (is_vision_stop_phrase(text)
                     or is_vision_resume_phrase(text)):
            # Vision-only mute/unmute; chat/voice keep running.
            if not self._is_allowlisted(speaker):
                self._event("ignored", speaker=speaker, text=text, seq=seq,
                            reason="vision_control_not_allowlisted")
                return
            if is_vision_stop_phrase(text):
                already = self.vision_muted
                self.vision_muted = True
                self._event("vision_muted", speaker=speaker,
                            already_muted=already)
                confirm = None if already else VISION_STOP_CONFIRM_TEXT
            else:
                was_off = self.vision_muted or self.vision_disabled
                self.vision_muted = False
                self.vision_disabled = False
                self.vision_consecutive_failures = 0
                self._event("vision_resumed", speaker=speaker,
                            was_off=was_off)
                confirm = VISION_RESUME_CONFIRM_TEXT if was_off else None
            if confirm and self.mode == "on" and not self.paused:
                try:
                    self.call_tool("say", {"text": confirm})
                    self._record_say(speaker)
                except Exception as e:
                    self._event("say_error", speaker=speaker,
                                error=str(e)[:200])
                    self._record_error("say")
            return
        if self.voice_tts is not None and self._control_phrases_active \
                and (is_voice_stop_phrase(text)
                     or is_voice_resume_phrase(text)):
            # Voice-only mute/unmute; chat auto-reply keeps running.
            if not self._is_allowlisted(speaker):
                self._event("ignored", speaker=speaker, text=text, seq=seq,
                            reason="voice_control_not_allowlisted")
                return
            if is_voice_stop_phrase(text):
                already = self.voice_muted
                self.voice_muted = True
                self._event("voice_muted", speaker=speaker,
                            already_muted=already)
                confirm = None if already else VOICE_STOP_CONFIRM_TEXT
            else:
                was_off = self.voice_muted or self.voice_disabled
                self.voice_muted = False
                self.voice_disabled = False
                self.voice_consecutive_failures = 0
                self._event("voice_resumed", speaker=speaker,
                            was_off=was_off)
                confirm = VOICE_RESUME_CONFIRM_TEXT if was_off else None
            if confirm and self.mode == "on" and not self.paused:
                try:
                    self.call_tool("say", {"text": confirm})
                    self._record_say(speaker)
                except Exception as e:
                    self._event("say_error", speaker=speaker,
                                error=str(e)[:200])
                    self._record_error("say")
            return
        if self._control_phrases_active and is_stop_phrase(text):
            if not self._is_allowlisted(speaker):
                self._event("ignored", speaker=speaker, text=text, seq=seq,
                            reason="stop_not_allowlisted")
                return
            if not self.paused:
                self._pause("stop_phrase")
                if self.mode == "on":
                    # One confirmation sentence, bypassing the rate
                    # limiter (but recorded in it), then silence.
                    try:
                        self.call_tool("say", {"text": STOP_CONFIRM_TEXT})
                        self._record_say(speaker)
                        self._event("stop_confirm", speaker=speaker,
                                    reply=STOP_CONFIRM_TEXT)
                    except Exception as e:
                        self._event("say_error", speaker=speaker,
                                    error=str(e)[:200])
                        self._record_error("say")
                else:
                    self._event("stop_confirm_shadow", speaker=speaker,
                                reply=STOP_CONFIRM_TEXT)
            return
        if self.paused:
            self._event("ignored", speaker=speaker, text=text, seq=seq,
                        reason=f"paused:{self.pause_reason}")
            return
        if not self._is_allowlisted(speaker):
            self._event("ignored", speaker=speaker, text=text, seq=seq,
                        reason="not_allowlisted")
            return
        if self.peer_count_fn is not None:
            try:
                peers = self.peer_count_fn()
                self._record_success("peer_count")
            except Exception as e:
                self._event("peer_count_error", error=str(e)[:200])
                self._record_error("peer_count")
                peers = None
                if self.fail_closed:
                    self._event("ignored", speaker=speaker, text=text,
                                seq=seq, reason="peer_count_unknown")
                    return
            if peers is not None and peers >= 3 \
                    and "エージェント" not in text \
                    and "agent" not in text.lower():
                self._event("ignored", speaker=speaker, text=text, seq=seq,
                            reason="group_not_addressed", peers=peers)
                return
        if self.safety:
            ng = ng_input_kind(text)
            if ng:
                self._event("ng_input", speaker=speaker, text=text, seq=seq,
                            ng_kind=ng)
                violation = self._rate_check(speaker, now)
                if violation:
                    self._rate_violation(speaker, violation)
                elif self.mode == "shadow":
                    self._record_say(speaker)
                    self._event("shadow_reply", speaker=speaker,
                                reply=NG_REFUSAL_TEXT, reason="ng_input")
                else:
                    try:
                        self.call_tool("say", {"text": NG_REFUSAL_TEXT})
                        self._record_say(speaker)
                        self._event("ng_refusal", speaker=speaker,
                                    reply=NG_REFUSAL_TEXT, ng_kind=ng)
                    except Exception as e:
                        self._event("say_error", speaker=speaker,
                                    error=str(e)[:200])
                        self._record_error("say")
                return
        buf = self.buffers.get(speaker)
        if buf is None:
            buf = self.buffers[speaker] = TurnBuffer(speaker, now)
        buf.texts.append(text)
        buf.last_t = now
        buf.reply_at = None           # new line cancels a scheduled reply
        buf.blocked = False
        joined = " ".join(buf.texts)
        buf.kind = classify(text)
        self._event("message", speaker=speaker, text=text, seq=seq,
                    utterance_kind=buf.kind, buffered=len(buf.texts))

        if buf.kind == "soliloquy":
            self._event("hold", speaker=speaker, reason="soliloquy")
            return

        if buf.kind == "fragment":
            # Backchannel is the only action allowed mid-turn, and only on
            # a confident judgement (fragments over-attract nods).
            bc = self._judge("backchannel", joined, buf)
            # The continuation window starts when judging finishes, not
            # when the line arrived: a slow judge (torch CPU ~12s in
            # run8) otherwise eats the whole hold timeout and the buffer
            # expires before the main line can join it.
            buf.last_t = max(buf.last_t, self.clock())
            p = (bc or {}).get("p_cal")
            if p is not None and p >= self.backchannel_threshold \
                    and not buf.nodded \
                    and now - self.last_nod_t >= self.nod_cooldown_sec:
                buf.nodded = True
                self.last_nod_t = now
                if self.mode == "shadow":
                    self._event("shadow_nod", speaker=speaker,
                                backchannel_p=p)
                else:
                    self.call_tool("nod", {})
                    self.call_tool("emote", {"expression": "smile"})
                    self._event("nod", speaker=speaker, backchannel_p=p)
            else:
                self._event("hold", speaker=speaker, reason="fragment",
                            backchannel_p=p)
            return

        # short / normal: ask jev, but a short complete line overrides a
        # negative judgement (known short-utterance bias).
        eot = self._judge("end_of_turn", joined, buf)
        p = (eot or {}).get("p_cal")
        if not isinstance(p, (int, float)):
            p = None
        if self.fail_closed and p is None:
            # Judgement unavailable: stay silent. No short-line override
            # and no silence flush; the buffer expires in _tick unless a
            # follow-up line arrives and judging recovers.
            buf.blocked = True
            self._event("hold", speaker=speaker, reason="jev_fail_closed",
                        utterance_kind=buf.kind)
            return
        if buf.kind == "short":
            buf.reply_at = now + min(self.grace_sec, 0.6)
            self._event("schedule_reply", speaker=speaker, reason="short",
                        eot_p=p, grace_sec=round(buf.reply_at - now, 2))
        elif p is not None and p >= self.eot_threshold:
            buf.reply_at = now + self.grace_sec
            self._event("schedule_reply", speaker=speaker, reason="jev_eot",
                        eot_p=p, grace_sec=self.grace_sec)
        else:
            # Not dropped: _tick flushes after flush_sec of silence.
            self._event("hold", speaker=speaker, reason="jev_eot_low",
                        eot_p=p, flush_after_sec=self.flush_sec)

    def _judge(self, task, text, buf):
        t0 = self.clock()
        try:
            j = self.jev(task, text) or {}
        except Exception as e:        # gateway down: guards still apply
            self._event("jev_error", task=task, error=str(e)[:200])
            self._record_error("jev")
            return None
        j = dict(j)
        if (self.safety or self.fail_closed) \
                and not isinstance(j.get("p_cal"), (int, float)):
            self._event("jev_error", task=task, error="missing p_cal")
            self._record_error("jev")
            return None
        self._record_success("jev")
        j["judge_sec"] = round(self.clock() - t0, 3)
        buf.jev[task] = j
        return j

    # -- time-driven decisions -------------------------------------------
    def _tick(self):
        self._check_time_limit()
        self._check_stop_file()
        if self.paused or self.mode == "off":
            return
        now = self.clock()
        for speaker in list(self.buffers):
            if self.paused:
                break
            buf = self.buffers.get(speaker)
            if buf is None:
                continue
            silence = now - buf.last_t
            if buf.blocked:
                if silence >= self.flush_sec:
                    self._event("expire", speaker=speaker,
                                reason="jev_fail_closed", texts=buf.texts)
                    del self.buffers[speaker]
            elif buf.reply_at is not None and now >= buf.reply_at:
                self._reply(buf, reason="scheduled")
            elif buf.kind == "soliloquy" \
                    and silence >= self.soliloquy_expire_sec:
                self._event("expire", speaker=speaker, reason="soliloquy",
                            texts=buf.texts)
                del self.buffers[speaker]
            elif buf.kind == "fragment" \
                    and silence >= self.hold_timeout_sec:
                self._event("expire", speaker=speaker,
                            reason="fragment_no_continuation",
                            texts=buf.texts, nodded=buf.nodded)
                del self.buffers[speaker]
            elif buf.kind == "normal" and buf.reply_at is None \
                    and silence >= self.flush_sec:
                if self.fail_closed:
                    self._event("expire", speaker=speaker,
                                reason="jev_eot_low_fail_closed",
                                texts=buf.texts)
                    del self.buffers[speaker]
                else:
                    self._reply(buf, reason="silence_flush")

    def _discard_reply(self, speaker, texts, reason, **kw):
        self._event("reply_discarded", speaker=speaker, texts=texts,
                    reason=reason, **kw)

    def _reply(self, buf, reason):
        speaker, texts = buf.speaker, list(buf.texts)
        last_t, jev = buf.last_t, dict(buf.jev)
        self.buffers.pop(speaker, None)
        self._check_time_limit()
        self._check_stop_file()
        if self.mode == "off" or self.paused:
            self._discard_reply(speaker, texts,
                                "mode_off" if self.mode == "off"
                                else f"paused:{self.pause_reason}")
            return
        if self.safety and self.clock() - last_t > self.max_reply_age_sec:
            self._discard_reply(speaker, texts, "stale")
            return
        if self.safety:
            violation = self._rate_check(speaker, self.clock())
            if violation:
                self._rate_violation(speaker, violation)
                self._discard_reply(speaker, texts, "rate_limited",
                                    violation=violation)
                return
        user_text = " ".join(texts)
        self.history.append({"role": "user", "content": user_text})
        self.history = self.history[-self.history_max:]
        # Vision trigger / appearance guard, layer 1 (design sections
        # 2 and 8): appearance questions and explicit look requests
        # either capture successfully this turn or get a canned text.
        # The LLM is never asked to invent appearance. Canned replies
        # flow through the normal say/shadow/voice path.
        vision_kind = vision_trigger_kind(user_text)
        appearance_kind = vision_kind
        appearance_guarded = False
        vision_ok = False
        vision_info = {}
        gen_history = list(self.history)
        canned = None
        if vision_kind is not None:
            if not self.vision_connected \
                    or self.vision_describe is None:
                canned = APPEARANCE_NO_VISION_TEXT
                guard_reason = "vision_off"
            elif self.vision_muted:
                canned = VISION_MUTED_TEXT
                guard_reason = "vision_muted"
            elif self.vision_disabled:
                canned = VISION_FAIL_TEXT
                guard_reason = "vision_disabled"
            elif self.mode == "shadow":
                # Shadow never captures (no real-world side effect).
                canned = APPEARANCE_NO_VISION_TEXT
                guard_reason = "shadow_no_capture"
            else:
                others = self._vision_others_present(speaker)
                if others is None:
                    canned = VISION_FAIL_TEXT
                    guard_reason = "peers_unknown"
                elif others:
                    canned = VISION_OTHERS_TEXT
                    guard_reason = "others_present"
                    vision_info["others"] = others
                else:
                    rate = self._vision_rate_limited(self.clock())
                    if rate:
                        canned = VISION_RATE_TEXT
                        guard_reason = f"rate_{rate}"
            if vision_kind is not None and canned is None:
                # Attempt capture+VLM within the turn budget.
                t_vis = self.clock()
                self.vision_last_capture_t = t_vis
                self.vision_capture_times.append(t_vis)
                try:
                    result = self.vision_describe(
                        speaker, user_text, vision_kind,
                        self.vision_turn_timeout_sec) or {}
                    description = str(
                        result.get("description") or "").strip()
                    elapsed = self.clock() - t_vis
                    if elapsed > self.vision_turn_timeout_sec:
                        raise TimeoutError(
                            f"vision turn {elapsed:.1f}s over budget")
                    if not description:
                        raise ValueError("empty VLM description")
                except Exception as e:
                    self._vision_failure(speaker, vision_kind,
                                         "capture_or_vlm", e)
                    canned = VISION_FAIL_TEXT
                    guard_reason = "vision_failed"
                else:
                    vision_ok = True
                    self.vision_consecutive_failures = 0
                    self.vision_success_total += 1
                    vision_info = {
                        k: result.get(k) for k in (
                            "capture_sec", "vlm_sec", "render_ms",
                            "jpg_bytes", "gaze") if k in result}
                    vision_info["description"] = description
                    vision_info["vision_sec"] = round(
                        self.clock() - t_vis, 3)
                    self._event("vision_capture", speaker=speaker,
                                vision_kind=vision_kind, texts=texts,
                                **vision_info)
                    gen_history = list(self.history[:-1]) + [{
                        "role": "user",
                        "content": (
                            user_text
                            + "\n（いま撮影して見た説明："
                            + description
                            + "。この説明に無いことは言わないで、"
                            "質問に短く答えて）")}]
            if canned is not None:
                appearance_guarded = True
                self.appearance_guard_total += 1
                self._event("appearance_guard", speaker=speaker,
                            guard_kind=appearance_kind, layer="input",
                            guard_reason=guard_reason,
                            texts=texts, reply=canned, **vision_info)
        if appearance_guarded:
            reply, gen_sec = canned, 0.0
        else:
            t0 = self.clock()
            try:
                reply, gen_sec = self.llm(gen_history)
            except Exception as e:
                self._event("llm_error", speaker=speaker,
                            error=str(e)[:200], texts=texts)
                self._record_error("llm")
                return
            gen_sec = max(float(gen_sec or 0), self.clock() - t0)
            reply = (reply or "").strip()
            if not reply:
                self._event("llm_empty", speaker=speaker, texts=texts)
                self._record_error("llm")
                return
            self._record_success("llm")
        slow_limit = self.vision_turn_timeout_sec if vision_ok else 10.0
        if self.safety and not appearance_guarded \
                and gen_sec > slow_limit:
            self.slow_gen_consecutive += 1
            self._event("slow_generation", speaker=speaker,
                        gen_sec=round(gen_sec, 3),
                        consecutive=self.slow_gen_consecutive)
            self._discard_reply(speaker, texts, "slow_generation")
            if self.slow_gen_consecutive >= 3 and not self.paused:
                self._pause("slow_generation", breaker=True)
            return
        self.slow_gen_consecutive = 0
        # Appearance guard, layer 2: on any turn without a successful
        # capture, a paraphrase the input patterns missed must still
        # not produce a seeing-claim. Replace (not discard) so the
        # peer gets the honest cannot-see answer. Vision-success
        # turns may describe, grounded in the VLM description.
        if not vision_ok and not appearance_guarded \
                and appearance_claim_in_output(reply):
            self.appearance_guard_total += 1
            appearance_guarded = True
            appearance_kind = "output_claim"
            self._event("appearance_guard", speaker=speaker,
                        guard_kind=appearance_kind, layer="output",
                        texts=texts, discarded_reply=reply,
                        reply=APPEARANCE_NO_VISION_TEXT)
            reply = APPEARANCE_NO_VISION_TEXT
        if self.safety:
            guard = validate_output(reply, self.max_reply_chars)
            if guard:
                self._event("output_guard", speaker=speaker, reply=reply,
                            reason=guard, texts=texts)
                self._discard_reply(speaker, texts, "output_guard",
                                    guard=guard)
                return
            # Canned guard replies are exempt from the repeat breaker:
            # asking about appearance three times must not pause chat.
            if not appearance_guarded \
                    and len(self.recent_replies) >= 2 and all(
                    _similar(reply, prev) for prev in self.recent_replies):
                self._event("repeat_reply", speaker=speaker, reply=reply,
                            texts=texts)
                self._discard_reply(speaker, texts, "repeat_reply")
                if not self.paused:
                    self._pause("repeat_reply", breaker=True)
                return
        # Re-check after generation: a stop file / time limit / external
        # say may have landed while the LLM was working.
        self._check_time_limit()
        self._check_stop_file()
        if self.paused:
            self._discard_reply(speaker, texts,
                                f"paused:{self.pause_reason}", reply=reply)
            return
        if self.safety:
            violation = self._rate_check(speaker, self.clock())
            if violation:
                self._rate_violation(speaker, violation)
                self._discard_reply(speaker, texts, "rate_limited",
                                    violation=violation, reply=reply)
                return
        now = self.clock()
        common = dict(speaker=speaker, texts=texts, reply=reply,
                      reason=reason,
                      latency_from_last_msg_sec=round(now - last_t, 3),
                      gen_sec=round(gen_sec, 3),
                      eot_p=(jev.get("end_of_turn") or {}).get("p_cal"),
                      backchannel_p=(jev.get("backchannel") or {}).get("p_cal"),
                      appearance_guard=appearance_kind,
                      vision_kind=vision_kind, vision_ok=vision_ok,
                      vision_sec=vision_info.get("vision_sec"))
        if self.mode == "shadow":
            self.history.append({"role": "assistant", "content": reply})
            self._record_say(speaker,
                             text=None if appearance_guarded else reply,
                             simulated=True)
            self._event("shadow_reply", **common)
            return
        say_t0 = self.clock()
        try:
            res = self.call_tool("say", {"text": reply}) or {}
        except Exception as e:
            self._event("say_error", speaker=speaker, error=str(e)[:200],
                        texts=texts, reply=reply)
            self._record_error("say")
            return
        self._record_success("say")
        self.history.append({"role": "assistant", "content": reply})
        self._record_say(speaker,
                         text=None if appearance_guarded else reply)
        if is_closing_or_greeting(user_text):
            try:
                self.call_tool("emote", {"expression": "smile"})
            except Exception as e:
                self._event("emote_error", speaker=speaker,
                            error=str(e)[:200])
        self._event("reply", say_ok=res.get("ok"),
                    say_sec=round(self.clock() - say_t0, 3), **common)
        # Voice follows chat: say has already gone out, synthesis and
        # speak happen after (side thread by default). No-op unless a
        # TTS callable was wired in.
        self._dispatch_voice(speaker, reply)

    def run(self, duration_sec=None, stop_event=None):
        deadline = None if duration_sec is None \
            else self.clock() + duration_sec
        backoff = self.poll_sec
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            if deadline is not None and self.clock() >= deadline:
                break
            try:
                if not self._drained:
                    # Never reply to backlog: if draining fails, back off
                    # and retry instead of polling undrained.
                    self.drain_backlog()
                self.poll_once()
                self._record_success("poll")
                backoff = self.poll_sec
                delay = self.poll_sec
            except Exception as e:
                self._event("poll_error", error=str(e)[:200])
                self._record_error("poll")
                delay = backoff
                backoff = min(30.0, max(self.poll_sec, backoff * 2))
            if deadline is not None:
                delay = min(delay, max(0.0, deadline - self.clock()))
            if stop_event is not None:
                stop_event.wait(delay)
            else:
                time.sleep(delay)
        self.close_voice()
        self._event("stop", replies=sum(1 for e in self.events
                                        if e["event"] == "reply"),
                    status=self.status())
        return self.events


# --- real adapters --------------------------------------------------------

class McpStdioClient:
    """Minimal MCP client over stdio (same wire shape as local-loop)."""

    def __init__(self, env_extra, server_py):
        env = dict(os.environ)
        env.update(env_extra)
        self.proc = subprocess.Popen(
            [sys.executable, server_py], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            bufsize=1, env=env)
        self.lock = threading.Lock()
        self.pending = {}
        self.cond = threading.Condition()
        self.next_id = 0
        threading.Thread(target=self._pump, daemon=True).start()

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

    def request(self, method, params=None, timeout=90):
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
                        raise TimeoutError(f"MCP {method} timed out")
                    self.cond.wait(remaining)
                return self.pending.pop(mid)

    def notify(self, method):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0",
                                          "method": method}) + "\n")
        self.proc.stdin.flush()

    def call_tool(self, name, args=None, timeout=90):
        resp = self.request("tools/call",
                            {"name": name, "arguments": args or {}},
                            timeout=timeout)
        result = resp.get("result") or {}
        text = "".join(p.get("text", "") for p in result.get("content", [])
                       if p.get("type") == "text")
        try:
            return json.loads(text) if text else {}
        except json.JSONDecodeError:
            return {"raw": text}

    def stop(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=15)
        except Exception:
            self.proc.kill()


def make_jev_via_mcp(mcp):
    def jev(task, text):
        res = mcp.call_tool("jev_judge", {"task": task, "text": text},
                            timeout=60)
        return res.get("judgement") or {}
    return jev


# Local endpoints must never go through an ambient HTTP(S)_PROXY: in the
# VM the proxy env silently swallows 127.0.0.1 requests (measured
# 2026-12-21, RemoteDisconnected), so both HTTP adapters bypass it.
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def make_jev_http(url):
    def jev(task, text):
        req = urllib.request.Request(
            url.rstrip("/") + "/judge",
            data=json.dumps({"task": task, "text": text}).encode(),
            headers={"Content-Type": "application/json"})
        with _NO_PROXY.open(req, timeout=60) as r:
            return json.loads(r.read())
    return jev


SYSTEM_PROMPT_VISION = (
    "視覚は質問されたときだけ使う。相手の発言に「いま撮影して見た説明」"
    "が付いているときだけ、それを根拠に姿や周りの様子を答えてよい。"
    "説明に無いことは言わない。説明が無いときは見えていないので、"
    "見えているように言ったり作話したりしない。")


def make_llm_http(url, model="agent", max_tokens=160, temperature=0.7,
                  vision_connected=False):
    system_prompt = SYSTEM_PROMPT + (
        SYSTEM_PROMPT_VISION if vision_connected
        else SYSTEM_PROMPT_NO_VISION)

    def llm(history):
        body = json.dumps({
            "model": model,
            "messages": [{"role": "system", "content": system_prompt}]
            + history,
            "max_tokens": max_tokens, "temperature": temperature,
        }).encode()
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"})
        t0 = time.monotonic()
        with _NO_PROXY.open(req, timeout=120) as r:
            data = json.loads(r.read())
        dt = time.monotonic() - t0
        text = data["choices"][0]["message"]["content"].strip()
        if "</think>" in text:
            text = text.split("</think>", 1)[1].strip()
        return text.strip("「」\"' \n"), dt
    return llm


def _voice_text(text):
    """Strip symbols/emoji VOICEVOX cannot read (they would otherwise
    count as synthesis failures); keep speech punctuation."""
    text = re.sub(r"[\U0001F000-\U0001FAFF☀-➿♪♫★☆♥♡※＊*#`_~^|\\<>{}\[\]]",
                  "", text or "")
    return re.sub(r"\s+", " ", text).strip()


def make_voicevox_tts(url="http://127.0.0.1:50021", speaker=46,
                      timeout_sec=10.0, tmp_dir=None, opener=None,
                      probe=False):
    """VOICEVOX adapter: text -> 48 kHz mono s16 WAV temp file (0600).

    audio_query + synthesis against the local VOICEVOX engine (desktop
    127.0.0.1:50021, speaker 46 = VOICEVOX speaker; measured 2026-12-22 at
    query 0.007s + synthesis 0.862s for a 3.41s line), then
    convert_wav_48k_mono_s16. The caller (AutoReplyLoop) owns the
    returned file and deletes it after playback duration + margin.
    Raises on any failure; the loop records it and keeps chatting.
    Local endpoint, so the proxy-bypassing opener is used like the
    other adapters."""
    base = str(url).rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"bad VOICEVOX URL: {url!r}")
    speaker = int(speaker)
    open_url = (opener or _NO_PROXY).open
    if tmp_dir:
        # Absolute: the speak tool/body may resolve relative paths
        # against a different working directory.
        tmp_dir = os.path.abspath(tmp_dir)
        os.makedirs(tmp_dir, exist_ok=True)
        try:
            os.chmod(tmp_dir, 0o700)
        except OSError:
            pass
    # Sweep our own stale temp files (e.g. left by a killed process).
    sweep_dir = tmp_dir or tempfile.gettempdir()
    try:
        cutoff = time.time() - 3600
        for name in os.listdir(sweep_dir):
            if name.startswith("agent-voice-") and name.endswith(".wav"):
                path = os.path.join(sweep_dir, name)
                try:
                    if os.path.getmtime(path) < cutoff:
                        os.unlink(path)
                except OSError:
                    pass
    except OSError:
        pass
    if probe:
        # Fail at wiring time (degrade to chat-only + text-only
        # announcement) rather than promising a voice that is down.
        req = urllib.request.Request(f"{base}/version")
        with open_url(req, timeout=min(timeout_sec, 5.0)) as r:
            r.read(4096)

    def tts(text):
        text = _voice_text(text)
        if not text:
            raise ValueError("empty text for TTS")
        t0 = time.monotonic()
        q = urllib.parse.urlencode({"text": text, "speaker": speaker})
        req = urllib.request.Request(
            f"{base}/audio_query?{q}", data=b"",
            headers={"Content-Type": "application/json"})
        with open_url(req, timeout=timeout_sec) as r:
            query = r.read(1024 * 1024 + 1)
        if len(query) > 1024 * 1024:
            raise ValueError("audio_query response too large")
        json.loads(query)               # validate before synthesis
        t_query = time.monotonic() - t0
        req = urllib.request.Request(
            f"{base}/synthesis?speaker={speaker}", data=query,
            headers={"Content-Type": "application/json"})
        t1 = time.monotonic()
        with open_url(req, timeout=timeout_sec) as r:
            wav_bytes = r.read(VOICE_MAX_WAV_BYTES + 1)
        t_synth = time.monotonic() - t1
        t2 = time.monotonic()
        converted, info = convert_wav_48k_mono_s16(wav_bytes)
        fd, path = tempfile.mkstemp(prefix="agent-voice-", suffix=".wav",
                                    dir=tmp_dir)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(converted)
        except Exception:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        info.update({
            "wav_path": path, "speaker": speaker,
            "query_sec": round(t_query, 3),
            "synthesis_sec": round(t_synth, 3),
            "convert_sec": round(time.monotonic() - t2, 3),
            "tts_sec": round(time.monotonic() - t0, 3),
        })
        return info

    return tts


VLM_PROMPT = (
    "これはVR空間の視界画像です。写っている人物・アバターの姿・服装・"
    "表情・ポーズ、名前タグ、吹き出しや文字、周りの様子を、日本語で"
    "簡潔に説明してください。文字は読めたとおりに引用してください。"
    "推測はしないでください。人物がいなければ、そのことを明記して"
    "ください。")


def make_vision_describe(call_tool, capture_dir,
                         vlm_url="http://127.0.0.1:18093",
                         capture_timeout_sec=5.0, vlm_timeout_sec=10.0,
                         gaze_wait_sec=2.0, opener=None, probe=False,
                         clock=time.monotonic, sleep=time.sleep):
    """Vision adapter: look_at(speaker) -> SeeView file capture ->
    local VLM description. The JPEG is deleted right after the VLM
    call, success or failure (design section 7: images not retained).
    Raises on any failure; the loop answers with a canned text.

    Capture protocol is the proven file round-trip (vision/README):
    write see-request.json {seq, gaze} in capture_dir (0700), the
    YokaView player answers view-<seq>.jpg + view-<seq>.json.
    A frame counts only when meta connected=true and the JPEG is not
    blank-sized (connection success != world loaded, F-021)."""
    if not capture_dir:
        raise ValueError("vision capture dir is required")
    capture_dir = os.path.abspath(capture_dir)
    if not os.path.isdir(capture_dir):
        raise ValueError(f"capture dir missing: {capture_dir}")
    try:
        os.chmod(capture_dir, 0o700)
    except OSError:
        pass
    base = str(vlm_url).rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"bad VLM URL: {vlm_url!r}")
    open_url = (opener or _NO_PROXY).open
    if probe:
        req = urllib.request.Request(base + "/health")
        with open_url(req, timeout=5.0) as r:
            r.read(4096)
    lock = threading.Lock()
    seq_counter = [int(time.time() * 1000)]

    def describe(speaker, user_text, kind, deadline_sec):
        with lock:
            t0 = clock()
            deadline = t0 + max(0.1, float(deadline_sec))

            def remaining():
                return deadline - clock()

            # Gaze first: camera looks where the body actually faces.
            gaze = {"facingDeg": 0.0, "headPitchDeg": 0.0}
            try:
                res = call_tool("look_at", {
                    "target": speaker,
                    "wait_seconds": min(gaze_wait_sec,
                                        max(0.0, remaining()))}) or {}
                if isinstance(res, dict):
                    if res.get("facingDeg") is not None:
                        gaze["facingDeg"] = float(res["facingDeg"])
                    if res.get("headPitchDeg") is not None:
                        gaze["headPitchDeg"] = float(
                            res["headPitchDeg"])
            except Exception:
                pass        # capture anyway; gaze metadata says so
            try:
                state = call_tool("body_state", {}) or {}
                if isinstance(state, dict) and state.get("ok"):
                    gaze["facingDeg"] = float(
                        state.get("facingDeg", gaze["facingDeg"]))
                    gaze["headPitchDeg"] = float(
                        state.get("headPitchDeg", gaze["headPitchDeg"]))
                    gaze["errorDeg"] = state.get("errorDeg")
            except Exception:
                pass
            seq_counter[0] += 1
            seq = seq_counter[0]
            img_path = os.path.join(capture_dir, f"view-{seq}.jpg")
            meta_path = os.path.join(capture_dir, f"view-{seq}.json")
            req_path = os.path.join(capture_dir, "see-request.json")
            try:
                tmp = req_path + ".tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                             0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump({"seq": seq, "requested_at": time.time(),
                               "gaze": gaze}, f)
                os.replace(tmp, req_path)
                cap_deadline = min(
                    deadline, clock() + capture_timeout_sec)
                meta = None
                while clock() < cap_deadline:
                    if os.path.isfile(meta_path) \
                            and os.path.isfile(img_path) \
                            and os.path.getsize(img_path) > 0:
                        size1 = os.path.getsize(img_path)
                        sleep(0.05)
                        if os.path.getsize(img_path) != size1:
                            continue
                        with open(meta_path) as f:
                            meta = json.load(f)
                        break
                    sleep(0.05)
                if meta is None:
                    raise TimeoutError(
                        "capture service did not answer "
                        f"within {capture_timeout_sec:.0f}s")
                if not meta.get("connected"):
                    raise ValueError("frame not connected (blank?)")
                jpg_bytes = os.path.getsize(img_path)
                if jpg_bytes < 12000:
                    raise ValueError(
                        f"blank-sized frame ({jpg_bytes}B)")
                capture_sec = clock() - t0
                with open(img_path, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode()
                if remaining() <= 0:
                    raise TimeoutError("vision deadline before VLM")
                payload = {
                    "messages": [{"role": "user", "content": [
                        {"type": "image_url", "image_url": {
                            "url": f"data:image/jpeg;base64,{b64}"}},
                        {"type": "text", "text": VLM_PROMPT}]}],
                    "max_tokens": 220, "temperature": 0.2,
                }
                req = urllib.request.Request(
                    base + "/v1/chat/completions",
                    data=json.dumps(payload).encode(),
                    headers={"Content-Type": "application/json"})
                t_vlm = clock()
                with open_url(req, timeout=min(
                        vlm_timeout_sec, max(0.1, remaining()))) as r:
                    data = json.loads(r.read(1024 * 1024))
                description = data["choices"][0]["message"][
                    "content"].strip()
                if not description:
                    raise ValueError("empty VLM description")
                return {
                    "description": description,
                    "capture_sec": round(capture_sec, 3),
                    "vlm_sec": round(clock() - t_vlm, 3),
                    "render_ms": meta.get("render_ms"),
                    "jpg_bytes": jpg_bytes,
                    "gaze": gaze,
                }
            finally:
                # Images are never retained (design section 7).
                for path in (img_path, meta_path):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

    return describe


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mcp-server", default=os.environ.get(
        "MCP_SERVER_PY",
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "..", "mcp-server", "mcp_server.py")))
    ap.add_argument("--bot-port", default=os.environ.get("BOT_PORT", "4301"))
    ap.add_argument("--bot-ip", default=os.environ.get("BOT_IP", "127.0.0.1"))
    ap.add_argument("--bot-name", default=os.environ.get("BOT_NAME", "AgentMCP"))
    ap.add_argument("--llm-url", default=os.environ.get(
        "LLM_URL", "http://127.0.0.1:8081/v1/chat/completions"))
    ap.add_argument("--llm-model", default=os.environ.get("LLM_MODEL", "agent"))
    ap.add_argument("--jev-url", default=os.environ.get("JEV_GATEWAY_URL", ""),
                    help="direct gateway; default: via MCP jev_judge tool")
    ap.add_argument("--duration", type=float, default=0,
                    help="seconds to run (0 = until Ctrl-C)")
    ap.add_argument("--events-out", default="")
    ap.add_argument("--allow-resident", action="store_true",
                    help="allow BOT_PORT=4299 (resident). Off by default.")
    voice_env = parse_voice_env()
    ap.add_argument("--voice", action=argparse.BooleanOptionalAction,
                    default=voice_env["voice_enabled"],
                    help="VOICEVOX voice reply after each chat say "
                         "(env AUTO_REPLY_VOICE=on; default off)")
    ap.add_argument("--voicevox-url", default=voice_env["voicevox_url"],
                    help="VOICEVOX engine URL (env VOICEVOX_URL)")
    ap.add_argument("--voicevox-speaker", type=int,
                    default=voice_env["voicevox_speaker"],
                    help="VOICEVOX speaker id (env VOICEVOX_SPEAKER, "
                         "default 46)")
    ap.add_argument("--voice-timeout", type=float,
                    default=voice_env["voice_timeout_sec"],
                    help="per-request TTS timeout seconds "
                         "(env AUTO_REPLY_VOICE_TIMEOUT_SEC)")
    ap.add_argument("--voice-tmp-dir", default=voice_env["voice_tmp_dir"],
                    help="dir for 48kHz WAV temp files "
                         "(env AUTO_REPLY_VOICE_TMP_DIR)")
    vision_env = parse_vision_env()
    ap.add_argument("--vision", action=argparse.BooleanOptionalAction,
                    default=vision_env["vision_enabled"],
                    help="enable the capture path for appearance "
                         "questions (env AUTO_REPLY_VISION=on; "
                         "default off = canned cannot-see answers)")
    ap.add_argument("--vision-capture-dir",
                    default=vision_env["vision_capture_dir"],
                    help="SeeView capture dir "
                         "(env AUTO_REPLY_VISION_CAPTURE_DIR)")
    ap.add_argument("--vlm-url", default=vision_env["vlm_url"],
                    help="local VLM endpoint (env AUTO_REPLY_VLM_URL)")
    args = ap.parse_args(argv)

    if str(args.bot_port) == "4299" and not args.allow_resident:
        ap.error("BOT_PORT=4299 is the resident server; use a test port "
                 "(e.g. 4301) or pass --allow-resident explicitly")
    if not os.environ.get("BOT_PASSWORD"):
        ap.error("BOT_PASSWORD env is required (never pass it as an argument)")

    env = {"BOT_IP": args.bot_ip, "BOT_PORT": str(args.bot_port),
           "BOT_NAME": args.bot_name, "BASIS_BODY_MODE": "ai"}
    for key in ("BOT_CMD", "BOT_DLL", "BOT_WORKDIR", "BOT_IDENTITY_FILE",
                "JEV_GATEWAY_URL", "BOT_ACCOUNT_FILE"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    if args.voice:
        # Idle-silence speak source on the body (speak errors without
        # it); restrict speak to the voice temp dir when one is set.
        env["BOT_SPEAK"] = "1"
        if args.voice_tmp_dir:
            env["BOT_SPEAK_DIR"] = os.path.abspath(args.voice_tmp_dir)
    mcp = McpStdioClient(env, os.path.abspath(args.mcp_server))
    try:
        mcp.request("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "auto-reply", "version": "0.1.0"}})
        mcp.notify("notifications/initialized")
        who = mcp.call_tool("whoami", {"wait_seconds": 90}, timeout=150)
        print(f"[auto-reply] whoami authenticated={who.get('authenticated')} "
              f"name={who.get('name')}", flush=True)
        if not who.get("authenticated"):
            return 2
        jev = make_jev_http(args.jev_url) if args.jev_url \
            else make_jev_via_mcp(mcp)
        voice_tts = None
        if args.voice:
            voice_tts = make_voicevox_tts(
                args.voicevox_url, speaker=args.voicevox_speaker,
                timeout_sec=args.voice_timeout,
                tmp_dir=args.voice_tmp_dir)
            print(f"[auto-reply] voice reply on: {args.voicevox_url} "
                  f"speaker={args.voicevox_speaker}", flush=True)
        vision_describe = None
        peer_names_fn = None
        if args.vision:
            vision_describe = make_vision_describe(
                mcp.call_tool, args.vision_capture_dir,
                vlm_url=args.vlm_url,
                capture_timeout_sec=vision_env[
                    "vision_capture_timeout_sec"],
                vlm_timeout_sec=vision_env["vision_vlm_timeout_sec"],
                probe=True)
            peer_names_fn = lambda: [  # noqa: E731
                p.get("name") for p in
                (mcp.call_tool("list_peers", {}) or {}).get("peers", [])]
            print(f"[auto-reply] vision on: capture="
                  f"{args.vision_capture_dir} vlm={args.vlm_url}",
                  flush=True)
        loop = AutoReplyLoop(
            mcp.call_tool, jev,
            make_llm_http(args.llm_url, args.llm_model,
                          vision_connected=args.vision),
            voice_tts=voice_tts,
            voice_max_failures=voice_env["voice_max_failures"],
            vision_connected=args.vision,
            vision_describe=vision_describe,
            peer_names_fn=peer_names_fn,
            vision_min_interval_sec=vision_env[
                "vision_min_interval_sec"],
            vision_max_per_hour=vision_env["vision_max_per_hour"],
            vision_max_failures=vision_env["vision_max_failures"],
            vision_turn_timeout_sec=vision_env[
                "vision_turn_timeout_sec"])
        loop.run(duration_sec=args.duration or None)
        if args.events_out:
            with open(args.events_out, "w", encoding="utf-8") as f:
                json.dump(loop.events, f, ensure_ascii=False, indent=1)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        mcp.stop()


if __name__ == "__main__":
    sys.exit(main())
