import importlib.util
from pathlib import Path
from unittest.mock import Mock, call

import pytest


PORT = "/dev/cu.usbmodem100"
OTHER = "/dev/cu.usbmodem200"


@pytest.fixture
def wifi(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "scripts/beaver_wifi_add.py"
    spec = importlib.util.spec_from_file_location("beaver_wifi_add", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script.sys, "argv", [str(path)])
    script.glob = Mock()
    script.glob.glob.return_value = [PORT]
    script.os = Mock(O_RDWR=2, O_NOCTTY=4, O_NONBLOCK=8)
    script.os.open.return_value = 42
    script.os.write.side_effect = lambda fd, data: len(data)
    script.configure = Mock()
    script.termios = Mock()
    script.select = Mock()
    script.select.select.return_value = ([42], [], [])
    script.input = Mock(return_value='My "Wi-Fi"')
    monkeypatch.setattr(script.getpass, "getpass", Mock(return_value='test"pass\\word'))
    return script


@pytest.mark.parametrize("args", [[], ["--port", "/dev/cu.usbmodem999"]])
def test_ambiguous_or_unknown_port_lists_choices_before_opening(wifi, args, capsys):
    wifi.glob.glob.return_value = [OTHER, PORT]
    wifi.sys.argv.extend(args)
    with pytest.raises(SystemExit):
        wifi.main()
    error = capsys.readouterr().err
    assert "--port" in error and PORT in error and OTHER in error
    wifi.os.open.assert_not_called()
    wifi.getpass.getpass.assert_not_called()


@pytest.mark.parametrize("reply", [b"", b"show\r\n[bb] backend unset\r\n", b"not busy-beaver firmware\n",
                                   b"busy-beaver firmware extra\n", b"busy-beaver firmware"])
def test_only_a_complete_identity_line_allows_credentials(wifi, reply):
    wifi.os.read.side_effect = [reply, b""]
    with pytest.raises(SystemExit, match="No password was sent"):
        wifi.main()
    wifi.os.write.assert_called_once_with(42, b"show\n")
    wifi.getpass.getpass.assert_not_called()
    wifi.os.close.assert_called_once_with(42)


def test_stale_identity_is_flushed_and_a_silent_device_times_out(wifi):
    pending = [b"busy-beaver firmware\n"]
    wifi.termios.tcflush.side_effect = lambda fd, which: pending.clear()
    wifi.select.select.side_effect = lambda *args: ([42] if pending else [], [], [])
    wifi.os.read.side_effect = lambda *args: pending.pop()
    with pytest.raises(SystemExit, match="No password was sent"):
        wifi.main()
    wifi.os.write.assert_called_once_with(42, b"show\n")
    wifi.getpass.getpass.assert_not_called()


def test_chosen_port_answers_show_before_hidden_password_is_sent(wifi, capsys):
    wifi.glob.glob.return_value = [PORT, OTHER]
    wifi.sys.argv.extend(["--port", OTHER])
    command = b'wifi add "My \\"Wi-Fi\\"" "test\\"pass\\\\word"\n'
    wifi.os.read.side_effect = [b"[bb] log\nbusy-beav", b"er firmware\r\n", b"invalid " + command,
                                b"[bb] Wi-Fi network updated\r\n"]
    wifi.main()
    assert wifi.os.open.call_args.args[0] == OTHER
    assert wifi.os.write.call_args_list == [call(42, b"show\n"), call(42, command)]
    wifi.getpass.getpass.assert_called_once()
    wifi.os.close.assert_called_once_with(42)
    output = capsys.readouterr().out
    assert "Saved on the beaver" in output and "pass" not in output


def test_password_is_never_read_with_echo(wifi):
    wifi.os.read.return_value = b"busy-beaver firmware\n"
    wifi.getpass.getpass.side_effect = wifi.getpass.GetPassWarning
    with pytest.raises(SystemExit, match="Cannot hide"):
        wifi.main()
    wifi.os.write.assert_called_once_with(42, b"show\n")
    wifi.os.close.assert_called_once_with(42)
