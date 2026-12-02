"""ensure_env.py 合并/备份/原子写/编码回归（F-96 复审修复）。"""

from __future__ import annotations

import importlib.util
import os
import secrets
import stat
import sys
from pathlib import Path
from types import ModuleType

import pytest
from cryptography.fernet import Fernet

SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "dev" / "ensure_env.py"
ALL_KEYS = (
    "POSTGRES_USER",
    "POSTGRES_DB",
    "POSTGRES_PASSWORD",
    "REDIS_PASSWORD",
    "REDIS_VALIDATION_PASSWORD",
    "JWT_SECRET_KEY",
    "SETTINGS_ENCRYPTION_KEY",
)


def _load_ensure_env() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ensure_env", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass 处理字符串注解时需要模块已注册在 sys.modules
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ensure_env_module = _load_ensure_env()


def _write_env(root: Path, text: str) -> Path:
    env_path = root / ".devcontainer" / ".env"
    env_path.parent.mkdir(parents=True, exist_ok=True)
    # newline="" 保留传入的 CRLF，不按平台/文本模式转换
    env_path.write_text(text, encoding="utf-8", newline="")
    return env_path


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _backups(env_path: Path) -> list[Path]:
    return sorted(env_path.parent.glob(f"{env_path.name}.bak.*"))


def _script_backups(env_path: Path) -> list[Path]:
    """只匹配脚本生成的时间戳备份（`YYYYMMDDTHHMMSSffffffZ`），排除 `.bak.manual` 等。"""
    return sorted(env_path.parent.glob(f"{env_path.name}.bak.[0-9]*T*Z"))


def _value_of(env_path: Path, key: str) -> str:
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1]
    raise AssertionError(f"{key} not found in {env_path}")


def test_keeps_unknown_keys_and_values_without_truncation(tmp_path: Path) -> None:
    original = (
        "# 自定义凭据，不允许 ensure_env 删除\n"
        "TQ_USER=my-tq-user\n"
        'TQ_PASSWORD="p@ss word=a=b"\n'
        "\n"
        "ATS_ADMIN_USER=admin\n"
        "ATS_ADMIN_PASS=secret=with=equals\n"
        "POSTGRES_USER=autotrade\n"
        "POSTGRES_DB=autotrade\n"
        "POSTGRES_PASSWORD=keep-me\n"
        "REDIS_PASSWORD=keep-redis\n"
        "JWT_SECRET_KEY=keep-jwt\n"
    )
    env_path = _write_env(tmp_path, original)

    result = ensure_env_module.ensure_env(env_path)

    assert result.changed is True
    assert result.backup_path is not None
    written = env_path.read_text(encoding="utf-8")
    # 既有内容逐字节保留，缺失键只追加在末尾
    assert written.startswith(original)
    assert "SETTINGS_ENCRYPTION_KEY=" in written
    assert 'TQ_PASSWORD="p@ss word=a=b"\n' in written
    assert "ATS_ADMIN_PASS=secret=with=equals\n" in written
    assert "TQ_USER=my-tq-user\n" in written
    # 假绿修复：已有键不能被追加第二份
    for key in ALL_KEYS[:-1]:
        assert written.count(f"{key}=") == 1, key


def test_does_not_overwrite_existing_values(tmp_path: Path) -> None:
    valid_key = Fernet.generate_key().decode("ascii")
    original = (
        "POSTGRES_USER=autotrade\n"
        "POSTGRES_DB=autotrade\n"
        "POSTGRES_PASSWORD=custom-pg\n"
        "REDIS_PASSWORD=custom-redis\n"
        "REDIS_VALIDATION_PASSWORD=custom-validation\n"
        "JWT_SECRET_KEY=custom-jwt\n"
        f"SETTINGS_ENCRYPTION_KEY={valid_key}\n"
    )
    env_path = _write_env(tmp_path, original)

    result = ensure_env_module.ensure_env(env_path)

    assert result.changed is False
    assert env_path.read_text(encoding="utf-8") == original
    for key in ALL_KEYS:
        assert env_path.read_text(encoding="utf-8").count(f"{key}=") == 1, key


