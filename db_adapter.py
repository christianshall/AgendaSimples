"""
Camada única de acesso ao banco: Supabase (PostgreSQL), Turso (SQLite/libsql) ou SQL Server local.

O app escreve SQL no dialeto SQLite; execute_query e AdapterCursor traduzem
automaticamente para PostgreSQL (Supabase) ou T-SQL (SQL Server).
"""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from typing import Any, Iterable, Literal, Optional

try:
    import psycopg2
    import psycopg2.extras
except ImportError:
    psycopg2 = None

try:
    import pyodbc
except ImportError:
    pyodbc = None

from database import (
    _valor_linha,
    _get_connection_sqlite_turso,
    safe_close,
    safe_commit,
    safe_rollback,
    usar_banco_remoto,
)

Backend = Literal["postgres", "turso", "sqlite", "sqlserver"]

_LOGGED_BACKEND: Optional[str] = None


def _postgres_url() -> str:
    url = (
        os.environ.get("SUPABASE_DATABASE_URL")
        or os.environ.get("POSTGRES_URL")
        or os.environ.get("DATABASE_URL")
        or ""
    ).strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return url
    return ""


def get_backend() -> Backend:
    """postgres | turso | sqlite | sqlserver conforme variáveis de ambiente."""
    if _postgres_url():
        return "postgres"
    if usar_banco_remoto() or (os.environ.get("TURSO_DATABASE_URL") or "").strip():
        url = (os.environ.get("TURSO_DATABASE_URL") or os.environ.get("DATABASE_URL") or "").strip()
        token = (os.environ.get("TURSO_AUTH_TOKEN") or "").strip()
        if url and token:
            return "turso"
    odbc = _sql_server_connection_string()
    if odbc and pyodbc is not None:
        return "sqlserver"
    if odbc and pyodbc is None:
        print(
            "AVISO: SQL_SERVER_ODBC configurado mas pyodbc não está instalado; "
            "usando SQLite local."
        )
    return "sqlite"


def _sql_server_connection_string() -> str:
    explicit = (os.environ.get("SQL_SERVER_ODBC") or os.environ.get("SQLSERVER_ODBC") or "").strip()
    if explicit:
        return explicit
    if os.environ.get("USE_SQL_SERVER", "").lower() in ("1", "true", "yes"):
        server = os.environ.get("SQL_SERVER_HOST", "localhost")
        database = os.environ.get("SQL_SERVER_DATABASE", "AgendaSimples")
        driver = os.environ.get("SQL_SERVER_DRIVER", "ODBC Driver 17 for SQL Server")
        trusted = os.environ.get("SQL_SERVER_TRUSTED", "yes").lower() in ("1", "true", "yes")
        if trusted:
            return (
                f"Driver={{{driver}}};Server={server};Database={database};"
                "Trusted_Connection=yes;"
            )
        user = os.environ.get("SQL_SERVER_USER", "")
        pwd = os.environ.get("SQL_SERVER_PASSWORD", "")
        return (
            f"Driver={{{driver}}};Server={server};Database={database};"
            f"UID={user};PWD={pwd};"
        )
    return ""


def _log_backend_once() -> None:
    global _LOGGED_BACKEND
    backend = get_backend()
    if _LOGGED_BACKEND == backend:
        return
    _LOGGED_BACKEND = backend
    if backend == "postgres":
        print("Conectado ao Supabase (PostgreSQL) em Produção")
    elif backend == "turso":
        print("Conectado ao Turso em Produção")
    elif backend == "sqlserver":
        print("Usando SQL Server em Desenvolvimento")
    else:
        print("Usando Banco Local em Desenvolvimento (SQLite)")


def _replace_qmarks_with_percent_s(sql: str) -> str:
    """Substitui ? por %s fora de literais entre aspas simples."""
    out = []
    in_single = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_single = not in_single
            out.append(ch)
        elif ch == "?" and not in_single:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _limits_to_top(sql: str, max_passes: int = 24) -> str:
    """Converte cada LIMIT N no SELECT mais próximo anterior (subqueries inclusas)."""
    out = sql
    for _ in range(max_passes):
        match = re.search(r"\s+LIMIT\s+(\d+)\b", out, re.IGNORECASE)
        if not match:
            break
        n = match.group(1)
        prefix = out[: match.start()]
        selects = list(re.finditer(r"\bSELECT\b", prefix, re.IGNORECASE))
        if not selects:
            out = out[: match.start()] + out[match.end() :]
            continue
        sel = selects[-1]
        insert_at = sel.end()
        between = out[insert_at : match.start()]
        if re.search(r"\bTOP\s+\d+\b", between, re.IGNORECASE):
            out = out[: match.start()] + out[match.end() :]
            continue
        out = (
            out[:insert_at]
            + f" TOP {n} "
            + out[insert_at : match.start()]
            + out[match.end() :]
        )
    return out


