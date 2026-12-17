"""Слой доступа к PostgreSQL для телефонного справочника."""
from __future__ import annotations

from dataclasses import dataclass
import time

import psycopg
from psycopg import sql

from sql_guard import validate_readonly_query
from validators import validate_record

# Настройки SQL-консоли
SQL_CONSOLE_MAX_ROWS = 1000
SQL_CONSOLE_TIMEOUT_MS = 5000

class QueryError(Exception):
    """Ошибка валидации запроса."""
    pass


class Database:
    def __init__(self) -> None:
        self.conn: psycopg.Connection | None = None
        self._main_cols = {}  # Сюда сохраним точные имена колонок
        self.ro_conn: psycopg.Connection | None = None  # соединение только для SQL-консоли

    def connect(self, host: str, port: int, dbname: str, user: str, password: str) -> None:
        self.close()
        self.conn = psycopg.connect(
            host=host, port=port, dbname=dbname, user=user, password=password,
            connect_timeout=5, autocommit=True, options="-c statement_timeout=10000"
        )
        self._main_cols = self._get_main_columns()

        # Отдельное соединение для SQL-консоли: любая транзакция в нём READ ONLY,
        # поэтому даже при ошибке в проверке текста записать в БД через консоль нельзя.
        # standard_conforming_strings=on гарантирует, что разбор кавычек в sql_guard
        # совпадает с разбором на сервере.
        try:
            self.ro_conn = psycopg.connect(
                host=host, port=port, dbname=dbname, user=user, password=password,
                connect_timeout=5, autocommit=False,
                options=("-c default_transaction_read_only=on "
                         "-c standard_conforming_strings=on "
                         f"-c statement_timeout={SQL_CONSOLE_TIMEOUT_MS} "
                         "-c idle_in_transaction_session_timeout=30000"),
            )
            self.ro_conn.read_only = True
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.ro_conn is not None:
            self.ro_conn.close()
            self.ro_conn = None
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def _require_conn(self) -> psycopg.Connection:
        if self.conn is None:
            raise QueryError("Нет подключения к базе данных")
        return self.conn

    def _get_main_columns(self) -> dict:
        """Автоматически определяет точные имена колонок в таблице main."""
        conn = self._require_conn()
        with conn.cursor() as cur:
            cur.execute("""
                SELECT column_name 
                FROM information_schema.columns 
                WHERE table_name = 'main'
            """)
            cols = [r[0] for r in cur.fetchall()]

        # Ищем нужные колонки без учета регистра
        mapping = {}
        for c in cols:
            cl = c.lower()
            if 'name' in cl:
                mapping['name'] = c
            elif cl == 'fam':
                mapping['fam'] = c
            elif cl == 'otc':
                mapping['otc'] = c
            elif cl == 'street':
                mapping['street'] = c
            elif cl == 'kor':
                mapping['kor'] = c
            elif cl == 'dom':
                mapping['dom'] = c
            elif cl == 'tel':
                mapping['tel'] = c

        # Если вдруг name_integer не нашли по слову name, даем дефолт
        if 'name' not in mapping: mapping['name'] = 'name_integer'
        return mapping

    def get_dict(self, table_name: str, id_col: str, val_col: str) -> list[tuple[int, str]]:
        conn = self._require_conn()
        query = sql.SQL("SELECT {id}, {val} FROM {tbl} ORDER BY {val}").format(
            id=sql.Identifier(id_col), val=sql.Identifier(val_col), tbl=sql.Identifier(table_name)
        )
        with conn.cursor() as cur:
            cur.execute(query)
            return [(r[0], r[1]) for r in cur.fetchall()]

    def get_records(self, filters: dict = None, limit: int = 1000) -> tuple[list[str], list[tuple]]:
        """Получает записи с учетом фильтров."""
        if filters is None:
            filters = {}

        conn = self._require_conn()

        name_col = sql.Identifier(self._main_cols['name'])
        fam_col = sql.Identifier(self._main_cols['fam'])
        otc_col = sql.Identifier(self._main_cols['otc'])
        street_col = sql.Identifier(self._main_cols['street'])
        kor_col = sql.Identifier(self._main_cols['kor'])
        dom_col = sql.Identifier(self._main_cols['dom'])
        tel_col = sql.Identifier(self._main_cols['tel'])

        query = sql.SQL("""
            SELECT 
                m.uid, 
                f.f_value AS fam, 
                n.name_value AS name, 
                o.o_value AS otc, 
                s.s_value AS street, 
                m.{kor} AS kor, 
                m.{dom} AS dom, 
                m.{tel} AS tel
            FROM main m
            LEFT JOIN fam f ON m.{fam} = f.fid
            LEFT JOIN ns n ON m.{name} = n.nid
            LEFT JOIN otcs o ON m.{otc} = o.oid
            LEFT JOIN streets s ON m.{street} = s.sid
        """).format(
            name=name_col, fam=fam_col, otc=otc_col, street=street_col,
            kor=kor_col, dom=dom_col, tel=tel_col
        )

        conditions = []
        params = []

        # Динамически добавляем условия WHERE
        if filters.get("fam_id"):
            conditions.append(sql.SQL("m.{fam} = %s").format(fam=fam_col))
            params.append(filters["fam_id"])

        if filters.get("name_id"):
            conditions.append(sql.SQL("m.{name} = %s").format(name=name_col))
            params.append(filters["name_id"])

        if filters.get("otc_id"):
            conditions.append(sql.SQL("m.{otc} = %s").format(otc=otc_col))
            params.append(filters["otc_id"])

        if filters.get("street_id"):
            conditions.append(sql.SQL("m.{street} = %s").format(street=street_col))
            params.append(filters["street_id"])

        if filters.get("tel"):
            conditions.append(sql.SQL("m.{tel} LIKE %s").format(tel=tel_col))
            params.append(f"%{filters['tel']}%")

        if filters.get("dom"):
            conditions.append(sql.SQL("m.{dom} = %s").format(dom=dom_col))
            params.append(filters["dom"])

        if conditions:
            query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions)

        query += sql.SQL(" ORDER BY f.f_value, n.name_value LIMIT %s")
        params.append(limit)

        with conn.cursor() as cur:
            cur.execute(query, params)
            headers = [d.name for d in cur.description] if cur.description else []
            rows = cur.fetchall() if cur.description else []
        return headers, rows

    def get_record_for_edit(self, uid: int) -> dict:
        """Получает исходные ID из БД, а не отображаемые названия."""
        fields = ("fam", "name", "otc", "street", "kor", "dom", "tel")
        query = sql.SQL("SELECT {} FROM main WHERE uid = %s").format(
            sql.SQL(", ").join(sql.Identifier(self._main_cols[field]) for field in fields)
        )
        with self._require_conn().cursor() as cur:
            cur.execute(query, (uid,))
            row = cur.fetchone()
        if row is None:
            raise QueryError("Запись уже удалена.")
        return dict(zip(("fam_id", "name_id", "otc_id", "street_id", "kor", "dom", "tel"), row))

    def _get_or_add_surname(self, cur, value: str) -> int:
        return self._get_or_add_dict_value(cur, "fam", value)

    def _get_or_add_name(self, cur, value: str) -> int:
        return self._get_or_add_dict_value(cur, "ns", value)

    def _get_or_add_patronymic(self, cur, value: str) -> int:
        return self._get_or_add_dict_value(cur, "otcs", value)

    def _get_or_add_street(self, cur, value: str) -> int:
        return self._get_or_add_dict_value(cur, "streets", value)

    def _get_or_add_dict_value(self, cur, dictionary: str, value: str) -> int:
        """Находит или добавляет значение в одном из четырёх справочников."""
        # Имена SQL-объектов берутся исключительно из фиксированного списка,
        # введённый пользователем текст передаётся отдельно через %s.
        table, id_col, val_col = {
            "fam": ("fam", "fid", "f_value"),
            "ns": ("ns", "nid", "name_value"),
            "otcs": ("otcs", "oid", "o_value"),
            "streets": ("streets", "sid", "s_value"),
        }[dictionary]
        cur.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
        cur.execute(
            f"SELECT {id_col} FROM {table} WHERE LOWER(BTRIM({val_col})) = LOWER(%s) ORDER BY {id_col} LIMIT 1",
            (value,),
        )
        row = cur.fetchone()
        if row is not None:
            return row[0]

        cur.execute("""
            SELECT atthasdef OR attidentity <> ''
            FROM pg_attribute
            WHERE attrelid = %s::regclass AND attname = %s AND NOT attisdropped
        """, (table, id_col))
        has_default = cur.fetchone()
        if has_default is None:
            raise QueryError(f"В справочнике {table} отсутствует столбец {id_col}.")
        if has_default[0]:
            cur.execute(f"INSERT INTO {table} ({val_col}) VALUES (%s) RETURNING {id_col}", (value,))
        else:
            # Обычный integer без DEFAULT, под блокировкой таблицы.
            cur.execute(f"""
                INSERT INTO {table} ({id_col}, {val_col})
                SELECT COALESCE(MAX({id_col}), 0) + 1, %s FROM {table}
                RETURNING {id_col}
            """, (value,))
        return cur.fetchone()[0]

    def add_record(self, name_id: int | None, fam_id: int | None, kor: int, dom: int,
                   otc_id: int | None, street_id: int | None, tel: str, fam_value: str | None = None,
                   name_value: str | None = None, otc_value: str | None = None,
                   street_value: str | None = None) -> None:
        tel, fam_value, name_value, otc_value, street_value = validate_record(
            name_id=name_id, fam_id=fam_id, kor=kor, dom=dom,
            otc_id=otc_id, street_id=street_id, tel=tel, fam_value=fam_value,
            name_value=name_value, otc_value=otc_value, street_value=street_value
        )
        conn = self._require_conn()
        query = sql.SQL("""
            INSERT INTO main ({name}, {fam}, {kor}, {dom}, {otc}, {street}, {tel})
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """).format(
            name=sql.Identifier(self._main_cols['name']),
            fam=sql.Identifier(self._main_cols['fam']),
            kor=sql.Identifier(self._main_cols['kor']),
            dom=sql.Identifier(self._main_cols['dom']),
            otc=sql.Identifier(self._main_cols['otc']),
            street=sql.Identifier(self._main_cols['street']),
            tel=sql.Identifier(self._main_cols['tel'])
        )
        # Даже при autocommit=True этот блок выполняется атомарно.
        with conn.transaction(), conn.cursor() as cur:
            if fam_id is None:
                fam_id = self._get_or_add_surname(cur, fam_value)
            if name_id is None:
                name_id = self._get_or_add_name(cur, name_value)
            if otc_id is None:
                otc_id = self._get_or_add_patronymic(cur, otc_value)
            if street_id is None:
                street_id = self._get_or_add_street(cur, street_value)
            cur.execute(query, (name_id, fam_id, kor, dom, otc_id, street_id, tel))

    def update_record(self, uid: int, name_id: int | None, fam_id: int | None, kor: int,
                      dom: int, otc_id: int | None, street_id: int | None, tel: str,
                      fam_value: str | None = None,
                      name_value: str | None = None, otc_value: str | None = None,
                      street_value: str | None = None) -> None:
        tel, fam_value, name_value, otc_value, street_value = validate_record(
            name_id=name_id, fam_id=fam_id, kor=kor, dom=dom,
            otc_id=otc_id, street_id=street_id, tel=tel, fam_value=fam_value,
            name_value=name_value, otc_value=otc_value, street_value=street_value
        )
        conn = self._require_conn()
        query = sql.SQL("""
            UPDATE main
            SET {name}=%s, {fam}=%s, {kor}=%s, {dom}=%s, {otc}=%s, {street}=%s, {tel}=%s
            WHERE uid=%s
        """).format(
            name=sql.Identifier(self._main_cols['name']),
            fam=sql.Identifier(self._main_cols['fam']),
            kor=sql.Identifier(self._main_cols['kor']),
            dom=sql.Identifier(self._main_cols['dom']),
            otc=sql.Identifier(self._main_cols['otc']),
            street=sql.Identifier(self._main_cols['street']),
            tel=sql.Identifier(self._main_cols['tel'])
        )
        with conn.transaction(), conn.cursor() as cur:
            if fam_id is None:
                fam_id = self._get_or_add_surname(cur, fam_value)
            if name_id is None:
                name_id = self._get_or_add_name(cur, name_value)
            if otc_id is None:
                otc_id = self._get_or_add_patronymic(cur, otc_value)
            if street_id is None:
                street_id = self._get_or_add_street(cur, street_value)
            cur.execute(query, (name_id, fam_id, kor, dom, otc_id, street_id, tel, uid))
            if cur.rowcount == 0:
                raise QueryError("Запись уже удалена.")

    def delete_record(self, uid: int) -> None:
        conn = self._require_conn()
        query = "DELETE FROM main WHERE uid = %s"
        with conn.cursor() as cur:
            cur.execute(query, (uid,))

    def run_readonly_query(self, text: str, limit: int = SQL_CONSOLE_MAX_ROWS):
        """SQL-консоль: выполняет ровно один безопасный запрос на чтение.

        Возвращает (заголовки, строки, обрезан_ли_результат, секунд).
        Бросает SqlGuardError, QueryError или psycopg.Error.
        """
        query = validate_readonly_query(text)          # уровень 1: проверка текста запроса
        conn = self.ro_conn                            # уровень 2: соединение READ ONLY
        if conn is None:
            raise QueryError("Нет подключения к базе данных")

        started = time.monotonic()
        cur = conn.cursor(name="sql_console")          # серверный курсор: DECLARE ... CURSOR FOR <запрос>
        try:
            cur.execute(query)                         # без параметров: символ % в тексте не трогается
            rows = cur.fetchmany(limit + 1)            # уровень 3: ограничение числа строк
            headers = [d.name for d in cur.description] if cur.description else []
        finally:
            try:
                conn.rollback()                        # транзакция никогда не фиксируется
            except psycopg.Error:
                pass
        truncated = len(rows) > limit
        return headers, rows[:limit], truncated, time.monotonic() - started