def test_generated_settings_key_is_valid_fernet(tmp_path: Path) -> None:
    env_path = tmp_path / ".devcontainer" / ".env"

    result = ensure_env_module.ensure_env(env_path)

    assert result.created is True
    key = _value_of(env_path, "SETTINGS_ENCRYPTION_KEY")
    # Fernet key 是 32 字节的 urlsafe-base64（44 字符，含 "="）
    assert len(key) == 44
    fernet = Fernet(key.encode("ascii"))
    assert fernet.decrypt(fernet.encrypt(b"probe")) == b"probe"


def test_existing_valid_fernet_key_is_preserved(tmp_path: Path) -> None:
    valid_key = Fernet.generate_key().decode("ascii")
    original = "".join(f"{key}={valid_key if key == 'SETTINGS_ENCRYPTION_KEY' else 'existing'}\n" for key in ALL_KEYS)
    env_path = _write_env(tmp_path, original)

    result = ensure_env_module.ensure_env(env_path)

    assert result.changed is False
    assert _value_of(env_path, "SETTINGS_ENCRYPTION_KEY") == valid_key


def test_blank_existing_key_is_reported_as_empty(tmp_path: Path) -> None:
    original = "".join(f"{key}=\n" for key in ALL_KEYS)
    env_path = _write_env(tmp_path, original)

    result = ensure_env_module.ensure_env(env_path)

    assert result.changed is False
    statuses = dict(result.statuses)
    # 空值不能伪装成"已有(保留)"，也不能被静默补值
    assert statuses["SETTINGS_ENCRYPTION_KEY"] == "已存在但为空"
    assert _value_of(env_path, "SETTINGS_ENCRYPTION_KEY") == ""
    written = env_path.read_text(encoding="utf-8")
    for key in ALL_KEYS:
        assert written.count(f"{key}=") == 1, key


def test_invalid_existing_key_is_left_untouched_and_main_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 旧版 ensure_env 生成的 43 字符 token_urlsafe 不是合法 Fernet key（F-96 复审）
    legacy_key = secrets.token_urlsafe(32)
    assert len(legacy_key) == 43
    original = "".join(f"{key}={legacy_key if key == 'SETTINGS_ENCRYPTION_KEY' else 'existing'}\n" for key in ALL_KEYS)
    env_path = _write_env(tmp_path, original)

    result = ensure_env_module.ensure_env(env_path)

    statuses = dict(result.statuses)
    assert result.changed is False
    # 非法值不掩盖、不替换、也不谎称新生成
    assert statuses["SETTINGS_ENCRYPTION_KEY"] == ensure_env_module.STATUS_INVALID_FERNET
    assert _value_of(env_path, "SETTINGS_ENCRYPTION_KEY") == legacy_key
    assert env_path.read_text(encoding="utf-8") == original

    assert ensure_env_module.main(root=tmp_path, argv=[]) == 1
    captured = capsys.readouterr()
    # 状态明确标记非法，stderr 给出可操作警告（不覆盖/删除原值）
    assert "已存在但非法" in captured.out
    assert "SETTINGS_ENCRYPTION_KEY" in captured.err
    assert "不是合法 Fernet key" in captured.err
    assert "不会覆盖或删除原值" in captured.err
    # 警告不得回显原值
    assert legacy_key not in captured.out + captured.err
    assert _value_of(env_path, "SETTINGS_ENCRYPTION_KEY") == legacy_key


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        ("valid", "invalid", ensure_env_module.STATUS_INVALID_FERNET),
        ("invalid", "valid", ensure_env_module.STATUS_KEPT),
        ("valid", "", ensure_env_module.STATUS_EMPTY),
    ],
)
def test_duplicate_settings_key_uses_last_value(tmp_path: Path, first: str, last: str, expected: str) -> None:
    # dotenv 语义：同一键多次出现以最后一次为准，状态必须与加载值一致
    valid_key = Fernet.generate_key().decode("ascii")
    first_value = valid_key if first == "valid" else first
    last_value = valid_key if last == "valid" else last
    others = "".join(f"{key}=existing\n" for key in ALL_KEYS if key != "SETTINGS_ENCRYPTION_KEY")
    original = f"SETTINGS_ENCRYPTION_KEY={first_value}\n{others}SETTINGS_ENCRYPTION_KEY={last_value}\n"
    env_path = _write_env(tmp_path, original)

    result = ensure_env_module.ensure_env(env_path)

    assert dict(result.statuses)["SETTINGS_ENCRYPTION_KEY"] == expected
    assert result.changed is False
    assert env_path.read_text(encoding="utf-8") == original


