"""Windows launcher discovery without reading the machine's registry."""
from contextlib import nullcontext
import ntpath
import sys
from types import SimpleNamespace

import pytest

from maapetit.agent import start_game

HYP = r"Software\miHoYo\HYP"


@pytest.fixture
def registry(monkeypatch, tmp_path):
    values = {}

    def open_key(root, key):
        if key == HYP and not any(k.startswith(HYP + "\\") for k, _ in values):
            raise FileNotFoundError(key)
        return nullcontext(key)

    def query(key, name):
        if (key, name) not in values:
            raise FileNotFoundError(key)
        value = values[key, name]
        if isinstance(value, OSError):
            raise value
        return value if isinstance(value, tuple) else (value, 1)

    def children(key):
        assert key == HYP
        return sorted({k.split("\\")[3] for k, _ in values if k.startswith(HYP + "\\")})

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        REG_EXPAND_SZ=2, ExpandEnvironmentStrings=ntpath.expandvars,
        HKEY_CURRENT_USER=0, OpenKey=open_key, QueryValueEx=query,
        QueryInfoKey=lambda key: (len(children(key)), 0, 0),
        EnumKey=lambda key, index: children(key)[index],
    ))
    return values


def launcher(folder):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "launcher.exe"
    path.touch()
    return path.resolve()


@pytest.mark.parametrize("key", ["1_1", "1_2", "14_2"])
def test_hyp_install_path(registry, tmp_path, key):
    exe = launcher(tmp_path / key)
    registry[HYP + "\\" + key, "InstallPath"] = str(exe.parent)
    assert start_game.resolve_program("") == exe


@pytest.mark.parametrize("installed", [False, True])
def test_prefer_registered_game_in_separate_directory_tree(registry, tmp_path, installed):
    other = launcher(tmp_path / "other")
    target = launcher(tmp_path / "target")
    game = tmp_path / "games" / "PetitPlanet Game"
    game.mkdir(parents=True)
    if installed:
        (game / "PetitPlanet.exe").touch()
    registry[HYP + r"\1_1", "InstallPath"] = str(other.parent)
    registry[HYP + r"\1_1\hyg_cn", "GameInstallPath"] = str(tmp_path / "removed")
    registry[HYP + r"\1_2", "InstallPath"] = str(target.parent)
    registry[HYP + r"\1_2\hyg_cn", "GameInstallPath"] = str(game)
    assert start_game.resolve_program("") == target
    assert start_game.resolve_program(str(other)) == other


def test_game_path_only_and_invalid_entries(registry, tmp_path):
    exe = launcher(tmp_path / "target")
    game = exe.parent / "games" / "PetitPlanet Game"
    game.mkdir(parents=True)
    registry[HYP + r"\1_1", "InstallPath"] = 42
    registry[HYP + r"\1_2", "InstallPath"] = ""
    registry[HYP + r"\14_0\hyg_cn", "GameInstallPath"] = str(game)
    assert start_game.resolve_program("") == exe


def test_legacy_registry_and_config_fallback(registry, tmp_path):
    with pytest.raises(ValueError, match="未找到米哈游官方启动器"):
        start_game.resolve_program("")
    config = tmp_path / "PetitPlanet Launcher" / "config.ini"
    config.parent.mkdir()
    exe = launcher(tmp_path / "configured")
    config.write_text(f"[Download]\ngameDir={exe.parent}\n", encoding="utf-8")
    assert start_game.resolve_program("") == exe
    legacy = launcher(tmp_path / "legacy")
    registry[r"Software\PetitPlanet Launcher", ""] = str(legacy.parent)
    assert start_game.resolve_program("") == legacy


def test_known_key_still_works_when_enumeration_denied(registry, tmp_path, monkeypatch):
    def denied(key):
        raise PermissionError(key)

    monkeypatch.setattr(sys.modules["winreg"], "QueryInfoKey", denied)
    exe = launcher(tmp_path / "original")
    registry[HYP + r"\1_1", "InstallPath"] = str(exe.parent)
    assert start_game.resolve_program("") == exe


@pytest.mark.parametrize("existing", [True, False])
def test_install_path_never_searches_parents(registry, tmp_path, existing):
    unrelated = launcher(tmp_path / "unrelated")
    stale = unrelated.parent / "old"
    if existing:
        stale.mkdir()
    target = launcher(tmp_path / "target")
    registry[HYP + r"\1_1", "InstallPath"] = str(stale)
    registry[HYP + r"\1_2", "InstallPath"] = str(target.parent)
    assert start_game.resolve_program("") == target


def test_installed_game_beats_empty_directory_then_prefers_original_key(registry, tmp_path):
    old = launcher(tmp_path / "old")
    current = launcher(tmp_path / "current")
    for key, exe in [("1_1", old), ("1_2", current)]:
        game = exe.parent / "games" / "PetitPlanet Game"
        game.mkdir(parents=True)
        registry[rf"{HYP}\{key}", "InstallPath"] = str(exe.parent)
        registry[rf"{HYP}\{key}\hyg_cn", "GameInstallPath"] = str(game)
    (current.parent / "games/PetitPlanet Game/PetitPlanet.exe").touch()
    assert start_game.resolve_program("") == current
    (old.parent / "games/PetitPlanet Game/PetitPlanet.exe").touch()
    assert start_game.resolve_program("") == old


