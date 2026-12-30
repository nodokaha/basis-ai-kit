// Simulation tests for the shipped MotionController (compiled together with
// the exact body-layer source file; see run-motion-tests.sh).
// Scenarios mirror the design doc: profile limits, arrival accuracy,
// rotate-to-heading, corner cutting via pure pursuit, peer governor,
// commanded stop, retarget blending, gait phase/distance sync, idle stillness.
using System;
using System.Collections.Generic;
using Basis.Network;

public static class MotionControllerTests
{
    static int _pass, _fail;
    static void Check(string name, bool ok, string detail)
    {
        if (ok) { _pass++; Console.WriteLine("PASS " + name + " " + detail); }
        else { _fail++; Console.WriteLine("FAIL " + name + " " + detail); }
    }

    sealed class Sim
    {
        public MotionController M = new MotionController();
        public float X, Y = 1f, Z, Yaw;
        public double T;
        public float MaxSpeed, MaxAccel, MaxJerkSeen, PrevAccel, PathLen;
        public float[] Peers;
        public bool BodyTurnsToTravel = true; // emulate GazeController body easing
        public void Step(double dt)
        {
            float ox = X, oy = Y, oz = Z;
            float nx, ny, nz;
            M.Step(X, Y, Z, Yaw, dt, Peers, out nx, out ny, out nz);
            X = nx; Y = ny; Z = nz; T += dt;
            PathLen += Dist(ox, oy, oz, X, Y, Z);
            MaxSpeed = Math.Max(MaxSpeed, M.SpeedMps);
            MaxAccel = Math.Max(MaxAccel, Math.Abs(M.AccelMps2));
            if (dt > 0) MaxJerkSeen = Math.Max(MaxJerkSeen,
                Math.Abs(M.AccelMps2 - PrevAccel) / (float)dt);
            PrevAccel = M.AccelMps2;
            if (BodyTurnsToTravel && M.Active)
            {
                // Body yaw eases toward travel heading (tau 1.6 s, as in body).
                float alpha = (float)(1.0 - Math.Exp(-dt / 1.6));
                Yaw += MotionController.WrapAngle(M.HeadingDeg - Yaw) * alpha;
            }
        }
        public void Run(double seconds, double dt)
        {
            double end = T + seconds;
            while (T < end && (M.Active || M.SpeedMps > 0)) Step(dt);
        }
        public static float Dist(float ax, float ay, float az, float bx, float by, float bz)
        {
            float dx = bx - ax, dy = by - ay, dz = bz - az;
            return (float)Math.Sqrt(dx * dx + dy * dy + dz * dz);
        }
    }

