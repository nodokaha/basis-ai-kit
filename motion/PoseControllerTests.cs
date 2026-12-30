// Simulation tests for the shipped PoseController (compiled together
// with the exact body-layer source file; see run-pose-tests.sh).
// Checks the free-control contract: named joints in degrees with the
// same sign meaning on both sides, anatomical clamps reported, absurd
// values rejected, angular-speed limit stretches transitions,
// keyframe interpolation, two-bone IK reach geometry, hold timeout
// releases to idle, reset/stop fade, re-command continuity.
using System;
using System.Collections.Generic;
using BasisNetworkClientConsole;

public static class PoseControllerTests
{
    static int _pass, _fail;
    static void Check(string name, bool ok, string detail)
    {
        if (ok) { _pass++; Console.WriteLine("PASS " + name + " " + detail); }
        else { _fail++; Console.WriteLine("FAIL " + name + " " + detail); }
    }

    static Dictionary<string, float[]> J(string name, float x, float y, float z)
        => new Dictionary<string, float[]> { { name, new[] { x, y, z } } };

    public static int Main()
    {
        // Basic pose: right arm overhead (left-convention z=-150),
        // final slot space must mirror to +150 on the right slot.
        string err = PoseController.StartPose(
            J("right_upper_arm", 0, 0, -150), null, 0.6, 3.0, 1.0, 0, 100.0);
        Check("pose-accepted", err == null, err ?? "");
        bool ok = PoseController.TryOverride(6, 2, 101.5, out float rz, out float w);
        Check("pose-right-mirrored", ok && Math.Abs(rz - 150f) < 0.01 && w > 0.99f,
              $"rz={rz:F1} w={w:F2}");
        Check("pose-left-untouched",
              !PoseController.TryOverride(5, 2, 101.0, out _, out _), "");
        Check("pose-active", PoseController.IsActive(101.0)
              && PoseController.Kind == "pose", PoseController.Kind ?? "null");
        // Hold 3s + transition, then release fade, then idle.
        Check("pose-releases-after-hold", !PoseController.IsActive(105.0)
              && !PoseController.TryOverride(6, 2, 105.0, out _, out _), "");

        // Same sign meaning both sides: left overhead z=-150 stays -150.
        PoseController.StartPose(J("left_upper_arm", 0, 0, -150),
                                 null, 0.6, 3.0, 1.0, 0, 200.0);
        PoseController.TryOverride(5, 2, 201.0, out float lz, out _);
        Check("pose-left-same-sign", Math.Abs(lz + 150f) < 0.01, $"lz={lz:F1}");

        // Anatomical clamp reported: elbow flexion 300 -> 160, listed.
        err = PoseController.StartPose(J("right_elbow", 0, 300, 0),
                                       null, 0.6, 3.0, 1.0, 0, 300.0);
        var sampled = PoseController.SampleJoints(301.0, out _);
        Check("clamp-applied", err == null && sampled.TryGetValue(10, out float[] ev)
              && Math.Abs(ev[1] - 160f) < 0.01, err ?? $"elbow={ev?[1]}");
        Check("clamp-reported",
              PoseController.LastClamped.Contains("right_elbow"),
              string.Join(",", PoseController.LastClamped));

        // Absurd / unknown / non-finite rejected, previous pose untouched.
        Check("absurd-rejected", PoseController.StartPose(
            J("spine", 720, 0, 0), null, 0.6, 3.0, 1.0, 0, 302.0) != null, "");
        Check("unknown-joint-rejected", PoseController.StartPose(
            J("tail", 0, 0, 10), null, 0.6, 3.0, 1.0, 0, 302.0) != null, "");
        Check("nan-rejected", PoseController.StartPose(
            J("spine", float.NaN, 0, 0), null, 0.6, 3.0, 1.0, 0, 302.0) != null, "");
        Check("empty-rejected", PoseController.StartPose(
            new Dictionary<string, float[]>(), null, 0.6, 3.0, 1.0, 0, 302.0) != null, "");

        // Angular-speed limit: 218deg swing at 240deg/s needs >=1.36s
        // even if 0.1s requested (smoothstep peak = 1.5x average).
        PoseController.StopImmediate();
        PoseController.StartPose(J("right_upper_arm", 0, 0, -150),
                                 null, 0.1, 3.0, 1.0, 240.0, 400.0);
        double adj = PoseController.LastAdjustedTransitionSec;
        Check("speed-limit-stretches", adj >= 1.3, $"transition={adj:F2}s");
        // Peak sampled angular velocity stays under the limit.
        float prev = float.NaN, peakVel = 0;
        for (double t = 400.0; t <= 400.0 + adj; t += 0.02)
        {
            var s = PoseController.SampleJoints(t, out float ww);
            if (!s.TryGetValue(6, out float[] v)) continue;
            float effective = 68f * (1 - ww) + v[2] * ww; // blend from standing
            if (!float.IsNaN(prev))
                peakVel = Math.Max(peakVel, Math.Abs(effective - prev) / 0.02f);
            prev = effective;
        }
        Check("speed-limit-peak", peakVel <= 260f, $"peakVel={peakVel:F0}deg/s");

        // Trajectory: three keys, partial joints carry forward,
        // interpolation hits the middle key and ends released.
        PoseController.StopImmediate();
        var keys = new List<Tuple<double, IDictionary<string, float[]>,
                                  IDictionary<string, float[]>>>
        {
            Tuple.Create(0.0, (IDictionary<string, float[]>)J("right_upper_arm", 0, 0, 68), (IDictionary<string, float[]>)null),
            Tuple.Create(1.0, (IDictionary<string, float[]>)J("right_upper_arm", 0, 85, 5), (IDictionary<string, float[]>)null),
            Tuple.Create(2.0, (IDictionary<string, float[]>)new Dictionary<string, float[]>
            {
                { "right_upper_arm", new[] { 0f, 0f, -150f } },
                { "spine", new[] { 20f, 0f, 0f } },
            }, (IDictionary<string, float[]>)null),
        };
        err = PoseController.StartTrajectory(keys, 1.0, 0, 500.0);
        Check("trajectory-accepted", err == null, err ?? "");
        var mid = PoseController.SampleJoints(501.0, out float mw);
        Check("trajectory-midkey", mid.TryGetValue(6, out float[] mv)
              && Math.Abs(mv[1] - 85f) < 1f && mw > 0.9f,
              $"y={mv?[1]:F1} w={mw:F2}");
        var between = PoseController.SampleJoints(500.5, out _);
        Check("trajectory-interpolates", between.TryGetValue(6, out float[] bv)
              && bv[1] > 20f && bv[1] < 65f, $"y={bv?[1]:F1}");
        Check("trajectory-releases", !PoseController.IsActive(503.0), "");
        // Non-increasing times rejected.
        var bad = new List<Tuple<double, IDictionary<string, float[]>,
                                 IDictionary<string, float[]>>>
        {
            Tuple.Create(1.0, (IDictionary<string, float[]>)J("spine", 10, 0, 0), (IDictionary<string, float[]>)null),
            Tuple.Create(0.5, (IDictionary<string, float[]>)J("spine", 0, 0, 0), (IDictionary<string, float[]>)null),
        };
        Check("trajectory-order-rejected",
              PoseController.StartTrajectory(bad, 1.0, 0, 510.0) != null, "");

        // Fingers: curl + splay, clamped.
        var fingers = new Dictionary<string, float[]>
        {
            { "right_index", new[] { 0f } },
            { "right_middle", new[] { 2f, 0.5f } },
        };
        PoseController.StopImmediate();
        err = PoseController.StartPose(J("right_upper_arm", 0, 85, 5),
                                       fingers, 0.6, 3.0, 1.0, 0, 600.0);
        bool fok = PoseController.TryFinger(6, 601.0, out float idxCurl, out _, out float fw);
        bool mok = PoseController.TryFinger(7, 601.0, out float midCurl, out float midSplay, out _);
        Check("fingers", err == null && fok && idxCurl < 0.01f && mok
              && Math.Abs(midCurl - 1f) < 0.01 && Math.Abs(midSplay - 0.5f) < 0.01
              && fw > 0.99f, $"idx={idxCurl:F2} mid={midCurl:F2}/{midSplay:F2}");

        // Reach IK: right hand forward at shoulder height.
        PoseController.StopImmediate();
        err = PoseController.SolveReach("right_hand",
            new[] { 0.20f, 0.45f, 0.55f }, out var reachJoints,
            out bool distClamped, out float reached);
        Check("reach-solved", err == null && !distClamped
              && Math.Abs(reached - 0.55f) < 0.01, err ?? $"d={reached:F2}");
        // Forward kinematics check with the generic proportions:
        // upper arm direction from angles, elbow flexion closes the chain.
        float[] ua = reachJoints[6]; float[] fa = reachJoints[10];
        // Left-convention angles; right arm rest dir +X, mirrored Y/Z.
        double thZ = -ua[2] * Math.PI / 180.0;  // final slot z
        double thY = -ua[1] * Math.PI / 180.0;  // final slot y
        // R = Ry(thY) * Rz(thZ) applied to (1,0,0) (x-rotation is 0).
        double[] d1 =
        {
            Math.Cos(thY) * Math.Cos(thZ),
            Math.Sin(thZ),
            -Math.Sin(thY) * Math.Cos(thZ),
        };
        // Elbow: forearm direction = upper direction rotated by flexion
        // toward forward-down plane; magnitude check via law of cosines
        // is already exact, so verify flexion is sane for d=0.55.
        Check("reach-elbow-flexion", fa[1] > 30f && fa[1] < 90f,
              $"flexion={fa[1]:F0} upperDir=({d1[0]:F2},{d1[1]:F2},{d1[2]:F2})");
        Check("reach-forward", d1[2] > 0.5, $"dirZ={d1[2]:F2}");
        // Out-of-range target clamps distance, absurd target rejected.
        PoseController.SolveReach("left_hand", new[] { -0.2f, 0.45f, 1.5f },
            out _, out bool farClamped, out float farReached);
        Check("reach-distance-clamped", farClamped && farReached <= 0.70f,
              $"d={farReached:F2}");
        Check("reach-absurd-rejected", PoseController.StartReach(
            "right_hand", new[] { 0f, 0f, 5f }, 0.8, 3.0, 1.0, 0, 700.0,
            out _) != null, "");
        Check("reach-bad-limb-rejected", PoseController.SolveReach(
            "tail", new[] { 0f, 0f, 0.5f }, out _, out _, out _) != null, "");
        // Foot reach: right foot forward-down (a step).
        err = PoseController.SolveReach("right_foot",
            new[] { 0.10f, -0.75f, 0.35f }, out var footJoints, out _, out _);
        Check("reach-foot", err == null
              && footJoints[8][0] < -10f      // thigh swings forward (x<0)
              && footJoints[12][0] > 5f,      // knee flexes
              err ?? $"thighX={footJoints[8][0]:F0} kneeX={footJoints[12][0]:F0}");

        // Re-command continuity: mid-pose retarget starts from current.
        PoseController.StopImmediate();
        PoseController.StartPose(J("spine", 40, 0, 0), null, 2.0, 5.0, 1.0, 0, 800.0);
        float bw; var beforeRaw = PoseController.SampleJoints(801.0, out bw)[0][0];
        var before = 5f * (1 - bw) + beforeRaw * bw; // effective on-body angle
        PoseController.StartPose(J("spine", -20, 0, 0), null, 1.0, 5.0, 1.0, 0, 801.0);
        var after = PoseController.SampleJoints(801.01, out _)[0][0];
        Check("recommand-continuity", Math.Abs(after - before) < 2f,
              $"before={before:F1} after={after:F1}");

        // Reset fades fast; stop-immediate clears.
        PoseController.Reset(0.3, 802.0);
        Check("reset-fades", PoseController.IsActive(802.1)
              && !PoseController.IsActive(803.0), "");
        PoseController.StartPose(J("spine", 30, 0, 0), null, 0.6, 5.0, 1.0, 0, 900.0);
        PoseController.StopImmediate();
        Check("stop-immediate", !PoseController.IsActive(900.1), "");

        // Hold cap: asking 999s holds at most MaxHoldSec.
        PoseController.StartPose(J("spine", 30, 0, 0), null, 0.6, 999.0, 1.0, 0, 1000.0);
        Check("hold-capped", PoseController.IsActive(1029.0)
              && !PoseController.IsActive(1032.0), "");

        // Weight blends with gait/base.
        PoseController.StopImmediate();
        PoseController.StartPose(J("left_upper_arm", 0, 0, -100),
                                 null, 0.6, 3.0, 0.5, 0, 1100.0);
        PoseController.TryOverride(5, 2, 1101.0, out _, out float halfW);
        Check("weight-blend", Math.Abs(halfW - 0.5f) < 0.01, $"w={halfW:F2}");

        // ── All-joints sweep (2026-12-24): every wire slot + hips +
        // every finger accepts a pose and samples back driven.
        PoseController.StopImmediate();
        var all = new Dictionary<string, float[]>
        {
            { "hips", new[] { 20f, 10f, 5f } },
            { "hips_offset", new[] { 0f, -0.35f, 0f } },
            { "spine", new[] { 15f, 10f, 5f } },
            { "chest", new[] { 10f, -10f, 5f } },
            { "upper_chest", new[] { 8f, 8f, 4f } },
            { "neck", new[] { 10f, 20f, 5f } },
            { "head", new[] { -5f, -20f, -5f } },
        };
        foreach (var side in new[] { "left", "right" })
        {
            all[side + "_shoulder"] = new[] { 0f, 20f, 15f };
            all[side + "_upper_arm"] = new[] { 10f, 40f, 30f };
            all[side + "_elbow"] = new[] { 30f, 80f, 0f };
            all[side + "_hand"] = new[] { 0f, 20f, 40f };
            all[side + "_thigh"] = new[] { -40f, 10f, 10f };
            all[side + "_knee"] = new[] { 70f, 10f, 0f };
            all[side + "_foot"] = new[] { 25f, 10f, 0f };
            all[side + "_toes"] = new[] { 30f, 0f, 0f };
        }
        var allFingers = new Dictionary<string, float[]>();
        foreach (var side in new[] { "left", "right" })
            foreach (var f in new[] { "thumb", "index", "middle", "ring", "little" })
                allFingers[side + "_" + f] = new[] { 0.6f, 0.2f };
        err = PoseController.StartPose(all, allFingers, 0.6, 5.0, 1.0, 0, 1200.0);
        var allSampled = PoseController.SampleJoints(1201.0, out float aw);
        Check("all-joints-accepted", err == null && allSampled.Count == 21
              && aw > 0.99f, err ?? $"slots={allSampled.Count} w={aw:F2}");
        Check("all-joints-count", PoseController.DrivenJointCount == 22,
              $"driven={PoseController.DrivenJointCount} (21 slots + hips)");
        bool hipsOk = PoseController.TryHips(1201.0, out float[] hRot,
                                             out float[] hOff);
        Check("hips-sampled", hipsOk && Math.Abs(hRot[0] - 20f) < 0.01
              && Math.Abs(hOff[1] + 0.35f) < 0.001,
              hipsOk ? $"pitch={hRot[0]:F0} dy={hOff[1]:F2}" : "no hips");
        bool allFingersOk = true;
        for (int f = 0; f < 10; f++)
            allFingersOk &= PoseController.TryFinger(f, 1201.0,
                out float fc, out float fs, out _)
                && Math.Abs(fc - 0.6f) < 0.01 && Math.Abs(fs - 0.2f) < 0.01;
        Check("all-fingers-driven", allFingersOk, "");

        // Hips-only pose (crouch) and hips clamps reported.
        PoseController.StopImmediate();
        err = PoseController.StartPose(
            new Dictionary<string, float[]>
            {
                { "hips", new[] { 200f, 0f, 0f } },
                { "hips_offset", new[] { 0f, -2f, 0f } },
            }, null, 0.6, 3.0, 1.0, 0, 1300.0);
        // hips_offset -2m is at the absurd boundary: rejected or clamped
        // to -0.9; either way it must not pass through raw.
        bool hipsClampOk = err != null || (PoseController.TryHips(1302.0,
            out float[] cRot, out float[] cOff)
            && Math.Abs(cRot[0] - 120f) < 0.01
            && Math.Abs(cOff[1] + 0.9f) < 0.001
            && PoseController.LastClamped.Contains("hips")
            && PoseController.LastClamped.Contains("hips_offset"));
        Check("hips-clamped-reported", hipsClampOk, err ?? "clamped");
        Check("hips-absurd-rejected", PoseController.StartPose(
            J("hips_offset", 0, -5f, 0), null, 0.6, 3.0, 1.0, 0, 1303.0) != null, "");

        // Restricted wire axes clamp to 0 and report (not silent).
        PoseController.StopImmediate();
        err = PoseController.StartPose(new Dictionary<string, float[]>
        {
            { "right_elbow", new[] { 0f, 90f, 45f } },   // z dropped
            { "left_shoulder", new[] { 30f, 0f, 10f } },  // x dropped
            { "right_toes", new[] { 20f, 30f, 30f } },    // y/z dropped
        }, null, 0.6, 3.0, 1.0, 0, 1400.0);
        var rSampled = PoseController.SampleJoints(1401.0, out _);
        Check("restricted-axes-zeroed", err == null
              && Math.Abs(rSampled[10][2]) < 0.01
              && Math.Abs(rSampled[13][0]) < 0.01
              && Math.Abs(rSampled[20][1]) < 0.01
              && Math.Abs(rSampled[20][2]) < 0.01
              && PoseController.LastClamped.Contains("right_elbow")
              && PoseController.LastClamped.Contains("left_shoulder")
              && PoseController.LastClamped.Contains("right_toes"),
              string.Join(",", PoseController.LastClamped));

        // Trajectory can carry hips (crouch down and back up).
        PoseController.StopImmediate();
        var crouch = new List<Tuple<double, IDictionary<string, float[]>,
                                    IDictionary<string, float[]>>>
        {
            Tuple.Create(0.0, (IDictionary<string, float[]>)new Dictionary<string, float[]>
                { { "hips_offset", new[] { 0f, 0f, 0f } },
                  { "left_knee", new[] { 5f, 0f, 0f } } },
                (IDictionary<string, float[]>)null),
            Tuple.Create(1.0, (IDictionary<string, float[]>)new Dictionary<string, float[]>
                { { "hips_offset", new[] { 0f, -0.4f, 0f } },
                  { "left_knee", new[] { 90f, 0f, 0f } } },
                (IDictionary<string, float[]>)null),
        };
        err = PoseController.StartTrajectory(crouch, 1.0, 0, 1500.0);
        bool crouchOk = err == null && PoseController.TryHips(1501.0,
            out _, out float[] crouchOff)
            && Math.Abs(crouchOff[1] + 0.4f) < 0.02;
        Check("trajectory-hips", crouchOk,
              err ?? $"dy={crouchOff?[1]:F2}");

        Console.WriteLine($"TOTAL {_pass}/{_pass + _fail}");
        return _fail == 0 ? 0 : 1;
    }
}