@pytest.mark.parametrize("existing", [True, False])
def test_game_path_does_not_search_unrelated_ancestors(registry, tmp_path, existing):
    unrelated = launcher(tmp_path / "unrelated")
    game = unrelated.parent / "games" / "PetitPlanet Game"
    if existing:
        game = game / "deeper"
        game.mkdir(parents=True)
    registry[HYP + r"\1_2\hyg_cn", "GameInstallPath"] = str(game)
    with pytest.raises(ValueError, match="未找到米哈游官方启动器"):
        start_game.resolve_program("")


@pytest.mark.parametrize("expand", [True, False])
def test_quoted_path_after_denied_key(registry, tmp_path, monkeypatch, expand):
    exe = launcher(tmp_path / "miHoYo Launcher")
    registry[HYP + r"\1_1", "InstallPath"] = PermissionError()
    monkeypatch.setenv("HYP_TEST_DIR", str(exe.parent))
    registry[HYP + r"\1_2", "InstallPath"] = ('"%HYP_TEST_DIR%"', 2) if expand else f'"{exe.parent}"'
    assert start_game.resolve_program("") == exe


def test_manual_game_path_takes_priority(registry, tmp_path):
    registry[HYP + r"\1_1", "InstallPath"] = str(launcher(tmp_path / "other").parent)
    exe = launcher(tmp_path / "manual")
    game = exe.parent / "games/PetitPlanet Game/PetitPlanet.exe"
    game.parent.mkdir(parents=True)
    game.touch()
    assert start_game.resolve_program(str(game)) == exe


def test_skip_failed_enumeration_entry(registry, tmp_path, monkeypatch):
    exe = launcher(tmp_path / "target")
    registry[HYP + r"\1_2", "InstallPath"] = str(tmp_path / "removed")
    registry[HYP + r"\1_3", "InstallPath"] = str(exe.parent)

    def enum_key(key, index):
        if index == 0:
            raise PermissionError(key)
        return "1_3"

    monkeypatch.setattr(sys.modules["winreg"], "EnumKey", enum_key)
    assert start_game.resolve_program("") == exe


def test_auto_discovery_excludes_drive_root(registry, tmp_path):
    root = tmp_path.parents[-1]
    registry[HYP + r"\1_2", "InstallPath"] = str(root)
    assert list(start_game._windows_launcher_candidates()) == []
    assert list(start_game._nearby_launchers(root / "games")) == [root / "games/launcher.exe"]


def test_issue_947_hyp_1_2_with_game_and_other_keys(registry, tmp_path):
    target = launcher(tmp_path / "miHoYo Launcher")
    game = target.parent / "games/PetitPlanet Game"
    game.mkdir(parents=True)
    (game / "PetitPlanet.exe").touch()
    registry[HYP + r"\1_2", "InstallPath"] = str(target.parent)
    registry[HYP + r"\1_2\hyg_cn", "GameInstallPath"] = str(game)
    for key in ("14_0", "14_2"):
        registry[rf"{HYP}\{key}", "InstallPath"] = str(launcher(tmp_path / key).parent)
    assert start_game.resolve_program("") == target


@pytest.mark.parametrize("scenario", ["empty", "installed", "shared"])
def test_registered_launcher_beats_inferred_parent(registry, tmp_path, scenario):
    target = launcher(tmp_path / "official")
    unrelated = launcher(tmp_path / "library")
    game = unrelated.parent / "games/PetitPlanet Game"
    game.mkdir(parents=True)
    if scenario != "empty":
        (game / "PetitPlanet.exe").touch()
    registry[HYP + r"\1_1", "InstallPath"] = str(tmp_path / "removed")
    registry[HYP + r"\1_1\hyg_cn", "GameInstallPath"] = str(game)
    registry[HYP + r"\1_2", "InstallPath"] = str(target.parent)
    if scenario == "shared":
        registry[HYP + r"\1_2\hyg_cn", "GameInstallPath"] = str(game)
    assert start_game.resolve_program("") == target


def test_duplicate_missing_launcher_checked_once(registry, tmp_path, monkeypatch):
    stale = tmp_path / "removed" / "launcher.exe"
    for key in ("1_1", "1_2"):
        registry[rf"{HYP}\{key}", "InstallPath"] = str(stale.parent)
    checked = []
    is_file = type(stale).is_file

    def track(path):
        if path == stale:
            checked.append(path)
        return is_file(path)

    monkeypatch.setattr(type(stale), "is_file", track)
    with pytest.raises(ValueError, match="未找到米哈游官方启动器"):
        start_game.resolve_program("")
    assert checked == [stale]


def test_legacy_search_stops_after_two_parents(registry, tmp_path):
    exe = launcher(tmp_path / "official")
    nested = exe.parent / "data/games/PetitPlanet Game"
    nested.mkdir(parents=True)
    registry[r"Software\PetitPlanet Launcher", ""] = str(nested)
    with pytest.raises(ValueError, match="未找到米哈游官方启动器"):
        start_game.resolve_program("")
    registry[r"Software\PetitPlanet Launcher", ""] = str(nested.parent)
    assert start_game.resolve_program("") == exe
