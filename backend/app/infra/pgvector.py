from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.types import UserDefinedType


class Vector(UserDefinedType[str]):
    cache_ok = True

    def __init__(self, schema: str | None = None, dimensions: int | None = None):
        self.schema = schema
        self.dimensions = dimensions

    def get_col_spec(self, **_kwargs: Any) -> str:
        name = f"{quoted_schema(self.schema)}.vector" if self.schema else "vector"
        return f"{name}({self.dimensions})" if self.dimensions else name


def quoted_schema(schema: str) -> str:
    return '"' + schema.replace('"', '""') + '"'


def extension_schema(connection: Connection, extension: str) -> str:
    """查找扩展实际位置。限定类型和算符，保留应用原有的表搜索路径。"""
    schema = connection.scalar(
        text("""
            SELECT ns.nspname
            FROM pg_catalog.pg_extension ext
            JOIN pg_catalog.pg_namespace ns ON ns.oid = ext.extnamespace
            WHERE ext.extname = :extension
        """),
        {"extension": extension},
    )
    if schema is None:
        raise RuntimeError(f"数据库缺少 {extension} 扩展")
    return schema


def vector_schema(connection: Connection) -> str:
    return extension_schema(connection, "vector")


def search_schemas(connection: Connection) -> tuple[str, str]:
    # 已迁移的数据库在连接使用期间保持扩展命名空间，避免每次排序查两遍系统表。
    key = "qa_extension_schemas"
    if key not in connection.info:
        located = connection.execute(
            text("""
            SELECT ext.extname, ns.nspname
            FROM pg_catalog.pg_extension ext
            JOIN pg_catalog.pg_namespace ns ON ns.oid = ext.extnamespace
            WHERE ext.extname IN ('vector', 'pg_trgm')
        """)
        ).all()
        schemas: dict[str, str] = {extension: namespace for extension, namespace in located}
        if "vector" not in schemas or "pg_trgm" not in schemas:
            raise RuntimeError("数据库缺少问答检索扩展")
        connection.info[key] = (schemas["vector"], schemas["pg_trgm"])
    vector, trgm = connection.info[key]
    return vector, trgm
