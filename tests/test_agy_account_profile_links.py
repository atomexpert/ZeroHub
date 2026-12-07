"""Regression coverage for self-healing links in an isolated Google AI profile."""

import os
from pathlib import Path

import pytest


def _is_link(config, path: Path) -> bool:
    return os.path.isjunction(path) if config.IS_WINDOWS else path.is_symlink()


@pytest.fixture
def agy_profile(tmp_path, monkeypatch):
    from app import config

    homes = tmp_path / "cli_homes"
    shared = tmp_path / "shared_agy_data"
    for name in ("builtin", "mcp"):
        (shared / name).mkdir(parents=True)
        (shared / name / "shared.txt").write_bytes(b"shared data")
    monkeypatch.setattr(config, "CLI_HOMES_DIR", homes)
    monkeypatch.setattr(config, "AGY_CLI_DATA_DIR", shared)
    account_id = "agy_fixture"
    account_data = homes / "_agy_accounts" / account_id / "antigravity-cli"
    yield config, homes, shared, account_id, account_data
    config.cleanup_agy_account_dirs(account_id)


def test_repeated_profile_preparation_accepts_existing_links(agy_profile):
    config, homes, shared, account_id, account_data = agy_profile
    home = config.ensure_user_agy_account_home("admin", account_id)
    links = {
        home / ".gemini" / "config": homes / "admin" / ".gemini" / "config",
        home / ".gemini" / "antigravity-cli": account_data,
        account_data / "builtin": shared / "builtin",
        account_data / "mcp": shared / "mcp",
    }

    assert config.ensure_user_agy_account_home("admin", account_id) == home
    for link, target in links.items():
        assert _is_link(config, link)
        assert link.resolve(strict=True) == target.resolve(strict=True)


def test_fresh_environment_creates_shared_dirs_and_links_immediately(tmp_path, monkeypatch):
    from app import config

    homes = tmp_path / "cli_homes"
    shared = tmp_path / "fresh_shared_agy_data"
    monkeypatch.setattr(config, "CLI_HOMES_DIR", homes)
    monkeypatch.setattr(config, "AGY_CLI_DATA_DIR", shared)
    account_id = "agy_fresh"
    account_data = homes / "_agy_accounts" / account_id / "antigravity-cli"

    assert not (shared / "builtin").exists()
    assert not (shared / "mcp").exists()

    try:
        config.ensure_user_agy_account_home("admin", account_id)
        for name in ("builtin", "mcp"):
            assert (shared / name).is_dir()
            link = account_data / name
            assert _is_link(config, link)
            assert link.resolve(strict=True) == (shared / name).resolve(strict=True)
    finally:
        config.cleanup_agy_account_dirs(account_id)


def test_empty_conflicting_directory_is_replaced_without_backup(agy_profile):
    config, _, shared, account_id, account_data = agy_profile
    occupied = account_data / "builtin"
    occupied.mkdir(parents=True)

    config.ensure_user_agy_account_home("admin", account_id)

    assert _is_link(config, occupied)
    assert occupied.resolve(strict=True) == (shared / "builtin").resolve(strict=True)
    assert not occupied.with_name("builtin.backup").exists()


