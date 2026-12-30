import unittest
from plan_ir import (Scene, bounds_from_samples, check_plan, effect_row,
                     rewrite)


class TestPlanIR(unittest.TestCase):
    def test_effect_row(self):
        plan = ("seq", ("move-to", 1, 2), ("par", ("gesture", "wave"), ("speak", "owner", "やあ")))
        self.assertEqual(effect_row(plan), frozenset({"locomotion", "body", "voice"}))

    def test_capture_forbidden_with_others(self):
        plan = ("seq", ("capture",))
        self.assertFalse(check_plan(plan, Scene(others_present=True)).accepted)
        self.assertTrue(check_plan(plan, Scene(others_present=False)).accepted)

    def test_move_bounds_when_owner_absent(self):
        plan = ("move-to", 100.0, 0.0)
        self.assertFalse(check_plan(plan, Scene(owner_present=False)).accepted)
        self.assertTrue(check_plan(plan, Scene(owner_present=True)).accepted)
        self.assertTrue(check_plan(("move-to", 1.0, 1.0), Scene(owner_present=False)).accepted)

    def test_speak_allowlist(self):
        self.assertTrue(check_plan(("speak", "owner", "hi"), Scene()).accepted)
        self.assertFalse(check_plan(("speak", "他人", "hi"), Scene()).accepted)

    def test_unknown_operator(self):
        v = check_plan(("seq", ("teleport", 0, 0)), Scene())
        self.assertFalse(v.accepted)
        self.assertIn("unknown", v.effects)

    def test_rewrite_pose_and_wait(self):
        plan = ("seq", ("pose", "a"), ("wait", 1), ("pose", "b"), ("gesture", "wave"))
        self.assertEqual(rewrite(plan), ("seq", ("pose", "b"), ("gesture", "wave")))


class TestParLifting(unittest.TestCase):
    def test_gesture_speak_lifted(self):
        plan = ("seq", ("gesture", "wave"), ("speak", "owner", "やあ"))
        self.assertEqual(rewrite(plan),
                         ("par", ("gesture", "wave"), ("speak", "owner", "やあ")))

    def test_speak_gesture_lifted(self):
        plan = ("seq", ("speak", "owner", "やあ"), ("gesture", "wave"))
        self.assertEqual(rewrite(plan),
                         ("par", ("speak", "owner", "やあ"), ("gesture", "wave")))

    def test_pose_speak_lifted(self):
        plan = ("seq", ("move-to", 1, 2), ("pose", "bow"),
                ("speak", "owner", "どうも"))
        self.assertEqual(rewrite(plan),
                         ("seq", ("move-to", 1, 2),
                          ("par", ("pose", "bow"), ("speak", "owner", "どうも"))))

    def test_body_body_not_lifted(self):
        plan = ("seq", ("gesture", "wave"), ("pose", "bow"))
        self.assertEqual(rewrite(plan), plan)

    def test_move_and_capture_not_lifted(self):
        # locomotion/visionはタイミング意味論未確定のため保守側
        for plan in [("seq", ("move-to", 1, 2), ("speak", "owner", "x")),
                     ("seq", ("capture",), ("speak", "owner", "x")),
                     ("seq", ("gesture", "wave"), ("capture",))]:
            self.assertEqual(rewrite(plan), plan)

    def test_triple_only_one_pair_lifts(self):
        # gesture+speakがparに、poseはbody競合でseqに残る
        plan = ("seq", ("gesture", "wave"), ("speak", "owner", "x"),
                ("pose", "bow"))
        self.assertEqual(rewrite(plan),
                         ("seq", ("par", ("gesture", "wave"),
                                  ("speak", "owner", "x")),
                          ("pose", "bow")))

    def test_flatten_and_unwrap(self):
        plan = ("seq", ("seq", ("gesture", "wave")), ("wait", 1))
        self.assertEqual(rewrite(plan), ("gesture", "wave"))
        plan = ("par", ("par", ("gesture", "wave"), ("speak", "owner", "x")),
                ("capture",))
        self.assertEqual(rewrite(plan),
                         ("par", ("gesture", "wave"), ("speak", "owner", "x"),
                          ("capture",)))

    def test_rewrite_idempotent_and_effect_preserving(self):
        plans = [
            ("seq", ("move-to", 1, 2), ("gesture", "wave"),
             ("speak", "owner", "x"), ("pose", "a"), ("wait", 2),
             ("pose", "b"), ("capture",)),
            ("seq", ("pose", "a"), ("speak", "owner", "x"),
             ("gesture", "wave"), ("speak", "owner", "y")),
        ]
        for plan in plans:
            once = rewrite(plan)
            self.assertEqual(rewrite(once), once)
            self.assertEqual(effect_row(once), effect_row(plan))


class TestMoveBounds(unittest.TestCase):
    def test_bounds_relative_to_home(self):
        scene = Scene(owner_present=False, home=(100.0, 50.0),
                      move_bounds=(-5.0, 5.0, -5.0, 5.0))
        self.assertTrue(check_plan(("move-to", 104.0, 47.0), scene).accepted)
        self.assertFalse(check_plan(("move-to", 106.0, 50.0), scene).accepted)
        # 絶対座標が小さくてもhomeから遠ければ範囲外
        self.assertFalse(check_plan(("move-to", 0.0, 0.0), scene).accepted)

    def test_bounds_from_samples(self):
        home, bounds = bounds_from_samples(
            [(10.0, 20.0), (13.0, 18.0), (9.0, 24.0)], margin=1.0)
        self.assertEqual(home, (10.0, 20.0))
        self.assertEqual(bounds, (-2.0, 4.0, -3.0, 5.0))
        scene = Scene(owner_present=False, home=home, move_bounds=bounds)
        self.assertTrue(check_plan(("move-to", 13.5, 24.5), scene).accepted)
        self.assertFalse(check_plan(("move-to", 15.0, 20.0), scene).accepted)

    def test_bounds_from_samples_empty(self):
        with self.assertRaises(ValueError):
            bounds_from_samples([])


if __name__ == "__main__":
    unittest.main(verbosity=2)
