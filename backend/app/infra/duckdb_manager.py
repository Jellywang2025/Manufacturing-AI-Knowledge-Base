import re
from pathlib import Path

import duckdb


def validate_workspace_segment(workspace_id: str | int) -> str:
    value = str(workspace_id)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", value):
        raise ValueError("无效的工作空间 ID")
    if re.fullmatch(r"con|prn|aux|nul|(?:com|lpt)[1-9]", value):
        raise ValueError("无效的工作空间 ID")
    return value


class DuckDBManager:
    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir).resolve()

    def connect(
        self, workspace_id: str | int, *, read_only: bool = False
    ) -> duckdb.DuckDBPyConnection:
        path = self.data_dir / f"{validate_workspace_segment(workspace_id)}.duckdb"
        if path.is_symlink():
            raise ValueError("工作空间数据文件不能是符号链接")
        if not read_only:
            self.data_dir.mkdir(parents=True, exist_ok=True)
        return duckdb.connect(str(path), read_only=read_only)
