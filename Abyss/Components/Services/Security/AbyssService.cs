using System.Net;
using System.Net.Sockets;
using System.Text;
using Abyss.Components.Services.Misc;
using Abyss.Components.Tools;

namespace Abyss.Components.Services.Security;

public class AbyssService(ILogger<AbyssService> logger, ConfigureService config, UserService user) : IHostedService, IDisposable
{
    private Task? _executingTask;
    private CancellationTokenSource? _cts;
    private readonly List<TcpListener> _listeners = new();
    public readonly int[] AllowedPorts = ParsePorts(config.AllowedPorts);

    private static int[] ParsePorts(string text) =>
        text.Split(' ', StringSplitOptions.RemoveEmptyEntries).Select(int.Parse).ToArray();

    public Task StartAsync(CancellationToken cancellationToken)
    {
        _cts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        _executingTask = ExecuteAsync(_cts.Token);
        return _executingTask.IsCompleted ? _executingTask : Task.CompletedTask;
    }

    private async Task UpStreamTunnelAsync(AbyssStream client, NetworkStream upstream, CancellationToken token)
    {
        using var linked = CancellationTokenSource.CreateLinkedTokenSource(token);
        var ct = linked.Token;

        var tunnelUp = Task.Run(async () =>
        {
            byte[] buffer = new byte[64 * 1024];
            while (!ct.IsCancellationRequested)
            {
                int bytesRead = await client.ReadAsync(buffer, 0, buffer.Length, ct);
                if (bytesRead == 0)
                    break;
                await upstream.WriteAsync(buffer, 0, bytesRead, ct);
            }
        }, ct);

        var tunnelDown = Task.Run(async () =>
        {
            byte[] buffer = new byte[64 * 1024];
            while (!ct.IsCancellationRequested)
            {
                int bytesRead = await upstream.ReadAsync(buffer, 0, buffer.Length, ct);
                if (bytesRead == 0)
                    break;
                await client.WriteAsync(buffer, 0, bytesRead, ct);
            }
        }, ct);

        await Task.WhenAny(tunnelUp, tunnelDown);
        linked.Cancel();
        try
        {
            await Task.WhenAll(tunnelUp, tunnelDown);
        }
        catch (OperationCanceledException)
        {
        }
        catch (IOException)
        {
        }
    }

    private static int ResolveTargetPort(string method, string target, Dictionary<string, string> headers)
    {
        if (string.Equals(method, "CONNECT", StringComparison.OrdinalIgnoreCase))
        {
            if (Uri.TryCreate("http://" + target, UriKind.Absolute, out var connectUri) && connectUri.Port > 0)
                return connectUri.Port;
            var idx = target.LastIndexOf(':');
            if (idx > 0 && int.TryParse(target[(idx + 1)..], out var p))
                return p;
            return 443;
        }

        if (Uri.TryCreate(target, UriKind.Absolute, out var uri))
        {
            if (uri.Port > 0) return uri.Port;
            return uri.Scheme.Equals("https", StringComparison.OrdinalIgnoreCase) ? 443 : 80;
        }

        if (headers.TryGetValue("Host", out var host))
        {
            var h = host.Trim();
            if (h.StartsWith('['))
            {
                var end = h.IndexOf(']');
                if (end > 0 && end + 1 < h.Length && h[end + 1] == ':' &&
                    int.TryParse(h[(end + 2)..], out var p))
                    return p;
            }
            else
            {
                var idx = h.LastIndexOf(':');
                if (idx > 0 && int.TryParse(h[(idx + 1)..], out var p))
                    return p;
            }
        }

        return 80;
    }