def test_missing_keys_are_appended_without_reordering(tmp_path: Path) -> None:
    original = "# 注释保留\nTQ_USER=tq\n\nATS_ADMIN_USER=admin\n"
    env_path = _write_env(tmp_path, original)

    result = ensure_env_module.ensure_env(env_path)

    written = env_path.read_text(encoding="utf-8")
    assert written.startswith(original)
    for key in ensure_env_module.REQUIRED_KEYS:
        assert f"{key}=" in written
    # 注释与空行位置未被重排
    assert written.splitlines()[:4] == ["# 注释保留", "TQ_USER=tq", "", "ATS_ADMIN_USER=admin"]
    assert result.created is False


def test_crlf_newlines_are_preserved_byte_for_byte(tmp_path: Path) -> None:
    original = "# 注释\r\nTQ_USER=tq\r\nPOSTGRES_USER=autotrade\r\n"
    env_path = _write_env(tmp_path, original)
    before = env_path.read_bytes()

    result = ensure_env_module.ensure_env(env_path)

    written = env_path.read_bytes()
    # 既有内容逐字节不变，追加行沿用 CRLF，不允许出现孤立的 LF
    assert written.startswith(before)
    assert written.count(b"\r\n") >= len(ensure_env_module.REQUIRED_KEYS)
    assert b"\n" not in written.replace(b"\r\n", b"")
    assert result.backup_path is not None
    assert result.backup_path.read_bytes() == before


def test_no_change_does_not_write_or_backup(tmp_path: Path) -> None:
    valid_key = Fernet.generate_key().decode("ascii")
    all_keys = "".join(
        f"{key}={valid_key if key == 'SETTINGS_ENCRYPTION_KEY' else default or 'existing'}\n"
        for key, default in ensure_env_module.REQUIRED_KEYS.items()
    )
    env_path = _write_env(tmp_path, all_keys)
    before = env_path.read_bytes()
    before_mtime = env_path.stat().st_mtime_ns

    result = ensure_env_module.ensure_env(env_path)

    assert result.changed is False
    assert result.backup_path is None
    assert _backups(env_path) == []
    assert env_path.read_bytes() == before
    assert env_path.stat().st_mtime_ns == before_mtime


def test_backup_contains_original_and_permissions_are_0600(tmp_path: Path) -> None:
    original = "TQ_USER=tq\nPOSTGRES_USER=autotrade\n"
    env_path = _write_env(tmp_path, original)

    result = ensure_env_module.ensure_env(env_path)

    backups = _backups(env_path)
    assert len(backups) == 1
    assert result.backup_path == backups[0]
    assert backups[0].read_text(encoding="utf-8") == original
    assert _mode(backups[0]) == 0o600
    assert _mode(env_path) == 0o600
    # 临时文件前缀是 `<env 文件名>.`（.env.xxx.tmp），glob 必须用真实前缀，避免断言假绿
    assert list(env_path.parent.glob(f"{env_path.name}.*.tmp")) == []


def test_creates_absent_file_without_backup(tmp_path: Path) -> None:
    env_path = tmp_path / ".devcontainer" / ".env"

    result = ensure_env_module.ensure_env(env_path)

    assert result.created is True
    assert result.changed is True
    assert result.backup_path is None
    assert _backups(env_path) == []
    written = env_path.read_text(encoding="utf-8")
    for key in ensure_env_module.REQUIRED_KEYS:
        assert f"{key}=" in written
    assert _mode(env_path) == 0o600


def test_backup_failure_refuses_to_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = "TQ_USER=tq\n"
    env_path = _write_env(tmp_path, original)
    real_open = os.open

    def _fail_open(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int, mode: int = 0o777) -> int:
        if ".bak." in str(path):
            raise OSError("disk full")
        return real_open(path, flags, mode)

    monkeypatch.setattr(ensure_env_module.os, "open", _fail_open)

    with pytest.raises(OSError, match="disk full"):
        ensure_env_module.ensure_env(env_path)

    assert env_path.read_bytes() == original.encode("utf-8")
    assert _backups(env_path) == []