@pytest.mark.parametrize("occupied_kind", ["directory", "file"])
def test_auto_park_occupied_path_and_incremental_backups(agy_profile, tmp_path, occupied_kind):
    config, _, shared, account_id, account_data = agy_profile
    occupied = account_data / "builtin"
    occupied.parent.mkdir(parents=True, exist_ok=True)
    external_dir = tmp_path / "external_nested_target"
    external_dir.mkdir()
    (external_dir / "outside.txt").write_bytes(b"must not be copied")

    if occupied_kind == "directory":
        occupied.mkdir()
        (occupied / "keep.txt").write_bytes(b"existing profile data")
        (occupied / "nested").mkdir()
        (occupied / "nested" / "extra.txt").write_bytes(b"nested fresh data")
        (occupied / "shared.txt").write_bytes(b"conflicting local copy")
        config._agy_link(occupied / "nested_link", external_dir)
    else:
        occupied.write_bytes(b"existing profile file")

    config.ensure_user_agy_account_home("admin", account_id)

    backup_first = occupied.with_name("builtin.backup")
    assert _is_link(config, occupied)
    assert occupied.resolve(strict=True) == (shared / "builtin").resolve(strict=True)
    assert (shared / "builtin" / "shared.txt").read_bytes() == b"shared data"

    if occupied_kind == "directory":
        assert backup_first.is_dir()
        assert (backup_first / "keep.txt").read_bytes() == b"existing profile data"
        assert (backup_first / "nested" / "extra.txt").read_bytes() == b"nested fresh data"
        assert (backup_first / "shared.txt").read_bytes() == b"conflicting local copy"
        assert (shared / "builtin" / "keep.txt").read_bytes() == b"existing profile data"
        assert (shared / "builtin" / "nested" / "extra.txt").read_bytes() == b"nested fresh data"
        assert not (shared / "builtin" / "nested_link").exists()
        assert (external_dir / "outside.txt").read_bytes() == b"must not be copied"
    else:
        assert backup_first.is_file()
        assert backup_first.read_bytes() == b"existing profile file"

    # Trigger a second conflict while builtin.backup already exists -> builtin.backup.1
    config._unlink_reparse_point(occupied)
    if occupied_kind == "directory":
        occupied.mkdir()
        (occupied / "second.txt").write_bytes(b"second conflict data")
    else:
        occupied.write_bytes(b"second conflict file")

    config.ensure_user_agy_account_home("admin", account_id)

    backup_second = occupied.with_name("builtin.backup.1")
    assert _is_link(config, occupied)
    assert occupied.resolve(strict=True) == (shared / "builtin").resolve(strict=True)
    assert (shared / "builtin" / "shared.txt").read_bytes() == b"shared data"

    if occupied_kind == "directory":
        assert (backup_first / "keep.txt").read_bytes() == b"existing profile data"
        assert (backup_second / "second.txt").read_bytes() == b"second conflict data"
    else:
        assert backup_first.read_bytes() == b"existing profile file"
        assert backup_second.read_bytes() == b"second conflict file"


def test_rebinds_stale_and_broken_links_preserving_old_target(agy_profile, tmp_path):
    config, _, shared, account_id, account_data = agy_profile
    old_shared_builtin = tmp_path / "old_shared" / "builtin"
    old_shared_builtin.mkdir(parents=True)
    (old_shared_builtin / "old.txt").write_bytes(b"old target data")

    vanished_mcp = tmp_path / "vanished_shared" / "mcp"
    vanished_mcp.mkdir(parents=True)

    builtin_link = account_data / "builtin"
    mcp_link = account_data / "mcp"
    config._agy_link(builtin_link, old_shared_builtin)
    config._agy_link(mcp_link, vanished_mcp)
    vanished_mcp.rmdir()

    assert _is_link(config, builtin_link)
    assert builtin_link.resolve(strict=True) == old_shared_builtin.resolve(strict=True)
    assert config._is_junction_or_symlink(mcp_link)
    assert not mcp_link.exists()

    config.ensure_user_agy_account_home("admin", account_id)

    assert _is_link(config, builtin_link)
    assert builtin_link.resolve(strict=True) == (shared / "builtin").resolve(strict=True)
    assert (old_shared_builtin / "old.txt").read_bytes() == b"old target data"

    assert _is_link(config, mcp_link)
    assert mcp_link.resolve(strict=True) == (shared / "mcp").resolve(strict=True)


def test_busy_directory_permission_error_falls_back_and_recovers_later(agy_profile, monkeypatch):
    config, _, shared, account_id, account_data = agy_profile
    occupied = account_data / "builtin"
    occupied.mkdir(parents=True)
    (occupied / "busy.txt").write_bytes(b"locked by parallel agy")

    orig_rename = Path.rename
    block_rename = True

    def _guarded_rename(self, target):
        if block_rename and self == occupied:
            raise PermissionError(13, "Access is denied", str(self))
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", _guarded_rename)

    home = config.ensure_user_agy_account_home("admin", account_id)
    assert home.is_dir()
    assert occupied.is_dir()
    assert not config._is_junction_or_symlink(occupied)
    assert (occupied / "busy.txt").read_bytes() == b"locked by parallel agy"
    assert not occupied.with_name("builtin.backup").exists()
    assert _is_link(config, account_data / "mcp")
    assert (account_data / "mcp").resolve(strict=True) == (shared / "mcp").resolve(strict=True)

    # Once the lock clears, the next run switches cleanly to the junction.
    block_rename = False
    config.ensure_user_agy_account_home("admin", account_id)
    assert _is_link(config, occupied)
    assert occupied.resolve(strict=True) == (shared / "builtin").resolve(strict=True)
    assert (occupied.with_name("builtin.backup") / "busy.txt").read_bytes() == b"locked by parallel agy"
