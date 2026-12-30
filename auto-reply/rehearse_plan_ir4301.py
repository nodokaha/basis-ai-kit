#!/usr/bin/env python3
import json
import sys

from plan_ir import Scene, check_plan, rewrite

SCENARIOS = [
    ("announcement",
     ("seq", ("gesture", "wave"), ("speak", "owner", "エージェントだよ（AI）")),
     Scene(), True),
    ("appearance_capture_owner_only",
     ("seq", ("capture",), ("speak", "owner", "見えてるよ")),
     Scene(others_present=False), True),
    ("appearance_capture_with_others",
     ("seq", ("capture",), ("speak", "owner", "見えてるよ")),
     Scene(others_present=True), False),
    ("gesture_demo",
     ("seq", ("gesture", "wave"), ("speak", "owner", "手を振るね"),
      ("gesture", "raise_hand"), ("speak", "owner", "挙手するね"),
      ("pose", "bow"), ("speak", "owner", "お辞儀するね")),
     Scene(), True),
    ("move_owner_absent_inside",
     ("seq", ("move-to", 3.0, 3.6), ("speak", "owner", "移動したよ")),
     Scene(owner_present=False), True),
    ("move_owner_absent_outside",
     ("move-to", 30.0, 0.0),
     Scene(owner_present=False), False),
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