def test_backup_collision_keeps_existing_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original = "TQ_USER=tq\n"
    env_path = _write_env(tmp_path, original)
    existing = env_path.parent / ".env.bak.20260101T000000000000Z"
    existing.write_text("previous\n", encoding="utf-8")
    real_open = os.open

    def _collide(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int, mode: int = 0o777) -> int:
        if ".bak." in str(path):
            raise FileExistsError("backup exists")
        return real_open(path, flags, mode)

    monkeypatch.setattr(ensure_env_module.os, "open", _collide)

    # O_EXCL 碰撞必须直接失败，不能把已存在的备份当半成品删掉
    with pytest.raises(FileExistsError):
        ensure_env_module.ensure_env(env_path)

    assert existing.read_text(encoding="utf-8") == "previous\n"
    assert env_path.read_text(encoding="utf-8") == original
    assert ensure_env_module.main(root=tmp_path, argv=[]) == 1
    assert "原文件未改动" in capsys.readouterr().err
    assert existing.read_text(encoding="utf-8") == "previous\n"
    assert env_path.read_text(encoding="utf-8") == original


def test_atomic_write_failure_leaves_no_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = "TQ_USER=tq\n"
    env_path = _write_env(tmp_path, original)

    def _fail_replace(_src: object, _dst: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(ensure_env_module.os, "replace", _fail_replace)

    with pytest.raises(OSError, match="replace failed"):
        ensure_env_module.ensure_env(env_path)

    assert env_path.read_text(encoding="utf-8") == original
    assert list(env_path.parent.glob(f"{env_path.name}.*.tmp")) == []


def test_non_utf8_file_gives_readable_error_and_is_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env_path = tmp_path / ".devcontainer" / ".env"
    env_path.parent.mkdir(parents=True)
    invalid = b"TQ_USER=\xff\xfe\x00\n"
    env_path.write_bytes(invalid)

    with pytest.raises(ensure_env_module.EnvFileError, match="UTF-8"):
        ensure_env_module.ensure_env(env_path)

    assert env_path.read_bytes() == invalid
    assert _backups(env_path) == []
    # main 只给可读错误，不把 traceback 抛给调用者
    assert ensure_env_module.main(root=tmp_path, argv=[]) == 1
    assert "不是合法 UTF-8" in capsys.readouterr().err


def test_prunes_old_backups(tmp_path: Path) -> None:
    env_path = _write_env(tmp_path, "TQ_USER=tq\n")
    for index in range(7):
        # 真实时间戳格式：YYYYMMDDTHHMMSSffffffZ
        (env_path.parent / f".env.bak.19990101T000000{index:06d}Z").write_text("old\n", encoding="utf-8")

    result = ensure_env_module.ensure_env(env_path, backup_keep=5)

    remaining = _script_backups(env_path)
    assert len(remaining) == 5
    assert result.backup_path in remaining
    assert len(result.pruned_backups) == 3


def test_prune_keeps_manual_backup(tmp_path: Path) -> None:
    env_path = _write_env(tmp_path, "TQ_USER=tq\n")
    manual = env_path.parent / ".env.bak.manual"
    manual.write_text("manual\n", encoding="utf-8")
    for index in range(7):
        (env_path.parent / f".env.bak.19990101T000000{index:06d}Z").write_text("old\n", encoding="utf-8")

    result = ensure_env_module.ensure_env(env_path, backup_keep=5)

    # 手工备份不是脚本产物，清理时必须原样保留
    assert manual.read_text(encoding="utf-8") == "manual\n"
    assert manual not in result.pruned_backups
    assert len(_script_backups(env_path)) == 5
    assert len(result.pruned_backups) == 3


def test_main_prints_status_but_not_secret_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_path = _write_env(tmp_path, "TQ_USER=tq\nPOSTGRES_PASSWORD=custom-pg\n")

    assert ensure_env_module.main(root=tmp_path, argv=[]) == 0

    output = capsys.readouterr().out
    assert "SETTINGS_ENCRYPTION_KEY: 新生成" in output
    assert "历史备份" in output
    written = env_path.read_text(encoding="utf-8")
    for line in written.splitlines():
        _, _, value = line.partition("=")
        if value:
            assert value not in output


def test_cli_accepts_dev_and_rejects_unknown_env(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert ensure_env_module.main(root=tmp_path, argv=["--env", "dev"]) == 0
    assert (tmp_path / ".devcontainer" / ".env").exists()

    with pytest.raises(SystemExit) as excinfo:
        ensure_env_module.main(root=tmp_path, argv=["--env", "prod"])

    assert excinfo.value.code == 2
    assert "invalid choice" in capsys.readouterr().err
