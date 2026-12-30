using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media.Imaging;
using Microsoft.Win32;
using QRCoder;
using Windows.Storage.Streams;

namespace Winhand.Desktop;

public sealed partial class MainWindow
{
    // Credentials never appear in a URL, process argument or browser. Reject
    // redirects even for the status probe sent after registration.
    private static readonly HttpClient PairHttp = new(new HttpClientHandler { AllowAutoRedirect = false, UseCookies = false })
    {
        Timeout = TimeSpan.FromSeconds(10), MaxResponseContentBufferSize = 32768
    };
    private bool _offeredSetup;
    private bool _checkRegistration;
    private CancellationTokenSource? _pairingStop;
    private readonly TextBox _originBox = new() { Header = "中转网址", PlaceholderText = "https://winhand.example.com" };
    private readonly TextBox _nameBox = new() { Header = "电脑名称", PlaceholderText = "例如 office-pc", MaxLength = 32 };
    private readonly TextBlock _pairInfo = new() { TextWrapping = TextWrapping.Wrap };
    private readonly TextBlock _pairProgress = new() { TextWrapping = TextWrapping.Wrap };
    private readonly TextBlock _shortCode = new() { FontSize = 28, HorizontalAlignment = HorizontalAlignment.Center };
    private readonly Image _qr = new() { Width = 188, Height = 188, Visibility = Visibility.Collapsed };
    private readonly HyperlinkButton _openLocal = new() { Content = "在本机浏览器确认", IsEnabled = false };
    private readonly HyperlinkButton _openClients = new() { Content = "管理客户端授权", Visibility = Visibility.Collapsed };
    private Button _beginPair = null!, _stopPair = null!;

    private UIElement BuildPairing()
    {
        var panel = PagePanel();
        panel.Children.Add(PageControlRow(Text("添加这台电脑", "PageTitleStyle"),
            ActionButton("返回概览", () => ShowPage("overview"))));
        panel.Children.Add(_pairInfo);
        _beginPair = ActionButton("检查并生成短码", () => _ = BeginPairAsync(), accent: true);
        _stopPair = ActionButton("取消", () => _pairingStop?.Cancel());
        _stopPair.Visibility = Visibility.Collapsed;
        var local = new StackPanel { Spacing = 14, Children =
        {
            Text("在本机确认", "SectionTitleStyle"), _originBox, _nameBox, _beginPair, _openLocal, _stopPair
        }};
        var hint = Text("用手机相机扫码，或在可信电脑的管理中心输入短码。只批准自己发起的请求。", "CaptionTextStyle");
        hint.TextWrapping = TextWrapping.Wrap;
        var remote = new StackPanel { Spacing = 12, Children =
        {
            Text("在另一台设备确认", "SectionTitleStyle"), _qr, _shortCode, hint
        }};
        var columns = new Grid { ColumnSpacing = 14, RowSpacing = 14 };
        columns.ColumnDefinitions.Add(new ColumnDefinition());
        columns.ColumnDefinitions.Add(new ColumnDefinition());
        columns.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        columns.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        var right = Card(remote);
        columns.Children.Add(Card(local));
        columns.Children.Add(right);
        columns.SizeChanged += (_, e) =>
        {
            var narrow = e.NewSize.Width < 530;
            columns.ColumnDefinitions[1].Width = narrow ? new GridLength(0) : new GridLength(1, GridUnitType.Star);
            Grid.SetColumn(right, narrow ? 0 : 1);
            Grid.SetRow(right, narrow ? 1 : 0);
        };
        panel.Children.Add(columns);
        panel.Children.Add(_pairProgress);
        panel.Children.Add(_openClients);
        panel.Children.Add(ActionButton("已有连接或需要修复？打开中转诊断", () => ShowPage("relay")));
        return PageScroll(panel);
    }

    private void RefreshPairing()
    {
        if (_pairingStop != null) return;
        var configured = Json.Bool(_relay, "has_token") || !string.IsNullOrEmpty(Json.Str(_relay, "url"));
        _originBox.IsEnabled = _nameBox.IsEnabled = _beginPair.IsEnabled = !configured && !_checkRegistration && _relay.HasValue;
        if (!_relay.HasValue) { _pairInfo.Text = "正在读取本机配置…"; return; }
        try
        {
            var disk = new DriveInfo(Path.GetPathRoot(AppContext.BaseDirectory)!);
            using var key = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Control\Session Manager");
            var restart = key?.GetValue("PendingFileRenameOperations") != null ? " · 有待重启的文件操作" : "";
            _pairInfo.Text = $"Windows {Environment.OSVersion.Version.Build} · {disk.AvailableFreeSpace / (1L << 30)} GB 可用" +
                (Autostart.IsEnabled && !Autostart.IsStale ? " · 已设置登录自启" : " · 请在设置中检查登录自启") + restart;
        }
        catch { _pairInfo.Text = "未能完整读取系统状态，请检查磁盘空间和登录自启。"; }
        if (configured)
            _pairInfo.Text += "\n检测到已有连接。请返回概览使用原连接，或从中转诊断修复。配对向导不会覆盖配置。";
    }

