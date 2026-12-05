"""卸载向导与删除数据脚本的行为测试。

重点验证破坏性逻辑的安全边界：默认保留、只有明确选择才删除、路径异常时绝不动作。

**目录结构必须与飞牛真机一致**：TRIM_APPDEST 指向 /var/apps/<app>/target，
数据在 /var/apps/<app>/shares/<app>/{etc,data}。0.2.0-27 及以前的测试把
临时目录直接当 TRIM_APPDEST，等于和错误实现共同假设，所以测试全绿但线上失效。
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CMD_DIR = ROOT / "fpk" / "cmd"
WIZARD = ROOT / "fpk" / "wizard" / "uninstall"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="需要 bash 才能执行生命周期脚本")


def _prepare(tmp_path: Path, singular: bool = False):
    """按飞牛真机结构造目录，返回 (TRIM_APPDEST, 数据共享目录)。"""
    root = tmp_path / "apps" / "sparkkeeper"
    dest = root / "target"
    dest.mkdir(parents=True)
    share = root / ("share" if singular else "shares") / "sparkkeeper"
    (share / "etc").mkdir(parents=True)
    (share / "data").mkdir(parents=True)
    (share / "etc" / "config.json").write_text("{}", encoding="utf-8")
    (share / "data" / "state.db").write_text("x", encoding="utf-8")
    return dest, share


def _run(script: str, appdest: str, wizard_value=None, pkgtmp: Path | None = None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("wizard_")}
    env.pop("TRIM_APPDEST", None)
    env.pop("TRIM_PKGTMP", None)
    env["TRIM_APPDEST"] = appdest
    if pkgtmp is not None:
        pkgtmp.mkdir(parents=True, exist_ok=True)
        env["TRIM_PKGTMP"] = str(pkgtmp)
    if wizard_value is not None:
        env["wizard_delete_data"] = wizard_value
    result = subprocess.run(
        [BASH, str(CMD_DIR / script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return result


def test_wizard_declares_choice_default_keep():
    data = json.loads(WIZARD.read_text(encoding="utf-8"))
    items = data[0]["items"]
    choice = [i for i in items if i.get("field") == "wizard_delete_data"]
    assert len(choice) == 1, "卸载向导必须有且只有一个数据处理选项"
    assert choice[0]["initValue"] == "keep", "默认必须是不删除"
    values = {o["value"] for o in choice[0]["options"]}
    assert values == {"keep", "delete"}, "必须同时提供保留与删除两个选项"
    assert any(i.get("type") == "tips" for i in items), "需要有保留/删除的说明文字"


@pytest.mark.parametrize("script", ["uninstall_init", "uninstall_callback"])
def test_deletes_real_app_layout(tmp_path, script):
    """核心回归：TRIM_APPDEST=/var/apps/app/target 形态下必须删到数据。

    0.2.0-27 及以前把 TRIM_APPDEST 当应用根，拼出 .../target/shares/... 并不存在，
    选「删除所有数据」后什么都没删。这条测试就是钉死该行为。
    """
    dest, share = _prepare(tmp_path)
    _run(script, str(dest).replace("\\", "/"), "delete", tmp_path / "pkgtmp")

    assert not (share / "etc").exists(), "etc 必须被删除"
    assert not (share / "data").exists(), "data 必须被删除"


@pytest.mark.parametrize("script", ["uninstall_init", "uninstall_callback"])
def test_deletes_when_appdest_without_target_suffix(tmp_path, script):
    """TRIM_APPDEST 若不带 target 后缀，按父目录推导也必须能删到。"""
    dest, share = _prepare(tmp_path)
    app_dir = dest.parent / "app"
    dest.rename(app_dir)

    _run(script, str(app_dir).replace("\\", "/"), "delete", tmp_path / "pkgtmp")

    assert not (share / "etc").exists()
    assert not (share / "data").exists()


@pytest.mark.parametrize("script", ["uninstall_init", "uninstall_callback"])
@pytest.mark.parametrize("value", [None, "keep", "KEEP", "false", "0", "", "no"])
def test_data_kept_unless_explicitly_enabled(tmp_path, script, value):
    dest, share = _prepare(tmp_path)
    _run(script, str(dest).replace("\\", "/"), value, tmp_path / "pkgtmp")

    assert (share / "etc" / "config.json").exists()
    assert (share / "data" / "state.db").exists()


@pytest.mark.parametrize("script", ["uninstall_init", "uninstall_callback"])
@pytest.mark.parametrize("value", ["delete", "DELETE", "true", "1", "yes", "on"])
def test_data_removed_when_enabled(tmp_path, script, value):
    dest, share = _prepare(tmp_path)
    _run(script, str(dest).replace("\\", "/"), value, tmp_path / "pkgtmp")

    assert not (share / "etc").exists()
    assert not (share / "data").exists()


@pytest.mark.parametrize("script", ["uninstall_init", "uninstall_callback"])
def test_empty_appdest_never_deletes(tmp_path, script):
    dest, share = _prepare(tmp_path)
    _run(script, "", "delete", tmp_path / "pkgtmp")

    assert (share / "etc" / "config.json").exists()
    assert (share / "data" / "state.db").exists()


@pytest.mark.parametrize("script", ["uninstall_init", "uninstall_callback"])
def test_only_etc_and_data_are_removed(tmp_path, script):
    dest, share = _prepare(tmp_path)
    (share / "note.txt").write_text("keep me", encoding="utf-8")

    _run(script, str(dest).replace("\\", "/"), "delete", tmp_path / "pkgtmp")

    assert not (share / "etc").exists()
    assert not (share / "data").exists()
    assert (share / "note.txt").exists(), "只删 etc/data，不碰共享目录里的其他文件"


@pytest.mark.parametrize("script", ["uninstall_init", "uninstall_callback"])
def test_other_app_shares_untouched(tmp_path, script):
    """同一 apps 目录下的其他应用不能被牵连。"""
    dest, share = _prepare(tmp_path)
    other = tmp_path / "apps" / "otherapp" / "shares" / "otherapp" / "etc"
    other.mkdir(parents=True)
    (other / "keep.json").write_text("{}", encoding="utf-8")

    _run(script, str(dest).replace("\\", "/"), "delete", tmp_path / "pkgtmp")

    assert (other / "keep.json").exists(), "其他应用的数据目录不得被删除"


@pytest.mark.parametrize("script", ["uninstall_init", "uninstall_callback"])
def test_writes_diagnostic_log(tmp_path, script):
    dest, share = _prepare(tmp_path)
    logdir = tmp_path / "pkgtmp"
    _run(script, str(dest).replace("\\", "/"), "delete", logdir)

    log = (logdir / "sparkkeeper-uninstall.log").read_text(encoding="utf-8", errors="ignore")
    assert "delete:" in log, "必须留下删除轨迹便于排障"
    assert "sparkkeeper/shares/sparkkeeper" in log


@pytest.mark.parametrize("script", ["uninstall_init", "uninstall_callback"])
def test_symlink_to_foreign_dir_is_refused(tmp_path, script):
    """共享目录是软链、且指向别家目录时不得删（0.2.0-34）。

    旧实现只校验链接路径本身像不像本应用，随后按 readlink -f 的真实路径删，
    软链一旦指错（或被人故意指过去），删掉的就是别人的 etc、data。
    """
    root = tmp_path / "apps" / "sparkkeeper"
    dest = root / "target"
    dest.mkdir(parents=True)
    (root / "shares").mkdir(parents=True)

    foreign = tmp_path / "elsewhere" / "otherdata"
    (foreign / "etc").mkdir(parents=True)
    (foreign / "data").mkdir(parents=True)
    (foreign / "etc" / "keep.json").write_text("{}", encoding="utf-8")

    link = root / "shares" / "sparkkeeper"
    try:
        os.symlink(foreign, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不允许创建目录软链接")

    _run(script, str(dest).replace("\\", "/"), "delete", tmp_path / "pkgtmp")

    assert (foreign / "etc" / "keep.json").exists(), "软链指向的别家目录不得被删除"
    log = (tmp_path / "pkgtmp" / "sparkkeeper-uninstall.log").read_text(encoding="utf-8", errors="ignore")
    assert "unsafe symlink" in log, "拒绝时必须在日志里写清楚原因"
