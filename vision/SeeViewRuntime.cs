using UnityEngine;
using System;
using System.IO;
using Basis.Scripts.Networking;

public sealed class SeeViewRuntime : MonoBehaviour
{
    sealed class Config
    {
        public string Server = "ws://127.0.0.1:14499";
        public int PortOverride = -1;
        public string Stack = "";
        public string DisplayName = "AgentView";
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
            DisplayName = Opt("--see-name", "SEE_DISPLAY_NAME", "AgentView"),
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

            eye = new Vector3(targetPeer.x, 0f, targetPeer.z) + cfg.CameraOffset;
            target = new Vector3(targetPeer.x, 0.9f, targetPeer.z);
            cam.transform.position = eye;
            cam.transform.LookAt(target);
        }
        else
        {

            eye = head + fwd * 0.35f;
            target = eye + fwd * 5f;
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
