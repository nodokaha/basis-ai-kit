#!/usr/bin/env python3
"""see_describe 試作: see 画像 (JPEG) -> ローカル VLM (llama-server) -> 説明文。

接続形（2026-12-22 試作）:
  see が撮った JPEG を base64 で OpenAI 互換 /v1/chat/completions へ送り、
  説明文だけを受け取る。画像は desktop 内で完結し外部へ出ない。
  本線では MCP サーバが see の画像パスを受けてこの関数を呼ぶ
  （see_describe ツール）か、身体層と同じ desktop 上の
  判定ゲートウェイ脇に VLM を常駐させる。

前提: desktop で llama-server (Qwen3-VL-4B Q4_K_M + mmproj Q8_0) が
  127.0.0.1:18093 で起動していること（常駐化は未決定、試作のみ）。
  起動例は VLM-README.md 参照。

使い方:
  python3 see_describe.py <image.jpg> [--url http://127.0.0.1:18093]
                           [--prompt "..."] [--max-tokens 300]
"""
import argparse
import base64
import json
import sys
import time
import urllib.request

DEFAULT_PROMPT = (
    "これはVR空間の視界画像です。写っている人物・アバター、名前タグ、"
    "吹き出しや文字、背景の色や配置を、日本語で簡潔に説明してください。"
    "文字は読めたとおりに引用してください。推測はしないでください。"
)


def describe(image_path: str, url: str, prompt: str, max_tokens: int) -> dict:
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
    payload = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }
    req = urllib.request.Request(
        url.rstrip("/") + "/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read())
    latency = time.time() - t0
    text = data["choices"][0]["message"]["content"]
    return {
        "image": image_path,
        "latency_s": round(latency, 2),
        "usage": data.get("usage"),
        "timings": data.get("timings"),
        "description": text,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--url", default="http://127.0.0.1:18093")
    ap.add_argument("--prompt", default=DEFAULT_PROMPT)
    ap.add_argument("--max-tokens", type=int, default=300)
    args = ap.parse_args()
    result = describe(args.image, args.url, args.prompt, args.max_tokens)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
