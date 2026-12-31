namespace RTSPView.Core;

public enum RtspTransport { Auto, Tcp, Udp }

public sealed record CameraSettings
{
    public int Slot { get; init; } = 1;
    public string Name { get; init; } = "Camera 1";
    public string RtspUrl { get; init; } = string.Empty;
    // Retain RtspUrl as the storage/API key for backwards compatibility.
    public StreamSourceMode SourceMode { get; init; } = StreamSourceMode.Auto;
    public int MaximumHeight { get; init; } = 720;
    // Connector identity is independent of the viewer slot; retained through edits.
    public string ScryptedId { get; init; } = "";
    public string ScryptedTopic { get; init; } = "";
    public bool Enabled { get; init; } = true;
    public RtspTransport Transport { get; init; } = RtspTransport.Tcp;
    public bool LowLatency { get; init; }
    public bool DecodeAudio { get; init; }
    public int NetworkCacheMilliseconds { get; init; } = 1000;
    public int StartupTimeoutSeconds { get; init; } = 20;
    public int WatchdogTimeoutSeconds { get; init; } = 12;
    public int MaximumReconnectBackoffSeconds { get; init; } = 30;

    public bool CompositeStream { get; init; }
    public bool UsesStreamGridCompositePolicy() => CompositeStream;

    public double ReconnectDelaySeconds(int consecutiveFailures) =>
        Math.Min(Math.Clamp(MaximumReconnectBackoffSeconds, 5, 300), Math.Pow(2, Math.Clamp(consecutiveFailures - 1, 0, 9)));

    public RtspTransport EffectiveTransport => UsesStreamGridCompositePolicy() ? RtspTransport.Tcp : Transport;
    public int EffectiveNetworkCacheMilliseconds => UsesStreamGridCompositePolicy() ? 3000 : Math.Clamp(NetworkCacheMilliseconds, 100, 10_000);
    public bool EffectiveLowLatency => !UsesStreamGridCompositePolicy() && LowLatency;

    public IReadOnlyList<string> ToMediaOptions()
    {
        var options = new List<string> { $":network-caching={EffectiveNetworkCacheMilliseconds}" };
        if (!UsesStreamGridCompositePolicy()) options.Add(":clock-jitter=0");
        // A grid keyframe can exceed live555's initial 250,000-byte buffer.
        // Allocate space up front so the first large picture isn't truncated.
        else if (RtspUrl.StartsWith("rtsp://", StringComparison.OrdinalIgnoreCase))
            options.Add(":rtsp-frame-buffer-size=1048576");
        if (!DecodeAudio) options.Add(":no-audio");
        if (RtspUrl.StartsWith("rtsp://", StringComparison.OrdinalIgnoreCase) && EffectiveTransport != RtspTransport.Auto)
            options.Add(EffectiveTransport == RtspTransport.Tcp ? ":rtsp-tcp" : ":rtsp-udp");
        if (EffectiveLowLatency)
        {
            options.Add(":live-caching=150");
            options.Add(":drop-late-frames");
            options.Add(":skip-frames");
        }
        return options;
    }
}