def translate_sql(sql: str, backend: Optional[Backend] = None) -> str:
    """Traduz SQL canônico (SQLite) para o dialeto do backend ativo."""
    backend = backend or get_backend()
    out = sql.strip()

    if backend == "postgres":
        out = re.sub(r"\[([^\]]+)\]", r"\1", out)
        out = re.sub(
            r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
            "SERIAL PRIMARY KEY",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(r"\bIFNULL\s*\(", "COALESCE(", out, flags=re.IGNORECASE)
        out = re.sub(r"\bISNULL\s*\(", "COALESCE(", out, flags=re.IGNORECASE)
        out = re.sub(
            r"\bSELECT\s+last_insert_rowid\s*\(\s*\)",
            "SELECT LASTVAL()",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(
            r"substr\s*\(\s*COALESCE\s*\(\s*([^,]+?)\s*,\s*''\s*\)\s*,\s*1\s*,\s*10\s*\)",
            r"SUBSTRING(COALESCE(CAST(\1 AS TEXT), '') FROM 1 FOR 10)",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(
            r"\bsubstr\s*\(\s*([^,]+?)\s*,\s*1\s*,\s*10\s*\)",
            r"SUBSTRING(CAST(\1 AS TEXT) FROM 1 FOR 10)",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(r"\bClientes\b", "clientes", out)
        out = _replace_qmarks_with_percent_s(out)
        return out

    if backend == "sqlserver":
        out = re.sub(r"\[([^\]]+)\]", r"\1", out)
        out = re.sub(
            r"substr\s*\(\s*COALESCE\s*\(\s*([^,]+?)\s*,\s*''\s*\)\s*,\s*1\s*,\s*10\s*\)",
            r"CONVERT(VARCHAR(10), \1, 23)",
            out,
            flags=re.IGNORECASE,
        )
        out = re.sub(r"\bIFNULL\s*\(", "ISNULL(", out, flags=re.IGNORECASE)
        out = re.sub(r"\bADD\s+COLUMN\b", "ADD", out, flags=re.IGNORECASE)
        out = _limits_to_top(out)
        return out

    top_match = re.search(r"^\s*SELECT\s+TOP\s+(\d+)\s+", out, re.IGNORECASE)
    if top_match:
        n = top_match.group(1)
        out = re.sub(r"^\s*SELECT\s+TOP\s+\d+\s+", "SELECT ", out, count=1, flags=re.IGNORECASE)
        if not re.search(r"\s+LIMIT\s+\d+\s*;?\s*$", out, re.IGNORECASE):
            out = out.rstrip().rstrip(";") + f" LIMIT {n}"
    out = re.sub(r"\bISNULL\s*\(", "IFNULL(", out, flags=re.IGNORECASE)
    return out


class _PgRow(dict):
    """Linha híbrida para PostgreSQL: suporta row['col'], row[0] e row.col."""

    def __init__(self, columns: list[str], values: tuple[Any, ...]):
        super().__init__(zip(columns, values))
        self._values = tuple(values)
        self._columns = list(columns)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        if key in self:
            return super().__getitem__(key)
        kl = str(key).lower()
        for k, v in self.items():
            if k.lower() == kl:
                return v
        raise KeyError(key)

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class PostgresCursorWrapper:
    """Cursor PostgreSQL compatível com código legado SQLite/Turso."""

    def __init__(self, pg_cursor, conn):
        self._cursor = pg_cursor
        self._conn = conn
        self.lastrowid = None
        self.rowcount = 0

    def execute(self, sql: str, params=()):
        sql_exec = translate_sql(sql, "postgres")
        params_tuple = tuple(params) if params is not None else ()

        is_insert = bool(re.match(r"^\s*INSERT\s+INTO\b", sql_exec, re.IGNORECASE))
        has_returning = bool(re.search(r"\bRETURNING\b", sql_exec, re.IGNORECASE))
        has_id_col = not bool(
            re.match(r"^\s*INSERT\s+INTO\s+tb_configuracoes\b", sql_exec, re.IGNORECASE)
        )

        if is_insert and not has_returning and has_id_col:
            sql_try = sql_exec.rstrip().rstrip(";") + " RETURNING id"
            try:
                self._cursor.execute(sql_try, params_tuple)
                row = self._cursor.fetchone()
                self.lastrowid = int(row[0]) if row and row[0] is not None else None
                self.rowcount = getattr(self._cursor, "rowcount", 0) or 0
                return self
            except Exception:
                self._conn.rollback()

        self._cursor.execute(sql_exec, params_tuple)
        self.rowcount = getattr(self._cursor, "rowcount", 0) or 0
        if not is_insert:
            self.lastrowid = None
        return self

    def executemany(self, sql: str, seq_of_parameters):
        for p in seq_of_parameters:
            self.execute(sql, p)
        return self

    def executescript(self, sql: str):
        for stmt in sql.split(";"):
            chunk = stmt.strip()
            if chunk:
                self.execute(chunk)
        return self

    def _wrap(self, row):
        if row is None:
            return None
        if self._cursor.description:
            cols = [d[0] for d in self._cursor.description]
            return _PgRow(cols, row)
        return row

    def fetchone(self):
        return self._wrap(self._cursor.fetchone())

    def fetchall(self):
        return [self._wrap(r) for r in (self._cursor.fetchall() or [])]

    @property
    def description(self):
        return self._cursor.description


class PostgresConnectionWrapper:
    """Conexão PostgreSQL com autocommit=False e cursor compatível."""

    def __init__(self, raw_conn):
        self._conn = raw_conn

    def cursor(self):
        return PostgresCursorWrapper(self._conn.cursor(), self._conn)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def open_postgres_connection():
    if psycopg2 is None:
        raise RuntimeError(
            "psycopg2-binary não instalado. Adicione psycopg2-binary ao requirements.txt."
        )
    url = _postgres_url()
    if not url:
        raise RuntimeError("DATABASE_URL / SUPABASE_DATABASE_URL não configurada.")
    if "sslmode=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}sslmode=require"
    raw = psycopg2.connect(url)
    raw.autocommit = False
    return PostgresConnectionWrapper(raw)


def open_sqlserver_connection():
    if pyodbc is None:
        raise RuntimeError("pyodbc não instalado; configure Supabase/Turso ou instale pyodbc.")
    conn = pyodbc.connect(_sql_server_connection_string())
    conn.autocommit = False
    return conn


def get_connection():
    """Retorna conexão do backend ativo (PostgreSQL/Supabase, SQL Server ou SQLite/Turso)."""
    _log_backend_once()
    backend = get_backend()
    if backend == "postgres":
        return open_postgres_connection()
    if backend == "sqlserver":
        return open_sqlserver_connection()
    return _get_connection_sqlite_turso()


def _row_to_dict(cursor, row) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    try:
        cols = [d[0] for d in cursor.description]
        return {cols[i]: row[i] for i in range(len(cols))}
    except Exception:
        pass
    if hasattr(row, "keys"):
        return {k: row[k] for k in row.keys()}
    return {"_0": row}


def _rows_to_dicts(cursor, rows) -> list[dict[str, Any]]:
    result = []
    for row in rows or []:
        if isinstance(row, dict):
            result.append(dict(row))
        else:
            result.append(_row_to_dict(cursor, row))
    return result


def execute_query(
    sql: str,
    params: Optional[Iterable[Any]] = None,
    *,
    fetch: Literal["all", "one", "none"] = "all",
    conn=None,
    commit: bool = False,
) -> Any:
    """
    Executa SQL traduzido para o backend atual.
    Retorna lista de dicts (all), um dict/None (one) ou rowcount (none).
    """
    backend = get_backend()
    sql_exec = translate_sql(sql, backend)
    params_tuple = tuple(params) if params is not None else ()

    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()
    try:
        cursor = conn.cursor()
        if isinstance(cursor, PostgresCursorWrapper):
            cursor._cursor.execute(sql_exec, params_tuple)
        else:
            cursor.execute(sql_exec, params_tuple)

        if fetch == "none":
            if commit:
                safe_commit(conn)
            return cursor.rowcount
        if fetch == "one":
            row = cursor.fetchone()
            if commit:
                safe_commit(conn)
            if row is None:
                return None
            if isinstance(row, dict):
                return dict(row)
            return _row_to_dict(cursor, row)
        rows = cursor.fetchall()
        if commit:
            safe_commit(conn)
        return _rows_to_dicts(cursor, rows)
    except Exception:
        if owns_conn:
            safe_rollback(conn)
        raise
    finally:
        if owns_conn:
            safe_close(conn)


def execute_write(sql: str, params: Optional[Iterable[Any]] = None, *, conn=None) -> int:
    return int(
        execute_query(sql, params, fetch="none", conn=conn, commit=True) or 0
    )


def coluna_existe(tabela: str, coluna: str, *, conn=None) -> bool:
    backend = get_backend()
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()
    try:
        cursor = conn.cursor()
        if backend == "postgres":
            cursor.execute(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND LOWER(table_name) = LOWER(?)
                  AND LOWER(column_name) = LOWER(?)
                """,
                (tabela, coluna),
            )
            return cursor.fetchone() is not None
        if backend == "sqlserver":
            cursor.execute(
                """
                SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_NAME = ? AND COLUMN_NAME = ?
                """,
                (tabela, coluna),
            )
            return cursor.fetchone() is not None
        try:
            cursor.execute(f"PRAGMA table_info({tabela})")
            for row in cursor.fetchall() or []:
                if _valor_linha(row, 1, "name") == coluna:
                    return True
        except Exception:
            pass
        try:
            probe = translate_sql(f"SELECT {coluna} FROM {tabela} LIMIT 0", backend)
            cursor.execute(probe)
            return True
        except Exception:
            return False
    finally:
        if owns_conn:
            safe_close(conn)


def expr_data_yyyy_mm_dd(column_sql: str) -> str:
    """Expressão de data YYYY-MM-DD compatível com PostgreSQL, SQLite/Turso e SQL Server."""
    col = column_sql.strip()
    backend = get_backend()
    if backend == "postgres":
        return f"SUBSTRING(COALESCE(CAST({col} AS TEXT), '') FROM 1 FOR 10)"
    if backend == "sqlserver":
        return f"CONVERT(VARCHAR(10), {col}, 23)"
    return f"substr(COALESCE({col}, ''), 1, 10)"


@contextmanager
def connection_scope():
    conn = get_connection()
    try:
        yield conn
        safe_commit(conn)
    except Exception:
        safe_rollback(conn)
        raise
    finally:
        safe_close(conn)


def ensure_financeiro_schema(conn=None) -> None:
    """Garante tabelas/colunas críticas do financeiro no backend ativo."""
    ensure_app_schema(conn)
    try:
        from financeiro_service import limpar_cache_colunas_financeiro

        limpar_cache_colunas_financeiro()
    except Exception:
        pass


def ensure_app_schema(conn=None) -> None:
    """Garante schema completo conforme backend (PostgreSQL, Turso/SQLite ou SQL Server)."""
    from database import initialize_database_schema

    initialize_database_schema(conn)


def row_get(row: Any, *keys, index: int = 0, default=None):
    if row is None:
        return default
    if isinstance(row, dict):
        for k in keys:
            if k and k in row:
                return row[k]
            if k:
                kl = k.lower()
                for rk, rv in row.items():
                    if rk.lower() == kl:
                        return rv
        vals = list(row.values())
        if index < len(vals):
            return vals[index]
        return default
    return _valor_linha(row, index, keys[0] if keys else None) or default


class AdapterCursor:
    """Cursor compatível que traduz SQL em cada execute (para código legado)."""

    def __init__(self, conn):
        self._conn = conn
        self._cursor = conn.cursor()
        self.lastrowid = None
        self.rowcount = 0

    def execute(self, sql, params=()):
        if isinstance(self._cursor, PostgresCursorWrapper):
            self._cursor.execute(sql, params)
        else:
            sql_exec = translate_sql(sql)
            self._cursor.execute(sql_exec, tuple(params) if params is not None else ())
        self.rowcount = getattr(self._cursor, "rowcount", 0) or 0
        self.lastrowid = getattr(self._cursor, "lastrowid", None)
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    @property
    def description(self):
        return self._cursor.description


def cursor(conn) -> AdapterCursor:
    return AdapterCursor(conn)