    public static int Main()
    {
        const double dt = 1.0 / 11.0; // body tick ~11 Hz

        // 1. Straight 5 m walk: limits, arrival accuracy, gait sync.
        {
            var s = new Sim(); s.Yaw = 0f; // facing +Z
            s.M.SetTarget(0f, 1f, 5f);
            float phaseStart = s.M.GaitPhase01;
            s.Run(30, dt);
            float err = Sim.Dist(s.X, s.Y, s.Z, 0, 1, 5);
            Check("straight_arrives", s.M.Arrived && err < 0.01f,
                "err=" + err.ToString("F3") + "m t=" + s.T.ToString("F2") + "s");
            Check("speed_limit", s.MaxSpeed <= 1.4f + 0.01f,
                "maxSpeed=" + s.MaxSpeed.ToString("F3"));
            Check("accel_limit", s.MaxAccel <= 1.0f + 0.01f,
                "maxAccel=" + s.MaxAccel.ToString("F3"));
            Check("jerk_limit", s.MaxJerkSeen <= 4.0f + 0.5f,
                "maxJerk=" + s.MaxJerkSeen.ToString("F2"));
            // Old constant-speed body: 5/1.4 = 3.57 s. Profile must be slower
            // (ramps) but not absurdly: expect roughly +1.4 s of ramps.
            Check("profile_time", s.T > 3.8 && s.T < 6.0, "t=" + s.T.ToString("F2"));
            float cycles = s.PathLen / s.M.StrideLengthM;
            float phaseDelta = (s.M.GaitPhase01 - phaseStart + 1f) % 1f;
            float expected = cycles % 1f;
            float phaseErr = Math.Abs(phaseDelta - expected);
            phaseErr = Math.Min(phaseErr, 1f - phaseErr);
            Check("gait_phase_sync", phaseErr < 0.05f,
                "path=" + s.PathLen.ToString("F2") + "m cycles=" + cycles.ToString("F2") +
                " phaseErr=" + phaseErr.ToString("F3"));
            // Idle stillness after arrival.
            float ix = s.X, iz = s.Z;
            for (int i = 0; i < 22; i++) s.Step(dt);
            Check("idle_still", s.X == ix && s.Z == iz && s.M.SpeedMps == 0f &&
                s.M.GaitAmp01 < 0.01f, "amp=" + s.M.GaitAmp01.ToString("F3"));
        }

        // 2. Short 0.5 m move: triangular profile, never near cruise.
        {
            var s = new Sim(); s.M.SetTarget(0f, 1f, 0.5f); s.Run(10, dt);
            Check("short_move", s.M.Arrived && s.MaxSpeed < 0.9f,
                "maxSpeed=" + s.MaxSpeed.ToString("F2") + " t=" + s.T.ToString("F2"));
        }

        // 3. Goal behind: rotate-to-heading keeps speed ~0 until facing travel.
        {
            var s = new Sim(); s.Yaw = 180f; // facing -Z, goal at +Z
            s.M.SetTarget(0f, 1f, 3f);
            float earlyMax = 0f;
            for (int i = 0; i < 11; i++) { s.Step(dt); earlyMax = Math.Max(earlyMax, s.M.SpeedMps); }
            s.Run(30, dt);
            Check("rotate_to_heading", earlyMax < 0.35f && s.M.Arrived,
                "earlyMaxSpeed=" + earlyMax.ToString("F2") + " t=" + s.T.ToString("F2"));
        }

        // 4. Waypoint corner: pure pursuit rounds the corner (path shorter
        // than the polyline, no full stop at the corner).
        {
            var s = new Sim();
            s.M.SetPath(new List<float[]> {
                new[] { 0f, 1f, 3f }, new[] { 3f, 1f, 3f } });
            float minCornerSpeed = float.MaxValue;
            double end = 30;
            while (s.T < end && s.M.Active)
            {
                s.Step(dt);
                if (Sim.Dist(s.X, s.Y, s.Z, 0, 1, 3) < 0.8f)
                    minCornerSpeed = Math.Min(minCornerSpeed, s.M.SpeedMps);
            }
            float err = Sim.Dist(s.X, s.Y, s.Z, 3, 1, 3);
            Check("corner_pursuit", s.M.Arrived && err < 0.05f && s.PathLen < 5.9f,
                "path=" + s.PathLen.ToString("F2") + "m (polyline 6.00) err=" + err.ToString("F3"));
            Check("corner_no_stop", minCornerSpeed > 0.2f,
                "minCornerSpeed=" + minCornerSpeed.ToString("F2"));
        }

        // 5. Peer governor: peer standing on the path slows/stops the body
        // before personal-space floor; removing the peer resumes arrival.
        {
            var s = new Sim();
            s.Peers = new[] { 0f, 2.0f }; // peer at (0,2) XZ, goal beyond
            s.M.SetTarget(0f, 1f, 4f);
            s.Run(8, dt);
            float peerDist = Sim.Dist(s.X, 0, s.Z, 0, 0, 2f);
            Check("peer_governor_stops", !s.M.Arrived && peerDist >= 0.3f && s.M.SlowedByPeer,
                "peerDist=" + peerDist.ToString("F2") + " speed=" + s.M.SpeedMps.ToString("F2"));
            s.Peers = null;
            s.Run(20, dt);
            Check("peer_governor_resumes", s.M.Arrived, "t=" + s.T.ToString("F2"));
        }

        // 6. Peer beside the path does not block.
        {
            var s = new Sim();
            s.Peers = new[] { 0.8f, 2.0f };
            s.M.SetTarget(0f, 1f, 4f);
            s.Run(20, dt);
            Check("peer_beside_ok", s.M.Arrived, "t=" + s.T.ToString("F2"));
        }

        // 6b. Inside the stop radius, moving AWAY is always allowed
        // (governor must not trap the body; 4301 rehearsal finding).
        {
            var s = new Sim();
            s.Z = 1.7f; // 0.3m from peer at (0,2): inside stop radius
            s.Peers = new[] { 0f, 2.0f };
            s.M.SetTarget(0f, 1f, -3f); // walk away, south
            s.Run(20, dt);
            Check("peer_escape_allowed", s.M.Arrived, "t=" + s.T.ToString("F2"));
        }

        // 7. Commanded stop: decelerates within profile, ends idle, not arrived.
        {
            var s = new Sim(); s.M.SetTarget(0f, 1f, 10f);
            for (int i = 0; i < 33; i++) s.Step(dt); // ~3 s, at cruise
            float speedAtStop = s.M.SpeedMps;
            float zAtStop = s.Z;
            s.M.Stop();
            s.Run(10, dt);
            float brakeDist = s.Z - zAtStop;
            Check("commanded_stop", s.M.Stopped && !s.M.Arrived && s.M.SpeedMps == 0f,
                "speedAtStop=" + speedAtStop.ToString("F2") +
                " brakeDist=" + brakeDist.ToString("F2") + "m");
            Check("stop_braking_bounded", brakeDist > 0.3f && brakeDist < 1.6f,
                "brakeDist=" + brakeDist.ToString("F2"));
        }

        // 8. Retarget mid-walk: no velocity discontinuity (blending).
        {
            var s = new Sim(); s.M.SetTarget(0f, 1f, 10f);
            for (int i = 0; i < 33; i++) s.Step(dt);
            float before = s.M.SpeedMps;
            s.M.SetTarget(5f, 1f, s.Z); // turn east
            s.Step(dt);
            float after = s.M.SpeedMps;
            s.Run(30, dt);
            Check("retarget_blend", Math.Abs(after - before) < 0.2f && s.M.Arrived,
                "before=" + before.ToString("F2") + " after=" + after.ToString("F2"));
        }

        // 9. Determinism / tick-rate robustness: 5 Hz and 30 Hz both arrive
        // with bounded overshoot past the goal.
        foreach (double rate in new[] { 5.0, 30.0 })
        {
            var s = new Sim(); s.M.SetTarget(0f, 1f, 3f);
            float maxZ = 0f;
            double d = 1.0 / rate;
            while (s.T < 30 && s.M.Active) { s.Step(d); maxZ = Math.Max(maxZ, s.Z); }
            Check("tick_rate_" + rate + "hz", s.M.Arrived && maxZ <= 3.05f,
                "maxZ=" + maxZ.ToString("F3") + " t=" + s.T.ToString("F2"));
        }

        Console.WriteLine("TOTAL " + _pass + "/" + (_pass + _fail));
        return _fail == 0 ? 0 : 1;
    }
}
