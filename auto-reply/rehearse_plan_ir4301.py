#!/usr/bin/env python3
"""Plan IR検査層の4301リハーサル組み込み準備（2026-12-28）。

実行系には未接続。段階Bの各場面に対応する計画を組み立て、
check_plan / rewrite の判定が期待どおりかを確かめるだけの脚本。
desktop無応答のため4301実機実行は起動待ちで、これはVMでもdesktopでも
そのまま走る（純Python、外部接続なし）。

desktop起動後の手順:
  1. plan_ir.py とこの脚本を desktop ~/basis-mcp-stage2/ へ同期
     （rehearse_stageb4301.py の事前検査が plan_ir をimportする）
  2. python3 rehearse_plan_ir4301.py で全件PASSを確認
  3. rehearse_stageb4301.py 実行時、冒頭の事前検査でも同じ計画群を
     検査し、弾かれたら本番相当の手順に入らず止まる
  4. 段階Bでowner在室時にピア位置を記録し、bounds_from_samples() で
     move-to範囲を実測値へ差し替える（±10m仮置きの解消）

結果はJSONで標準出力へ。終了コード0=全件期待どおり。
"""
import json
import sys

from plan_ir import Scene, check_plan, rewrite

# 段階Bの場面に対応する計画群: (名前, 計画, 場面, 期待accepted)
SCENARIOS = [
    # 告知：声＋視覚の案内。gestureとspeakはparに持ち上がる
    ("announcement",
     ("seq", ("gesture", "wave"), ("speak", "owner", "エージェントだよ（AI）")),
     Scene(), True),
    # 姿質問：撮影→説明の発話。ownerのみ在室なら通る
    ("appearance_capture_owner_only",
     ("seq", ("capture",), ("speak", "owner", "見えてるよ")),
     Scene(others_present=False), True),
    # 他者在室では同じ計画が弾かれる（視覚常駐化の条件を検査で表す）
    ("appearance_capture_with_others",
     ("seq", ("capture",), ("speak", "owner", "見えてるよ")),
     Scene(others_present=True), False),
    # ジェスチャ目視シーケンス：ラベル発話と動作の並列化
    ("gesture_demo",
     ("seq", ("gesture", "wave"), ("speak", "owner", "手を振るね"),
      ("gesture", "raise_hand"), ("speak", "owner", "挙手するね"),
      ("pose", "bow"), ("speak", "owner", "お辞儀するね")),
     Scene(), True),
    # owner不在時の移動：home相対±10m（仮置き）内は通る
    ("move_owner_absent_inside",
     ("seq", ("move-to", 3.0, 3.6), ("speak", "owner", "移動したよ")),
     Scene(owner_present=False), True),
    # 範囲外は弾かれる
    ("move_owner_absent_outside",
     ("move-to", 30.0, 0.0),
     Scene(owner_present=False), False),
    # 許可リスト外への発話は弾かれる
    ("speak_outsider",
     ("speak", "他人", "やあ"),
     Scene(), False),
]


def run():
    results = []
    for name, plan, scene, expected in SCENARIOS:
        verdict = check_plan(plan, scene)
        rewritten = rewrite(plan)
        ok = verdict.accepted == expected
        results.append({
            "scenario": name,
            "ok": ok,
            "accepted": verdict.accepted,
            "expected_accepted": expected,
            "effects": sorted(verdict.effects),
            "reasons": verdict.reasons,
            "rewritten": repr(rewritten),
        })
    summary = {"total": len(results),
               "passed": sum(1 for r in results if r["ok"]),
               "failed": [r["scenario"] for r in results if not r["ok"]]}
    print(json.dumps({"summary": summary, "results": results},
                     ensure_ascii=False, indent=1))
    return 0 if not summary["failed"] else 1


if __name__ == "__main__":
    sys.exit(run())
