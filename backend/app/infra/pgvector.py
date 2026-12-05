from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.types import UserDefinedType


class Vector(UserDefinedType[str]):
    cache_ok = True

    def __init__(self, schema: str | None = None):
        self.schema = schema

    def get_col_spec(self, **_kwargs: Any) -> str:
        return f"{quoted_schema(self.schema)}.vector" if self.schema else "vector"


def quoted_schema(schema: str) -> str:
    return '"' + schema.replace('"', '""') + '"'


def vector_schema(connection: Connection) -> str:
    """查找扩展实际位置。限定类型和算符，保留应用原有的表搜索路径。"""
    schema = connection.scalar(
        text("""
            SELECT ns.nspname
            FROM pg_catalog.pg_extension ext
            JOIN pg_catalog.pg_namespace ns ON ns.oid = ext.extnamespace
            WHERE ext.extname = 'vector'
        """)
    )
    if schema is None:
        raise RuntimeError("数据库缺少 pgvector 扩展")
    return schema
