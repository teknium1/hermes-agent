from unittest.mock import Mock, patch

from apps.desktop.scripts import windwalker_win32 as win


def test_minimize_only_identified_windows_terminal_not_foreground_or_reused_handle():
    user = Mock()
    user.GetForegroundWindow.return_value = 10
    user.IsIconic.return_value = False
    rows = [dict(window_id=i, pid=20, app_name="WindowsTerminal.exe", can_focus=True) for i in range(10, 14)]
    rows[3].update(app_name="chrome.exe", title="Windows Terminal")
    with patch.object(win, "_window_pid", side_effect=lambda u, h: 21 if h.value == 11 else 20):
        win._minimize_terminals(user, rows)
    assert [(h.value, mode) for (h, mode), _ in user.ShowWindowAsync.call_args_list] == [(12, 7)]
