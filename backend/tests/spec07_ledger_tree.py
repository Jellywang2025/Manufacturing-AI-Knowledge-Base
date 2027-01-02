"""仅作未提交候选的独立验证。正式固定提交验收仍须走 spec07_ledger_chrome。

在隔离目录用单独索引读入完整树，保持 GIT_DIR 指向基线、GIT_INDEX_FILE 和
GIT_WORK_TREE 指向独立副本。禁用本地 pytest/字节码缓存，证据留在副本外。
独立验收人须先在该目录复核构建输入并用生产 Dockerfile 构建，镜像加
makb.ledger.tree=<树号> 标签，保留构建输出、真实镜像 ID 和隔离 Compose 资源清单。
另设 MAKB_07_LEDGER_BASE、MAKB_07_LEDGER_TREE、MAKB_07_LEDGER_IMAGE、
MAKB_07_LEDGER_PROJECT。与正式提交号互斥。其余条件、取证和逐笔硬停完全相同。
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.spec07_ledger_chrome import browser_environment, verified_pages
from tests.spec07_ledger_environment import IsolationError, verify_stack
from tests.spec07_production import Case
from tests.spec07_production_locks import lab  # noqa: F401

pytestmark = pytest.mark.slow


def _inspect(*args: str) -> str:
    return subprocess.check_output(args, cwd=Path(__file__).resolve().parents[2], text=True).strip()


def _require_copy(root: Path, index: Path) -> None:
    # GIT_WORK_TREE 能覆盖 show-toplevel，不能拿它自己证明已离开原检出。
    if not index.is_absolute() or index.resolve().is_relative_to(root):
        raise IsolationError("树取证要求副本外的绝对路径独立索引")
    entries = _inspect("git", "worktree", "list", "--porcelain", "-z").split("\0")
    checkouts = [Path(entry[9:]) for entry in entries if entry.startswith("worktree ")]
    if not checkouts or not all(path.is_absolute() for path in checkouts):
        raise IsolationError("无法核实原工作树目录")
    for path in checkouts:
        original = path.resolve()
        if root.is_relative_to(original) or original.is_relative_to(root):
            raise IsolationError("取证副本必须与所有已登记工作树分离")
        if index.resolve().is_relative_to(original):
            raise IsolationError("独立索引不得位于已登记工作树中")


def _identity(origin: str) -> Case:
    base, tree = (os.environ.get("MAKB_07_LEDGER_" + name, "") for name in ("BASE", "TREE"))
    if os.environ.get("MAKB_07_LEDGER_SHA") or not all(re.fullmatch(r"[a-f0-9]{40}", oid) for oid in (base, tree)):
        raise IsolationError("树取证要求固定 MAKB_07_LEDGER_BASE、MAKB_07_LEDGER_TREE，且与提交入口互斥")
    root = Path(__file__).resolve().parents[2]
    actual_root = Path(_inspect("git", "rev-parse", "--show-toplevel")).resolve()
    work_tree = Path(os.environ["GIT_WORK_TREE"]).resolve()
    if actual_root != root or work_tree != root:
        raise IsolationError("树取证要求使用当前独立副本")
    _require_copy(root, Path(os.environ["GIT_INDEX_FILE"]))
    if _inspect("git", "rev-parse", "HEAD") != base or _inspect("git", "cat-file", "-t", tree) != "tree":
        raise IsolationError("独立副本的基线或候选对象身份不符")
    _inspect("git", "diff", "--quiet", "--cached", tree, "--")
    _inspect("git", "diff", "--quiet", tree, "--")
    if _inspect("git", "ls-files", "--others"):
        raise IsolationError("独立副本含树外文件")
    return {"base_commit": base, "uncommitted_tree": tree, **verify_stack(origin, "tree", tree)}


def _verify(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, *, preflight: bool) -> None:
    mode = "ledger-tree-preflight" if preflight else "ledger-tree-samples"
    try:
        folder, origin, timeout = browser_environment(mode)
    except (OSError, ValueError) as error:
        pytest.fail(f"树取证配置无法核实（{type(error).__name__}）", pytrace=False)
    verified_pages(request, monkeypatch, folder, origin, timeout, "tree:" + os.environ.get("MAKB_07_LEDGER_TREE", ""),
                   lambda: _identity(origin), preflight=preflight)


def test_tree_preflight(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    _verify(request, monkeypatch, preflight=True)


def test_tree_samples(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    _verify(request, monkeypatch, preflight=False)
