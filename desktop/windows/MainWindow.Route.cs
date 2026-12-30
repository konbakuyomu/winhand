using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Animation;
using Microsoft.UI.Xaml.Shapes;
using Windows.UI.ViewManagement;

namespace Winhand.Desktop;

public sealed partial class MainWindow
{
    private readonly Dictionary<string, string> _routeCalls = [];
    private readonly TextBlock _routeCaption = new() { TextWrapping = TextWrapping.Wrap };
    private readonly TextBlock _localTitle = new() { TextTrimming = TextTrimming.CharacterEllipsis };
    private readonly TextBlock _routeClient = new() { Text = "客户端", TextTrimming = TextTrimming.CharacterEllipsis };
    private readonly Grid _localSegment = new() { Height = 22, VerticalAlignment = VerticalAlignment.Center };
    private readonly TextBlock _localArrow = new() { Text = "→", HorizontalAlignment = HorizontalAlignment.Center };
    private Button _pauseButton = null!;
    private string _lastRoute = "";
    private bool _controlBusy;
    private bool? _workbenchVisible;
    private readonly StackPanel _requests = new() { Spacing = 10 };
    private bool IsControlPaused => Json.Bool(_status, "control_paused");

    private Grid BuildRouteHeading()
    {
        _pauseButton = ActionButton("暂停控制", () => _ = ToggleControlAsync());
        return PageControlRow(Text("连接工作台", "PageTitleStyle"), _pauseButton);
    }

    private async Task ToggleControlAsync()
    {
        if (_controlBusy) return;
        _controlBusy = true;
        try
        {
            if (await RequestAsync("set_control_paused", new { paused = !IsControlPaused }) is { } result)
                _status = Json.Obj(result, "status");
        }
        finally
        {
            _controlBusy = false;
            RefreshStatus();
        }
    }

