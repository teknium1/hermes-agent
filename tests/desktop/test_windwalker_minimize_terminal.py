from unittest.mock import Mock, patch

from apps.desktop.scripts import windwalker_win32 as win


def test_minimize_only_identified_windows_terminal_not_foreground_or_reused_handle():
    user = Mock()
    user.GetForegroundWindow.return_value = 10
    user.IsIconic.side_effect = lambda h: user.ShowWindowAsync.called
    rows = [dict(window_id=i, pid=20, app_name="WindowsTerminal.exe", can_focus=True) for i in range(10, 14)]
    rows[3].update(app_name="chrome.exe", title="Windows Terminal")
    with patch.object(win, "_window_pid", side_effect=lambda u, h: 21 if h.value == 11 else 20):
        win._minimize_terminals(user, rows)
    assert [(h.value, mode) for (h, mode), _ in user.ShowWindowAsync.call_args_list] == [(12, 7)]


def test_restore_only_our_still_minimized_original_windows_once_without_focus():
    user = Mock()
    user.GetForegroundWindow.return_value = 99
    rows = [dict(window_id=i, pid=20, app_name="WindowsTerminal.exe", can_focus=True) for i in range(1, 5)]
    minimized = {4}
    markers = {}
    user.IsIconic.side_effect = lambda h: h.value in minimized
    user.SetPropW.side_effect = lambda h, key, value: markers.setdefault((h.value, key), 1)
    user.RemovePropW.side_effect = lambda h, key: markers.pop((h.value, key), 0)
    user.ShowWindowAsync.side_effect = lambda h, mode: minimized.add(h.value) or True
    with patch.object(win, "_window_pid", return_value=20):
        restore = win._minimize_terminals(user, rows)
        minimized.remove(2)  # user reopened it
        markers = {k: v for k, v in markers.items() if k[0] != 3}  # destroyed/reused HWND
        restore()
        restore()
    assert [(h.value, mode) for (h, mode), _ in user.ShowWindowAsync.call_args_list] == [
        (1, 7), (2, 7), (3, 7), (1, 4)]
