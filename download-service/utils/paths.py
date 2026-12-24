"""路径工具函数 - 提供项目根目录和数据目录的路径"""
import os
import hashlib
from pathlib import Path

_project_root = None


def output_root(out=None) -> Path:
    """Resolve once against the caller's project, never the service installation."""
    return (Path(out).expanduser() if out else Path.cwd() / "outputs").resolve()


def run_directory(root: Path, label: str) -> Path:
    """Reserve a unique task directory even for concurrent jobs."""
    from itertools import count
    root.mkdir(parents=True, exist_ok=True)
    for number in count(1):
        folder = root / (label if number == 1 else f"{label}-{number}")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue


def get_project_root() -> Path:
    """获取项目根目录（基于本文件位置查找，缓存结果）"""
    global _project_root
    if _project_root is not None:
        return _project_root
    current = Path(__file__).resolve().parent
    while current != current.parent:
        if (current / "config.yaml").exists():
            _project_root = current
            return _project_root
        current = current.parent
    _project_root = Path(__file__).resolve().parent
    return _project_root


def account_scope() -> str:
    identity = "\0".join(os.environ.get(key, "").strip() for key in
                         ("MELTWATER_ACCOUNT_ID", "MELTWATER_USERNAME"))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]


def get_data_dir() -> Path:
    """获取数据目录"""
    data_dir = get_project_root() / "data" / account_scope()
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_data_path(filename: str) -> Path:
    """获取数据文件的完整路径"""
    if not filename or filename in {".", ".."} or any(c in filename for c in "/\\:"):
        raise ValueError("无效的缓存文件名，请核对 Search ID")
    return get_data_dir() / filename


def get_config_path(filename: str = "config.yaml") -> Path:
    """获取配置文件的完整路径（相对于项目根目录）"""
    return get_project_root() / filename
