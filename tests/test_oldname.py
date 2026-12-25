"""Taking over from "Bypass", the name up to 0.9.2."""
import os

from netpoke import oldname


def _old(tmp_path):
    (tmp_path / "bypassd").mkdir()
    (tmp_path / "bypassd" / "config.json").write_text('{"exclude": {"sites": ["a.example"]}}')
    return str(tmp_path / "netpoke" / "config.json")


def test_settings_are_copied_once(tmp_path, monkeypatch):
    monkeypatch.delenv("NETPOKE_CONFIG", raising=False)
    new = _old(tmp_path)
    assert oldname.adopt_settings(new)
    assert "a.example" in open(new).read()
    assert (tmp_path / "bypassd" / "config.json").exists()          # the old ones stay
    open(new, "w").write("mine")
    assert not oldname.adopt_settings(new) and open(new).read() == "mine"


def test_settings_named_by_the_user_are_left_alone(tmp_path, monkeypatch):
    new = _old(tmp_path)
    monkeypatch.setenv("NETPOKE_CONFIG", str(tmp_path / "own.json"))
    assert not oldname.adopt_settings(new) and not os.path.exists(new)


def test_old_install_is_removed_by_its_own_uninstaller(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    ran = []
    monkeypatch.setattr(oldname, "_run", lambda cmd, folder, timeout: ran.append(cmd))
    assert not oldname.remove_old() and not ran
    folder = tmp_path / "Programs" / "bypass"
    (folder / "python").mkdir(parents=True)
    (folder / "python" / "python.exe").touch()
    assert oldname.remove_old() and ran[-1][-2:] == ["bypassd", "uninstall"]
    (folder / "unins000.exe").touch()
    assert oldname.remove_old() and ran[-1][0].endswith("unins000.exe") and "/VERYSILENT" in ran[-1]