    private async Task ClientHandlerAsync(TcpClient client, CancellationToken cancellationToken)
    {
        try
        {
            using var stream = await client.GetAbyssStreamAsync(ct: cancellationToken, us: user);

            // 1. Read only the HTTP request head; the body (possibly large binary) remains on the stream.
            var head = await HttpReader.ReadHeadersAsync(stream, cancellationToken);
            if (head == null) return;

            string targetHost = "localhost";
            int targetPort = ResolveTargetPort(head.Method, head.Target, head.Headers);

            // 2. Connect to the upstream server
            using TcpClient upClient = new TcpClient();
            await upClient.ConnectAsync(targetHost, targetPort, cancellationToken);

            if (!upClient.Connected)
            {
                var err1 = HttpHelper.BuildHttpResponse(
                    504,
                    "Gateway Timeout",
                    new Dictionary<string, string>
                    {
                        ["Proxy-Agent"] = "Abyss/0.1",
                        ["Content-Length"] = "0"
                    });
                await stream.WriteAsync(Encoding.UTF8.GetBytes(err1), cancellationToken);
                throw new Exception("Gateway Timeout");
            }

            var upstream = upClient.GetStream();

            // 3. Handle proxy transmission methodology
            if (head.Method == "CONNECT")
            {
                // For HTTPS (CONNECT), we must tell the client the tunnel is established
                var response = HttpHelper.BuildHttpResponse(
                    200,
                    "Connection established",
                    new Dictionary<string, string>
                    {
                        ["Proxy-Agent"] = "Abyss/0.1",
                        ["Connection"] = "keep-alive"
                    });
                await stream.WriteAsync(Encoding.UTF8.GetBytes(response), cancellationToken);
                if (head.LeftoverBytes.Length > 0)
                    await upstream.WriteAsync(head.LeftoverBytes, 0, head.LeftoverBytes.Length, cancellationToken);
            }
            else
            {
                // Forward the exact raw header bytes and any already-read body bytes untouched.
                await upstream.WriteAsync(head.RawHeaderBytes, 0, head.RawHeaderBytes.Length, cancellationToken);
                if (head.LeftoverBytes.Length > 0)
                    await upstream.WriteAsync(head.LeftoverBytes, 0, head.LeftoverBytes.Length, cancellationToken);
            }

            // 4. Pipe the streams for subsequent data (HTTP Keep-Alive or HTTPS encrypted frames)
            logger.LogInformation($"Tunnel for {client.Client.RemoteEndPoint} and upstream {targetHost}:{targetPort} created");
            await UpStreamTunnelAsync(stream, upstream, cancellationToken);
            logger.LogInformation($"Tunnel for {client.Client.RemoteEndPoint} and upstream {targetHost}:{targetPort} will be release");

            // Note: Streams are closed safely when exiting 'using' block or disposed below
            upstream.Close();
        }
        catch (Exception e)
        {
            logger.LogError($"[Proxy Error] {e.Message}");
        }
        finally
        {
            client.Close();
            client.Dispose();
        }
    }

    private async Task AcceptLoop(TcpListener listener, CancellationToken stoppingToken)
    {
        while (!stoppingToken.IsCancellationRequested)
        {
            try
            {
                var c = await listener.AcceptTcpClientAsync(stoppingToken);
                _ = Task.Run(() => ClientHandlerAsync(c, stoppingToken), stoppingToken);
            }
            catch (OperationCanceledException)
            {
                break;
            }
            catch (ObjectDisposedException)
            {
                break;
            }
            catch (Exception ex)
            {
                logger.LogError(ex, "Error occurred in background service");
                try
                {
                    await Task.Delay(TimeSpan.FromSeconds(1), stoppingToken);
                }
                catch (OperationCanceledException)
                {
                    break;
                }
            }
        }
    }

    private async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        foreach (var address in new[] { IPAddress.IPv6Any, IPAddress.Any })
        {
            try
            {
                var listener = new TcpListener(address, config.TunnelPort);
                if (address.AddressFamily == AddressFamily.InterNetworkV6)
                    listener.Server.DualMode = false;
                listener.Start();
                _listeners.Add(listener);
                logger.LogInformation("Abyss listening on: {Endpoint}", listener.LocalEndpoint);
                _ = AcceptLoop(listener, stoppingToken);
            }
            catch (Exception ex)
            {
                logger.LogError(ex, "Abyss listener failed for {Address}", address);
            }
        }

        if (_listeners.Count == 0)
            logger.LogError("Abyss could not listen on IPv4 or IPv6");

        try
        {
            await Task.Delay(Timeout.Infinite, stoppingToken);
        }
        catch (OperationCanceledException)
        {
        }

        foreach (var listener in _listeners)
        {
            try
            {
                listener.Stop();
            }
            catch (Exception)
            {
            }
        }
        logger.LogInformation("Abyss listener stopped");
    }

    public async Task StopAsync(CancellationToken cancellationToken)
    {
        if (_executingTask == null)
            return;

        try
        {
            _cts?.CancelAsync();
        }
        finally
        {
            await Task.WhenAny(_executingTask,
                Task.Delay(Timeout.Infinite, cancellationToken));
        }
    }

    public void Dispose()
    {
        _cts?.Dispose();
    }
}