    private async Task DrawCodeAsync(Uri uri)
    {
        using var data = QRCodeGenerator.GenerateQrCode(uri.AbsoluteUri, QRCodeGenerator.ECCLevel.M);
        using var image = new PngByteQRCode(data);
        using var stream = new InMemoryRandomAccessStream();
        using var writer = new DataWriter(stream);
        writer.WriteBytes(image.GetGraphic(6));
        await writer.StoreAsync();
        writer.DetachStream();
        stream.Seek(0);
        var bitmap = new BitmapImage();
        await bitmap.SetSourceAsync(stream);
        _qr.Source = bitmap;
        _qr.Visibility = Visibility.Visible;
    }

    private static async Task<JsonElement> PairCommand(Uri origin, object command, CancellationToken stop)
    {
        using var reply = await PairHttp.PostAsJsonAsync(new Uri(origin, "/device"), command, stop);
        if (reply.StatusCode == HttpStatusCode.Gone) throw new InvalidDataException("请求已过期，请重新生成。");
        if (reply.StatusCode == HttpStatusCode.Conflict) throw new InvalidDataException("请求已处理或名称已被占用。请先在管理中心核对。");
        if (reply.StatusCode == HttpStatusCode.TooManyRequests) throw new InvalidDataException("请求过多，请一分钟后再试。");
        reply.EnsureSuccessStatusCode();
        return await reply.Content.ReadFromJsonAsync<JsonElement>(cancellationToken: stop);
    }

