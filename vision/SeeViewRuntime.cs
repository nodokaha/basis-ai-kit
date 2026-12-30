using UnityEngine;
using System;
using System.IO;
using Basis.Scripts.Networking;

// Working-copy only: runtime (player) version of the MCP `see` capture
// service. Editor original: mcp-phase0/vision/SeeView.cs (Assets/Editor).
// This version has no Editor API dependency, so it ships in a standalone
// Linux player: it auto-connects as an observer peer, watches
// see-request.json in the capture directory, and answers with
// view-<seq>.jpg + view-<seq>.json (first-person RenderTexture capture
// along the body layer's gaze direction, same protocol as the editor
// version; see vision/README.md). It also drops view-auto-<n>.jpg on an
// interval and keeps see-status.json / seeview-results.txt in the capture
// directory. Touching a file named "see-quit" in the capture directory
// shuts the player down cleanly.
//
// Configuration (command-line arg wins over environment variable):
//   --see-server=ws://host:port   SEE_SERVER_URL   (default ws://127.0.0.1:14499)
//        A ws:// or wss:// URL selects the websocket stack; a plain
//        host[:port] selects litenetlib (UDP) unless overridden.
//   --see-port=N                  SEE_SERVER_PORT  (overrides URL port)
//   --see-stack=websocket|litenetlib  SEE_NETWORK_STACK
//   --see-name=YokaView           SEE_DISPLAY_NAME (default YokaView)
//   --see-password-file=PATH      SEE_PASSWORD_FILE (preferred; file is
//        read once, trailing newline trimmed, never logged)
//                                  SEE_PASSWORD / REC_SERVER_PASSWORD (env only)
//   --see-capture-dir=PATH        SEE_CAPTURE_DIR  (default ./see-capture)
//   --see-target=AgentMCP          SEE_TARGET_NAME  (peer whose head the
//        camera sits at; default AgentMCP)
//   --see-connect=0|1             SEE_CONNECT      (default 1; 0 = capture
//        only, no server connection)
//   --see-reconnect=0|1           SEE_RECONNECT    (default 0; retry Connect
//        every SEE_CONNECT_TIMEOUT seconds while not connected)
//   --see-serve-seconds=N         SEE_SERVE_SECONDS (default 0 = run until
//        see-quit; >0 quits after N seconds, for smoke tests)
//   --see-auto-seconds=N          SEE_AUTO_SECONDS (default 10; 0 = off)
//   --see-width=N --see-height=N  SEE_WIDTH / SEE_HEIGHT (default 1280x720)
//   --see-disable                 SEE_DISABLE=1    (do not start at all)
//
// In the Editor this stays inert unless SEE_RUNTIME=1 / --see-runtime is
// given, so Editor Play with the editor SeeView does not double-connect.
public sealed class SeeViewRuntime : MonoBehaviour
{
    sealed class Config
    {
        public string Server = "ws://127.0.0.1:14499";
        public int PortOverride = -1;
        public string Stack = "";
        public string DisplayName = "YokaView";
        public string PasswordFile = "";
        public string CaptureDir = "";
        public string TargetName = "AgentMCP";
        public bool Connect = true;
        public bool Reconnect = false;
        public double ConnectTimeout = 120;
        public double ServeSeconds = 0;
        public double AutoSeconds = 10;
        public int Width = 1280;
        public int Height = 720;
        // CameraMode "first" (default, eye of target) or "third":
        // camera at target + CameraOffset (world axes), looking at the
        // target's mid-body. Third person exists so recordings can show
        // the target avatar itself (e.g. gait checks); see stays first.
        public string CameraMode = "first";
        public Vector3 CameraOffset = new Vector3(3.2f, 1.4f, -3.2f);
    }

    Config cfg;
    readonly System.Diagnostics.Stopwatch clock = new System.Diagnostics.Stopwatch();
    readonly System.Collections.Generic.List<string> lines =
        new System.Collections.Generic.List<string>();
    string resultsPath;
    bool connectAttempted, nameApplied, wasConnected;
    double connectAttemptAt, lastAuto = -1e9, lastPoll, lastStatus, lastDiag;
    double lastCaptureFailRecord = -1e9, lastRequestAttempt = -1e9;
    long lastSeq = -1;
    int served, autoIndex;
    float lastFacingDeg, lastPitchDeg;
    bool hasGaze;
    RenderTexture rt;
    Texture2D tex;

