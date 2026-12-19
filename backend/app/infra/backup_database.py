"""归档和恢复数据库级属性，数据库登录凭据仍由部署配置提供。"""

import json
import re
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from app.core.config import Settings
from app.core.crypto import CredentialCipher

FILENAME = "database-properties.enc"
PROPERTIES = """
    SELECT pg_get_userbyid(datdba) AS owner, pg_encoding_to_char(encoding) AS encoding,
           datcollate AS collation, datctype AS ctype, datlocprovider AS provider,
           daticulocale AS icu, datconnlimit AS connection_limit,
           has_database_privilege(current_user, oid, 'CONNECT') AS app_connect,
           has_database_privilege(current_user, oid, 'CREATE') AS app_create
    FROM pg_database WHERE datname = current_database()
"""


def inspect_database(db: psycopg.Connection) -> dict:
    with db.cursor(row_factory=dict_row) as cursor:
        properties = cursor.execute(PROPERTIES).fetchone()
        acl = cursor.execute("""
            SELECT CASE WHEN a.grantee = 0 THEN NULL ELSE pg_get_userbyid(a.grantee) END AS role,
                   a.privilege_type AS privilege, a.is_grantable AS grantable
            FROM pg_database d, LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
            WHERE d.datname = current_database()
            ORDER BY a.grantee, a.privilege_type
        """).fetchall()
        configuration = cursor.execute("""
            SELECT CASE WHEN s.setrole = 0 THEN NULL ELSE pg_get_userbyid(s.setrole) END AS role,
                   unnest(s.setconfig) AS setting
            FROM pg_db_role_setting s JOIN pg_database d ON d.oid = s.setdatabase
            WHERE d.datname = current_database()
        """).fetchall()
    if properties is None:
        raise ValueError("无法读取数据库属性")
    return {
        "properties": properties,
        "acl": sorted(acl, key=json.dumps),
        "settings": sorted(configuration, key=json.dumps),
    }


def capture(db: psycopg.Connection, settings: Settings, archive: Path) -> None:
    cipher = CredentialCipher(settings.app_secret_encryption_key.get_secret_value())
    (archive / FILENAME).write_text(cipher.encrypt(json.dumps(inspect_database(db))), encoding="ascii")


def read(settings: Settings, archive: Path) -> dict:
    cipher = CredentialCipher(settings.app_secret_encryption_key.get_secret_value())
    return json.loads(cipher.decrypt((archive / FILENAME).read_text(encoding="ascii")))


def checked_stage(stage: str) -> str:
    if re.fullmatch(r"makb_next_[0-9a-f]{32}", stage) is None:
        raise ValueError("恢复库标识无效")
    return stage


def commands(settings: Settings, archive: Path, stage: str, *, create: bool) -> str:
    metadata = read(settings, archive)
    properties = metadata["properties"]
    database = sql.Identifier(checked_stage(stage))
    owner = sql.Identifier(properties["owner"])
    if create:
        provider = {"c": sql.SQL("libc"), "i": sql.SQL("icu")}[properties["provider"]]
        create_database = sql.SQL(
            "CREATE DATABASE {} WITH TEMPLATE template0 ENCODING {} "
            "LC_COLLATE {} LC_CTYPE {} LOCALE_PROVIDER {} CONNECTION LIMIT {}"
        ).format(
            database, sql.Literal(properties["encoding"]), sql.Literal(properties["collation"]),
            sql.Literal(properties["ctype"]), provider, sql.Literal(properties["connection_limit"]),
        )
        if properties["provider"] == "i":
            create_database += sql.SQL(" ICU_LOCALE {}").format(sql.Literal(properties["icu"]))
        return create_database.as_string() + ";\n"

    statements = [
        sql.SQL("ALTER DATABASE {} OWNER TO {}").format(database, owner),
        sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC, {}").format(database, owner),
    ]
    for entry in metadata["acl"]:
        privilege = entry["privilege"]
        if privilege not in {"CONNECT", "CREATE", "TEMPORARY"}:
            raise ValueError("归档数据库授权类型无效")
        grantee = sql.Identifier(entry["role"]) if entry["role"] is not None else sql.SQL("PUBLIC")
        grant = sql.SQL("GRANT {} ON DATABASE {} TO {}").format(sql.SQL(privilege), database, grantee)
        if entry["grantable"]:
            grant += sql.SQL(" WITH GRANT OPTION")
        statements.append(grant)
    for config in metadata["settings"]:
        key, value = config["setting"].split("=", 1)
        command = sql.SQL("ALTER DATABASE {}").format(database)
        if config["role"] is not None:
            command = sql.SQL("ALTER ROLE {} IN DATABASE {}").format(
                sql.Identifier(config["role"]), database,
            )
        statements.append(sql.SQL("SELECT pg_catalog.set_config({}, {}, true)").format(
            sql.Literal(key), sql.Literal(value),
        ))
        statements.append(command + sql.SQL(" SET {} FROM CURRENT").format(sql.Identifier(key)))
    return ";\n".join(statement.as_string() for statement in statements) + ";\n"


def check_access(settings: Settings, archive: Path, stage: str, conninfo: str) -> None:
    expected = read(settings, archive)
    with psycopg.connect(conninfo, dbname=checked_stage(stage)) as db:
        actual = inspect_database(db)
    if actual != expected:
        raise ValueError("恢复库的数据库属性或应用访问权限与归档不符")
