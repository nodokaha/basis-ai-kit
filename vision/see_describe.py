#!/usr/bin/env python3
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