    private async Task BeginPairAsync()
    {
        if (_pairingStop != null || !_relay.HasValue || Json.Bool(_relay,"has_token")) return;
        var name = _nameBox.Text.Trim().ToLowerInvariant();
        if (!Regex.IsMatch(name, "^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$"))
        {
            _pairProgress.Text = "名称使用小写字母、数字和中间的连字符，最多 32 位。";
            return;
        }
        if (!Uri.TryCreate(_originBox.Text.Trim(), UriKind.Absolute, out var origin) || origin.Scheme != "https" ||
            origin.UserInfo != "" || origin.PathAndQuery != "/" || origin.Fragment != "")
        {
            _pairProgress.Text = "请填写完整的 HTTPS 中转网址，不要添加路径、口令或参数。";
            return;
        }
        _beginPair.IsEnabled = _nameBox.IsEnabled = _originBox.IsEnabled = false;
        using var cancel = _pairingStop = new CancellationTokenSource();
        var stop = cancel.Token;
        string? proof = null, code = null, id = null;
        var claiming = false;
        var saved = false;
        try
        {
            _pairProgress.Text = "正在检查中转连接…";
            var ready = await PairHttp.GetFromJsonAsync<JsonElement>(new Uri(origin, "/health"), stop);
            if (!ready.GetProperty("ok").GetBoolean()) throw new HttpRequestException();
            var start = await PairCommand(origin, new { op = "start", name, system = Environment.OSVersion.VersionString }, stop);
            id = start.GetProperty("id").GetString();
            code = start.GetProperty("code").GetString();
            proof = start.GetProperty("proof").GetString();
            if (code == null || !Regex.IsMatch(code, "^[0-9]{6}$") || string.IsNullOrEmpty(proof) || !Guid.TryParse(id, out _))
                throw new InvalidDataException("中转返回的配对信息不完整，请检查网址。");
            var verify = new Uri(origin, "/confirm?code=" + code);
            _openLocal.NavigateUri = verify;
            _openLocal.IsEnabled = true;
            _stopPair.Visibility = Visibility.Visible;
            _shortCode.Text = code[..3] + " " + code[3..];
            await DrawCodeAsync(verify);
            var deadline = DateTimeOffset.UtcNow.AddMinutes(10);
            while (true)
            {
                var left = deadline - DateTimeOffset.UtcNow;
                if (left <= TimeSpan.Zero) throw new InvalidDataException("请求已过期，请重新生成。");
                _pairProgress.Text = $"等待主人确认 · 剩余 {left.Minutes:D2}:{left.Seconds:D2}";
                await Task.Delay(2500, stop);
                JsonElement poll;
                try { poll = await PairCommand(origin, new { op = "poll", code, id, proof }, stop); }
                catch (Exception e) when (!stop.IsCancellationRequested && e is HttpRequestException or TaskCanceledException)
                {
                    _pairProgress.Text = "连接暂时中断，正在复查原请求…";
                    await Task.Delay(3000, stop);
                    continue;
                }
                var state = poll.GetProperty("state").GetString();
                if (state == "waiting") continue;
                if (state == "approved") break;
                _pairProgress.Text = state == "denied" ? "主人已拒绝。核对电脑名称后可重新生成。" : "请求已结束，请核对管理中心。";
                return;
            }
            stop.ThrowIfCancellationRequested();
            _stopPair.Visibility = Visibility.Collapsed;
            _pairProgress.Text = "已批准，正在登记这台电脑…";
            claiming = true;
            var claim = await PairCommand(origin, new { op = "claim", code, id, proof }, stop);
            var token = claim.GetProperty("token").GetString();
            var url = $"wss://{origin.Authority}/pc/{name}/agent";
            if (claim.GetProperty("agent_url").GetString() != url || claim.GetProperty("name").GetString() != name ||
                token == null || !Regex.IsMatch(token, "^[A-Za-z0-9_-]{43}$"))
                throw new InvalidDataException("登记结果与这台电脑不符，未保存。请回到管理中心核对。");
            if (await RequestAsync("set_relay", new { url, token, only_if_unpaired = true }) is not { } snapshot)
                throw new InvalidDataException("登记已完成，但未确认保存。先检查本机配置和管理中心，请勿重复配对。");
            saved = true;
            ApplySnapshot(snapshot);
            _openClients.NavigateUri = new Uri(origin, "/manage#clients");
            _openClients.Visibility = Visibility.Visible;
            _pairProgress.Text = "已保存，正在等待这台电脑上线…";
            for (var attempt = 0; attempt < 15; attempt++)
            {
                await Task.Delay(2000, stop);
                using var request = new HttpRequestMessage(HttpMethod.Get, new Uri(origin, $"/pc/{name}/status.json"));
                request.Headers.Authorization = new("Bearer", token);
                using var response = await PairHttp.SendAsync(request, stop);
                if (!response.IsSuccessStatusCode) continue;
                var status = await response.Content.ReadFromJsonAsync<JsonElement>(cancellationToken: stop);
                if (CurrentStatus.Online && status.GetProperty("online").GetBoolean() && status.GetProperty("name").GetString() == name)
                {
                    _pairProgress.Text = $"{name} 已连接。可前往管理中心授权客户端，或返回概览。";
                    return;
                }
            }
            _pairProgress.Text = "已保存，尚未确认上线。请检查连接与代理，不要重复配对。";
        }
        catch (OperationCanceledException) when (stop.IsCancellationRequested)
        {
            _pairProgress.Text = "已在本机停止。";
            if (code != null && proof != null && !claiming)
            {
                try
                {
                    await PairCommand(origin, new { op = "cancel", code, id, proof }, CancellationToken.None);
                    _pairProgress.Text = "已取消，旧码不再有效。";
                }
                catch { _pairProgress.Text = "已停止领取。中转未确认取消，旧请求将在十分钟内过期。"; }
            }
        }
        catch (InvalidDataException error) { _pairProgress.Text = error.Message; }
        catch
        {
            _pairProgress.Text = saved ? "已保存，暂时无法核对上线状态。请检查连接。" :
                claiming ? "领取结果未知。请先到管理中心核对登记，避免重复配对。" : "无法连接，请检查中转网址、证书和网络。";
        }
        finally
        {
            if (claiming && !saved)
            {
                _checkRegistration = true;
                _openClients.Content = "复查登记情况";
                _openClients.NavigateUri = new Uri(origin, "/manage");
                _openClients.Visibility = Visibility.Visible;
                _pairProgress.Text += " 核对完成后请退出并重新打开 WinHand。";
            }
            _qr.Visibility = _stopPair.Visibility = Visibility.Collapsed;
            _qr.Source = null;
            _shortCode.Text = "";
            _openLocal.IsEnabled = false;
            _openLocal.NavigateUri = null;
            _pairingStop = null;
            _beginPair.Content = "重新生成";
            RefreshPairing();
        }
    }
}