    private ContentControl BuildRouteCard()
    {
        static StackPanel Node(string glyph, TextBlock title)
        {
            title.HorizontalAlignment = HorizontalAlignment.Center;
            return new StackPanel { Spacing = 8, Children =
            {
                new FontIcon { Glyph = glyph, FontSize = 22, Style = Resource<Style>("AccentIconStyle") }, title
            }};
        }
        var row = new Grid { ColumnSpacing = 6 };
        _localSegment.Children.Add(_localArrow);
        FrameworkElement[] items = [
            Node("\uE756", _routeClient),
            new TextBlock { Text = "···", HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center },
            Node("\uE753", new TextBlock { Text = "中转服务" }),
            _localSegment, Node("\uE7F8", _localTitle)
        ];
        for (int i = 0; i < items.Length; ++i)
        {
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(i % 2 == 0 ? 3 : 2, GridUnitType.Star) });
            Grid.SetColumn(items[i], i);
            row.Children.Add(items[i]);
        }
        return Card(new StackPanel { Spacing = 14, Children =
        {
            PageControlRow(Text("连接路径", "SectionTitleStyle"), ActionButton("检查连接", () => ShowPage("relay"))),
            row, Divider(), _routeCaption, _requests
        }});
    }

    private void HandleApproval(string kind, JsonElement data)
    {
        var id = Json.Str(data, "id");
        if (id == null) return;
        var found = _requests.Children.OfType<StackPanel>().FirstOrDefault(p => p.Tag as string == id);
        if (kind == "approval_end")
        {
            if (found != null) _requests.Children.Remove(found);
            return;
        }
        if (found != null) return;
        var pending = new StackPanel { Tag = id, Spacing = 8 };
        var source = Json.Str(data, "source") is { Length: > 0 } tag ? $"登录 {tag}" : "来源未确认";
        var line = Text($"{source} 申请操作 {Json.Str(data, "exe")} · PID {Json.Num(data, "pid")}\n{Json.Str(data, "action")}\n{Json.Str(data, "warning")}");
        line.TextWrapping = TextWrapping.Wrap;
        pending.Children.Add(line);
        async Task Answer(bool allow)
        {
            pending.IsHitTestVisible = false;
            await RequestAsync("answer_once", new { id, allow });
        }
        pending.Children.Add(new StackPanel { Spacing = 8, Orientation = Orientation.Horizontal, Children =
        {
            ActionButton("拒绝", () => _ = Answer(false)), ActionButton("仅允许这次", () => _ = Answer(true), accent: true)
        }});
        _requests.Children.Add(pending);
    }

    private void OnRouteEvent(JsonElement data)
    {
        var rid = Json.Str(data, "id");
        if (string.IsNullOrEmpty(rid)) return;
        var phase = Json.Str(data, "phase");
        var source = Json.Str(data, "client") is { Length: > 0 } client ? $"登录 {client}" : "远程请求";
        if (phase == "request")
        {
            if (!_routeCalls.TryAdd(rid, source)) return;
        }
        else if (phase != "blocked" && !_routeCalls.Remove(rid, out source)) return;
        _routeClient.Text = source;
        _lastRoute = phase switch
        {
            "request" => "请求 → 已到达本机",
            "response" => "返回 ← 已发往中转",
            "blocked" => "已暂停，请求被拒绝",
            "pending" => "连接中断，结果等待续传",
            "cancelled" => "请求已取消",
            _ => "请求未完成，请查看活动"
        };
        RenderRoute(CurrentStatus);
        if (phase is not ("request" or "response") || !_appWindow.IsVisible || _currentPage != "overview" ||
            _localSegment.ActualWidth < 16 || !new UISettings().AnimationsEnabled) return;
        var incoming = phase == "request";
        var dot = new Ellipse
        {
            Width = 8, Height = 8, HorizontalAlignment = HorizontalAlignment.Left,
            Fill = new SolidColorBrush(incoming ? Microsoft.UI.Colors.MediumSeaGreen : Microsoft.UI.Colors.DodgerBlue)
        };
        _localSegment.Children.Add(dot);
        var slide = new TranslateTransform();
        dot.RenderTransform = slide;
        var width = _localSegment.ActualWidth - 8;
        var move = new DoubleAnimation
        {
            From = incoming ? 0 : width, To = incoming ? width : 0, Duration = TimeSpan.FromMilliseconds(550)
        };
        Storyboard.SetTarget(move, slide);
        Storyboard.SetTargetProperty(move, "X");
        var animation = new Storyboard();
        animation.Children.Add(move);
        animation.Completed += (_, _) => _localSegment.Children.Remove(dot);
        animation.Begin();
    }

    private void RenderRoute(StatusView view)
    {
        var visible = _appWindow.IsVisible && !IsIconic(_hwnd) && _currentPage == "overview";
        if (_backend.IsRunning && !_starting && !_shuttingDown && _workbenchVisible != visible &&
            string.IsNullOrEmpty(Environment.GetEnvironmentVariable("WINHAND_DESKTOP_INSTANCE")))
        {
            _workbenchVisible = visible;
            _ = RequestAsync("show_workbench", new { visible });
        }
        if (!_backend.IsRunning)
        {
            _requests.Children.Clear();
            _routeCalls.Clear();
            _workbenchVisible = null;
            _lastRoute = "";
        }
        _pauseButton.Content = IsControlPaused ? "恢复控制" : "暂停控制";
        _pauseButton.IsEnabled = !_controlBusy && _backend.IsRunning && (view.Online || IsControlPaused);
        _localTitle.Text = Uri.TryCreate(Json.Str(_relay, "url"), UriKind.Absolute, out var relay) &&
            relay.AbsolutePath.Split('/') is ["", "pc", var pc, "agent"] ? pc : "本机";
        _localArrow.Text = !view.Online ? "×" : IsControlPaused ? "Ⅱ" : _lastRoute.StartsWith("返回") ? "←" : "→";
        _routeCaption.Text = !view.Online ? $"本机与中转 · {view.Label}" :
            IsControlPaused ? "新请求已拦截，连接保留。已经开始的任务继续运行。" :
            _lastRoute.Length == 0 ? "本机已连接。等待客户端请求。" : _lastRoute;
        if (_routeCalls.Count > 0) _routeCaption.Text += $" · {_routeCalls.Count} 个请求处理中";
    }
}