    [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.AfterSceneLoad)]
    static void Bootstrap()
    {
        if (EnvFlag("SEE_DISABLE") || HasArg("--see-disable")) return;
        if (Application.isEditor && !EnvFlag("SEE_RUNTIME") && !HasArg("--see-runtime"))
            return;
        var go = new GameObject("SeeViewRuntime");
        DontDestroyOnLoad(go);
        go.AddComponent<SeeViewRuntime>();
    }

    static bool EnvFlag(string name)
    {
        string v = Environment.GetEnvironmentVariable(name);
        return v == "1" || string.Equals(v, "true", StringComparison.OrdinalIgnoreCase);
    }

    static bool HasArg(string flag)
    {
        foreach (string a in Environment.GetCommandLineArgs())
            if (string.Equals(a, flag, StringComparison.OrdinalIgnoreCase)) return true;
        return false;
    }

    static string ArgValue(string name)
    {
        string prefix = name + "=";
        foreach (string a in Environment.GetCommandLineArgs())
            if (a.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                return a.Substring(prefix.Length);
        return null;
    }

    static string Opt(string argName, string envName, string fallback)
    {
        string v = ArgValue(argName);
        if (!string.IsNullOrEmpty(v)) return v;
        v = Environment.GetEnvironmentVariable(envName);
        return string.IsNullOrEmpty(v) ? fallback : v;
    }

    static bool OptBool(string argName, string envName, bool fallback)
    {
        string v = Opt(argName, envName, null);
        if (v == null) return fallback;
        return v == "1" || string.Equals(v, "true", StringComparison.OrdinalIgnoreCase);
    }

    static double OptDouble(string argName, string envName, double fallback)
    {
        string v = Opt(argName, envName, null);
        return v != null && double.TryParse(v,
            System.Globalization.NumberStyles.Float,
            System.Globalization.CultureInfo.InvariantCulture, out double d)
            ? d : fallback;
    }

    static Vector3 ParseOffset(string v)
    {
        var fallback = new Vector3(3.2f, 1.4f, -3.2f);
        if (string.IsNullOrEmpty(v)) return fallback;
        string[] parts = v.Split(',');
        if (parts.Length != 3) return fallback;
        var ci = System.Globalization.CultureInfo.InvariantCulture;
        if (float.TryParse(parts[0], System.Globalization.NumberStyles.Float, ci, out float x) &&
            float.TryParse(parts[1], System.Globalization.NumberStyles.Float, ci, out float y) &&
            float.TryParse(parts[2], System.Globalization.NumberStyles.Float, ci, out float z))
            return new Vector3(x, y, z);
        return fallback;
    }

    static int OptInt(string argName, string envName, int fallback)
    {
        string v = Opt(argName, envName, null);
        return v != null && int.TryParse(v, out int i) ? i : fallback;
    }

    void Awake()
    {
        cfg = new Config
        {
            Server = Opt("--see-server", "SEE_SERVER_URL", "ws://127.0.0.1:14499"),
            PortOverride = OptInt("--see-port", "SEE_SERVER_PORT", -1),
            Stack = Opt("--see-stack", "SEE_NETWORK_STACK", ""),
            DisplayName = Opt("--see-name", "SEE_DISPLAY_NAME", "YokaView"),
            PasswordFile = Opt("--see-password-file", "SEE_PASSWORD_FILE", ""),
            CaptureDir = Opt("--see-capture-dir", "SEE_CAPTURE_DIR", ""),
            TargetName = Opt("--see-target", "SEE_TARGET_NAME", "AgentMCP"),
            Connect = OptBool("--see-connect", "SEE_CONNECT", true),
            Reconnect = OptBool("--see-reconnect", "SEE_RECONNECT", false),
            ConnectTimeout = OptDouble("--see-connect-timeout", "SEE_CONNECT_TIMEOUT", 120),
            ServeSeconds = OptDouble("--see-serve-seconds", "SEE_SERVE_SECONDS", 0),
            AutoSeconds = OptDouble("--see-auto-seconds", "SEE_AUTO_SECONDS", 10),
            Width = Math.Max(16, OptInt("--see-width", "SEE_WIDTH", 1280)),
            Height = Math.Max(16, OptInt("--see-height", "SEE_HEIGHT", 720)),
            CameraMode = Opt("--see-camera-mode", "SEE_CAMERA_MODE", "first"),
            CameraOffset = ParseOffset(
                Opt("--see-camera-offset", "SEE_CAMERA_OFFSET", "")),
        };
        if (string.IsNullOrEmpty(cfg.CaptureDir))
            cfg.CaptureDir = Path.Combine(Directory.GetCurrentDirectory(), "see-capture");
        Directory.CreateDirectory(cfg.CaptureDir);
        resultsPath = Path.Combine(cfg.CaptureDir, "seeview-results.txt");
        clock.Restart();
        Application.runInBackground = true;
        try { Screen.SetResolution(cfg.Width, cfg.Height, false); } catch { }
        Record($"runtime start server={cfg.Server} stack={ResolveStack()} " +
               $"name={cfg.DisplayName} target={cfg.TargetName} connect={cfg.Connect} " +
               $"captureDir={cfg.CaptureDir} size={cfg.Width}x{cfg.Height}");
        WriteStatus();
    }

    double Elapsed => clock.Elapsed.TotalSeconds;

    bool IsConnected =>
        BasisNetworkManagement.NetworkRunning &&
        BasisNetworkManagement.LocalPlayerPeer != null &&
        !string.IsNullOrEmpty(BasisNetworkManagement.ServerUUID);

    void Record(string msg)
    {
        string line = $"[{Elapsed:0.0}] {msg}";
        lines.Add(line);
        Debug.Log("SEEVIEW " + line);
        try { File.WriteAllLines(resultsPath, lines); } catch { }
    }

    string ResolveStack()
    {
        if (!string.IsNullOrEmpty(cfg.Stack)) return cfg.Stack;
        return cfg.Server.StartsWith("ws://", StringComparison.OrdinalIgnoreCase) ||
               cfg.Server.StartsWith("wss://", StringComparison.OrdinalIgnoreCase)
            ? "websocket" : "litenetlib";
    }

    // Split the configured server into the (Ip, Port) pair Basis expects:
    // websocket keeps the full ws:// URL in Ip (editor behaviour), plain
    // host[:port] splits into host + port.
    void ResolveEndpoint(out string ip, out ushort port)
    {
        string server = cfg.Server.Trim();
        port = 14499;
        if (server.Contains("://"))
        {
            ip = server;
            if (Uri.TryCreate(server, UriKind.Absolute, out Uri uri) && uri.Port > 0)
                port = (ushort)uri.Port;
        }
        else
        {
            ip = server;
            int colon = server.LastIndexOf(':');
            if (colon > 0 && ushort.TryParse(server.Substring(colon + 1), out ushort p))
            {
                ip = server.Substring(0, colon);
                port = p;
            }
        }
        if (cfg.PortOverride > 0 && cfg.PortOverride <= 65535)
            port = (ushort)cfg.PortOverride;
    }

    string ResolvePassword()
    {
        if (!string.IsNullOrEmpty(cfg.PasswordFile))
        {
            try { return File.ReadAllText(cfg.PasswordFile).TrimEnd('\r', '\n'); }
            catch (Exception e)
            {
                Record("password file unreadable: " + e.Message);
                return "";
            }
        }
        return Environment.GetEnvironmentVariable("SEE_PASSWORD")
            ?? Environment.GetEnvironmentVariable("REC_SERVER_PASSWORD")
            ?? "";
    }

    void ApplyDisplayName()
    {
        try
        {
            var local = Basis.Scripts.BasisSdk.Players.BasisLocalPlayer.Instance;
            if (local == null) return;
            local.DisplayName = cfg.DisplayName;
            local.SetSafeDisplayname();
            nameApplied = true;
        }
        catch (Exception e) { Record("display name set failed: " + e.Message); }
    }

    void AttemptConnect()
    {
        if (!nameApplied) ApplyDisplayName();
        ResolveEndpoint(out string ip, out ushort port);
        BasisNetworkManagement.Ip = ip;
        BasisNetworkManagement.Port = port;
        BasisNetworkManagement.Password = ResolvePassword();
        BasisNetworkManagement.IsHostMode = false;
        BasisNetworkManagement.NetworkStackId = ResolveStack();
        Record($"connecting {ip} port={port} stack={ResolveStack()}");
        BasisNetworkManagement.Connect();
        connectAttempted = true;
        connectAttemptAt = Elapsed;
    }

    void Update()
    {
        try { Tick(); }
        catch (Exception e) { Record("EXCEPTION: " + e); }
    }

    void Tick()
    {
        if (File.Exists(Path.Combine(cfg.CaptureDir, "see-quit")))
        {
            Record("see-quit seen, shutting down");
            Finish(0);
            return;
        }
        if (cfg.ServeSeconds > 0 && Elapsed >= cfg.ServeSeconds)
        {
            Record($"serve seconds reached served={served} auto={autoIndex} connected={IsConnected}");
            Finish(0);
            return;
        }

        if (cfg.Connect && BasisNetworkManagement.IsInitialized)
        {
            if (!connectAttempted) AttemptConnect();
            else if (cfg.Reconnect && !IsConnected &&
                     Elapsed - connectAttemptAt >= cfg.ConnectTimeout)
            {
                Record("not connected, retrying");
                AttemptConnect();
            }
        }
        bool connected = IsConnected;
        if (connected && !wasConnected)
        {
            Record("connected. serving capture requests");
            if (!nameApplied) ApplyDisplayName();
        }
        wasConnected = connected;

        // Capture serving runs whether or not the server connection is up;
        // metadata carries "connected" so callers can judge the frame.
        if (Elapsed - lastPoll >= 0.05)
        {
            lastPoll = Elapsed;
            PollRequest();
        }
        if (cfg.AutoSeconds > 0 && Elapsed - lastAuto >= cfg.AutoSeconds)
        {
            lastAuto = Elapsed;
            if (Capture($"view-auto-{autoIndex:D3}.jpg", null,
                        lastFacingDeg, lastPitchDeg,
                        hasGaze ? "auto-last-gaze" : "auto-neutral") != null)
                autoIndex++;
        }
        if (Elapsed - lastDiag >= 15)
        {
            lastDiag = Elapsed;
            Record($"serving: connected={connected} served={served} auto={autoIndex}");
        }
        if (Elapsed - lastStatus >= 2)
        {
            lastStatus = Elapsed;
            WriteStatus();
        }
    }

    void WriteStatus()
    {
        try
        {
            string json = "{\"connected\":" + (IsConnected ? "true" : "false") +
                ",\"connect_attempted\":" + (connectAttempted ? "true" : "false") +
                ",\"served\":" + served + ",\"auto\":" + autoIndex +
                ",\"elapsed\":" + Elapsed.ToString("0.0",
                    System.Globalization.CultureInfo.InvariantCulture) +
                ",\"display_name\":\"" + cfg.DisplayName + "\"" +
                ",\"target\":\"" + cfg.TargetName + "\"}";
            string tmp = Path.Combine(cfg.CaptureDir, "see-status.json.tmp");
            File.WriteAllText(tmp, json);
            string dst = Path.Combine(cfg.CaptureDir, "see-status.json");
            if (File.Exists(dst)) File.Delete(dst);
            File.Move(tmp, dst);
        }
        catch { }
    }

    void PollRequest()
    {
        string req = Path.Combine(cfg.CaptureDir, "see-request.json");
        if (!File.Exists(req)) return;
        string text;
        try { text = File.ReadAllText(req); } catch { return; }
        long seq = ParseSeq(text);
        if (seq < 0 || seq == lastSeq) return;
        if (Elapsed - lastRequestAttempt < 0.5) return;
        lastRequestAttempt = Elapsed;
        // lastSeq advances only after a successful capture, so a request
        // that arrives before the camera exists is retried, not lost.
        // Gaze direction from the body layer, via the MCP server. Absent
        // (body unreachable / old requester): keep the last direction and
        // say so in the metadata instead of silently aiming at a peer.
        float facing = lastFacingDeg, pitch = lastPitchDeg;
        string gazeSource = hasGaze ? "last-gaze" : "neutral";
        if (ParseFloatField(text, "\"facingDeg\"", out float f))
        {
            facing = f;
            pitch = ParseFloatField(text, "\"headPitchDeg\"", out float p) ? p : 0f;
            lastFacingDeg = facing; lastPitchDeg = pitch; hasGaze = true;
            gazeSource = "body";
        }
        var sw = System.Diagnostics.Stopwatch.StartNew();
        string meta = Capture($"view-{seq}.jpg", seq, facing, pitch, gazeSource);
        sw.Stop();
        if (meta != null)
        {
            lastSeq = seq;
            string json = "{\"seq\":" + seq +
                          ",\"render_ms\":" + sw.ElapsedMilliseconds +
                          ",\"elapsed\":" + Elapsed.ToString("0.0",
                              System.Globalization.CultureInfo.InvariantCulture) +
                          "," + meta + "}";
            File.WriteAllText(Path.Combine(cfg.CaptureDir, $"view-{seq}.json"), json);
            served++;
            Record($"served seq={seq} render_ms={sw.ElapsedMilliseconds}");
            WriteStatus();
        }
    }

    static long ParseSeq(string text)
    {
        int i = text.IndexOf("\"seq\"");
        if (i < 0) return -1;
        i = text.IndexOf(':', i);
        if (i < 0) return -1;
        int j = i + 1;
        while (j < text.Length && (text[j] == ' ' || text[j] == '\t')) j++;
        int k = j;
        while (k < text.Length && char.IsDigit(text[k])) k++;
        if (k == j) return -1;
        return long.TryParse(text.Substring(j, k - j), out long v) ? v : -1;
    }

    // Minimal field reader for the flat request JSON: "key": <number>.
    static bool ParseFloatField(string text, string key, out float value)
    {
        value = 0f;
        int i = text.IndexOf(key);
        if (i < 0) return false;
        i = text.IndexOf(':', i + key.Length);
        if (i < 0) return false;
        int j = i + 1;
        while (j < text.Length && (text[j] == ' ' || text[j] == '\t')) j++;
        int k = j;
        if (k < text.Length && (text[k] == '-' || text[k] == '+')) k++;
        bool any = false;
        while (k < text.Length && (char.IsDigit(text[k]) || text[k] == '.'))
        { if (char.IsDigit(text[k])) any = true; k++; }
        if (!any) return false;
        return float.TryParse(text.Substring(j, k - j),
            System.Globalization.NumberStyles.Float,
            System.Globalization.CultureInfo.InvariantCulture, out value);
    }

    // Exact peer lookup: remote peers surface as "[Audio] <name>" (and
    // similar suffixed objects). A plain Contains("Companion") would also
    // match Companion2, so require the name to end the object name.
    static Vector3? FindPeer(string name)
    {
        Vector3? fallback = null;
        foreach (var t in FindObjectsByType<Transform>(FindObjectsSortMode.None))
        {
            if (t.position.sqrMagnitude <= 0.01f) continue;
            if (t.name == name || t.name.EndsWith(" " + name))
                return t.position;
            if (fallback == null && t.name.Contains(name))
                fallback = t.position;
        }
        return fallback;
    }

    // First-person: camera at the target peer's head, looking along the
    // body layer's gaze direction (facingDeg/headPitchDeg). Convention:
    // yaw = atan2(dx, dz) (0 = +Z, + toward +X) is Unity's Y-rotation for
    // a camera whose forward starts at +Z, and headPitchDeg + = looking
    // down is Unity's +X rotation, so Quaternion.Euler(pitch, facing, 0)
    // reproduces the body's facing. Peer positions are metadata only.
    string Capture(string fileName, long? seq,
                   float facingDeg, float pitchDeg, string gazeSource)
    {
        var cam = Camera.main;
        if (cam == null)
            foreach (var c in FindObjectsByType<Camera>(FindObjectsSortMode.None))
                if (c.isActiveAndEnabled) { cam = c; break; }
        if (cam == null)
        {
            if (Elapsed - lastCaptureFailRecord >= 10)
            {
                lastCaptureFailRecord = Elapsed;
                Record("no camera yet");
            }
            return null;
        }
        if (rt == null)
        {
            rt = new RenderTexture(cfg.Width, cfg.Height, 24);
            tex = new Texture2D(cfg.Width, cfg.Height, TextureFormat.RGB24, false);
            Record("camera: " + cam.name + " fov=" + cam.fieldOfView);
        }
        Vector3 targetPeer = FindPeer(cfg.TargetName) ?? new Vector3(0f, 1.6f, 0.6f);
        Vector3 comp = FindPeer("Companion") ?? new Vector3(0f, 1.6f, 3.6f);
        Vector3 comp2 = FindPeer("Companion2") ?? new Vector3(3.2f, 1.6f, 0.6f);
        Vector3 head = new Vector3(targetPeer.x, 1.6f, targetPeer.z);
        Quaternion rot = Quaternion.Euler(pitchDeg, facingDeg, 0f);
        Vector3 fwd = rot * Vector3.forward;
        Vector3 eye, target;
        if (string.Equals(cfg.CameraMode, "third",
                StringComparison.OrdinalIgnoreCase))
        {
            // Recording camera: fixed world offset from the target,
            // looking at mid-body so legs/arms/gait are in frame.
            eye = new Vector3(targetPeer.x, 0f, targetPeer.z) + cfg.CameraOffset;
            target = new Vector3(targetPeer.x, 0.9f, targetPeer.z);
            cam.transform.position = eye;
            cam.transform.LookAt(target);
        }
        else
        {
            // Slightly in front of the head so the target's own avatar does not
            // block the view (first-person cameras sit at the eyes).
            eye = head + fwd * 0.35f;
            target = eye + fwd * 5f; // direction point, not a peer
            cam.transform.position = eye;
            cam.transform.rotation = rot;
        }
        var prev = cam.targetTexture;
        cam.targetTexture = rt;
        cam.Render();
        cam.targetTexture = prev;
        RenderTexture.active = rt;
        tex.ReadPixels(new Rect(0, 0, cfg.Width, cfg.Height), 0, 0);
        tex.Apply();
        RenderTexture.active = null;
        byte[] jpg = tex.EncodeToJPG(85);
        string tmp = Path.Combine(cfg.CaptureDir, fileName + ".tmp");
        File.WriteAllBytes(tmp, jpg);
        string dst = Path.Combine(cfg.CaptureDir, fileName);
        if (File.Exists(dst)) File.Delete(dst);
        File.Move(tmp, dst);
        var ci = System.Globalization.CultureInfo.InvariantCulture;
        string Vec(Vector3 v) => "[" + v.x.ToString("0.00", ci) + "," +
            v.y.ToString("0.00", ci) + "," + v.z.ToString("0.00", ci) + "]";
        return "\"camera\":" + Vec(eye) +
               ",\"look_at\":" + Vec(target) +
               ",\"agent\":" + Vec(targetPeer) +
               ",\"companion\":" + Vec(comp) +
               ",\"companion2\":" + Vec(comp2) +
               ",\"target\":\"" + cfg.TargetName + "\"" +
               ",\"connected\":" + (IsConnected ? "true" : "false") +
               ",\"gaze_facing_deg\":" + facingDeg.ToString("0.0", ci) +
               ",\"gaze_pitch_deg\":" + pitchDeg.ToString("0.0", ci) +
               ",\"gaze_source\":\"" + gazeSource + "\"" +
               ",\"width\":" + cfg.Width + ",\"height\":" + cfg.Height +
               ",\"bytes\":" + jpg.Length;
    }

    void Finish(int code)
    {
        WriteStatus();
        Record("FINISH code=" + code + " served=" + served + " auto=" + autoIndex);
#if UNITY_EDITOR
        UnityEditor.EditorApplication.isPlaying = false;
#else
        Application.Quit(code);
#endif
        enabled = false;
    }
}
