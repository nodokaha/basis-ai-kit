// Simulation tests for the shipped GestureController (compiled together
// with the exact body-layer source file; see run-gesture-tests.sh).
// Checks the joint-trajectory contract: envelope starts/ends at zero
// weight (no pose cuts), peak weight 1, named joints reach their targets,
// unnamed joints are untouched, oscillation actually oscillates, finger
// overrides, cancellation, and unknown names rejected.
using System;
using BasisNetworkClientConsole;

public static class GestureControllerTests
{
    static int _pass, _fail;
    static void Check(string name, bool ok, string detail)
    {
        if (ok) { _pass++; Console.WriteLine("PASS " + name + " " + detail); }
        else { _fail++; Console.WriteLine("FAIL " + name + " " + detail); }
    }

    static bool Ov(int slot, int axis, double t, out float angle, out float w)
        => GestureController.TryOverride(slot, axis, t, out angle, out w);

    public static int Main()
    {
        // Envelope shape
        Check("envelope-zero-at-start", GestureController.Envelope(0, 2.4) == 0f, "");
        Check("envelope-one-mid", Math.Abs(GestureController.Envelope(1.2, 2.4) - 1f) < 1e-6, "");
        Check("envelope-zero-after", GestureController.Envelope(2.4, 2.4) == 0f, "");
        float prev = 0f; bool mono = true;
        for (double t = 0; t <= 0.35; t += 0.01)
        {
            float w = GestureController.Envelope(t, 2.4);
            if (w < prev - 1e-6) mono = false;
            prev = w;
        }
        Check("envelope-monotonic-in", mono, "");

        // Wave: right upper arm raises, elbow oscillates, left arm untouched
        Check("wave-start", GestureController.Start("wave", 0, 100.0), "");
        Check("wave-active", GestureController.ActiveName(101.0) == "wave", "");
        bool ok = Ov(6, 2, 101.2, out float raise, out float wRaise);
        Check("wave-raise-target", ok && Math.Abs(raise - 140f) < 0.01 && wRaise > 0.99f,
              $"angle={raise:F1} w={wRaise:F2}");
        float eMin = 999, eMax = -999;
        for (double t = 100.6; t < 102.0; t += 0.02)
            if (Ov(10, 1, t, out float e, out _)) { eMin = Math.Min(eMin, e); eMax = Math.Max(eMax, e); }
        Check("wave-elbow-oscillates", eMax - eMin > 50f, $"range={eMin:F0}..{eMax:F0}");
        Check("wave-left-untouched", !Ov(5, 2, 101.2, out _, out _), "");
        Check("wave-peak", GestureController.PeakWeight > 0.99f,
              $"peak={GestureController.PeakWeight:F2}");
        Check("wave-expires", GestureController.ActiveName(103.0) == null
              && !Ov(6, 2, 103.0, out _, out _), "");
        bool fok = GestureController.TryFingerCurl(7, 101.2, out float curl, out float fw);
        Check("wave-open-hand", fok && curl < 0.1f && fw > 0.99f, $"curl={curl:F2}");
        Check("wave-left-fingers-untouched",
              !GestureController.TryFingerCurl(2, 101.2, out _, out _), "");

        // Raise hand straight up
        GestureController.Start("raise_hand", 3.0, 200.0);
        Ov(6, 2, 201.5, out float up, out _);
        Check("raise-hand-overhead", up > 155f, $"angle={up:F0}");

        // Point: arm swung forward, index extended
        GestureController.Start("point", 0, 300.0);
        Ov(6, 1, 301.0, out float yaw, out _);
        GestureController.TryFingerCurl(6, 301.0, out float idx, out _);
        GestureController.TryFingerCurl(8, 301.0, out float mid, out _);
        Check("point-forward", yaw < -75f, $"yaw={yaw:F0}");
        Check("point-index", idx < 0.05f && mid > 0.8f, $"idx={idx:F2} mid={mid:F2}");

        // Bow: spine chain flexes, arms untouched
        GestureController.Start("bow", 0, 400.0);
        Ov(0, 0, 401.1, out float spine, out _);
        Check("bow-spine", spine > 20f && !Ov(6, 2, 401.1, out _, out _), $"spine={spine:F0}");

        // Clap: both arms driven, mirrored signs
        GestureController.Start("clap", 0, 500.0);
        Ov(5, 2, 501.2, out float lz, out _);
        Ov(6, 2, 501.2, out float rz, out _);
        Check("clap-mirrored", lz > 0 && rz < 0 && Math.Abs(lz + rz) < 0.01, $"L={lz:F0} R={rz:F0}");

        // Arms up: both overhead, mirrored
        GestureController.Start("arms_up", 0, 600.0);
        Ov(5, 2, 601.0, out float luz, out _);
        Ov(6, 2, 601.0, out float ruz, out _);
        Check("arms-up", luz < -140f && ruz > 140f, $"L={luz:F0} R={ruz:F0}");

        // Kick: right leg driven
        GestureController.Start("kick", 0, 700.0);
        bool kok = Ov(8, 0, 700.6, out float leg, out float kw);
        Check("kick-leg", kok && Math.Abs(leg) > 40f && kw > 0.9f, $"leg={leg:F0} w={kw:F2}");

        // Cancel + unknown + duration clamp
        GestureController.Start("wave", 0, 800.0);
        GestureController.Stop();
        Check("cancel", GestureController.ActiveName(800.5) == null
              && !Ov(6, 2, 800.5, out _, out _), "");
        Check("unknown-rejected", !GestureController.Start("backflip", 0, 900.0), "");
        GestureController.Start("wave", 999.0, 1000.0);
        Check("duration-clamped", GestureController.ActiveName(1014.0) == "wave"
              && GestureController.ActiveName(1016.0) == null, "");

        Console.WriteLine($"== {_pass}/{_pass + _fail} PASS ==");
        return _fail == 0 ? 0 : 1;
    }
}
