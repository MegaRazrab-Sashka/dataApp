"""Проверка пользовательского SQL для SQL-консоли.

Почему недостаточно «параметров»: параметризация защищает *значения*, а здесь
пользователь вводит сам текст запроса. Поэтому защита многоуровневая:

  1. ЭТОТ МОДУЛЬ: разбирает текст (учитывая строки, кавычки, комментарии,
     $$-строки) и пропускает только ОДИН запрос, начинающийся с
     SELECT / WITH / VALUES / TABLE, без опасных слов и функций.
  2. db.py: запрос идёт по отдельному соединению в режиме READ ONLY —
     даже если проверка что-то пропустит, PostgreSQL сам отклонит любую запись.
  3. db.py: таймаут выполнения и ограничение числа возвращаемых строк.
  4. Рекомендуется: роль БД с правом только SELECT на нужные таблицы.

Модуль не зависит от psycopg/Qt, поэтому легко тестируется отдельно.
"""
from __future__ import annotations

import re
from typing import NamedTuple


class SqlGuardError(Exception):
    """Запрос отклонён проверкой безопасности."""


MAX_QUERY_LENGTH = 5000

# Первое слово запроса (после возможных открывающих скобок).
ALLOWED_FIRST_WORDS = {"SELECT", "WITH", "VALUES", "TABLE"}

# Слова, которым нечего делать в читающем запросе (проверяются везде, кроме строк
# и комментариев). Ловят в том числе изменяющие CTE, SELECT INTO, FOR UPDATE/SHARE.
FORBIDDEN_KEYWORDS = {
    "INSERT", "UPDATE", "DELETE", "MERGE", "INTO", "TRUNCATE",
    "DROP", "ALTER", "CREATE", "GRANT", "REVOKE", "COPY",
    "CALL", "DO", "SET", "RESET", "LOCK", "SHARE",
}

# Функции/объекты, опасные даже в read-only транзакции (файлы, сеть, побочные
# эффекты, выполнение текста как запроса, блокировки, остановка сессий).
FORBIDDEN_FUNCTIONS = {"set_config", "nextval", "setval", "lastval"}
FORBIDDEN_PREFIXES = ("pg_", "lo_", "dblink")  # pg_sleep, pg_read_file, lo_import, ...
FORBIDDEN_SUBSTRINGS = ("_to_xml",)            # query_to_xml('любой запрос', ...)


class _Tok(NamedTuple):
    kind: str   # word | ident | string | number | punct
    value: str
    start: int
    end: int


_WORD_RE = re.compile(r"[^\W\d][\w$]*")
_NUM_RE = re.compile(r"\d+(?:\.\d*)?(?:[eE][+-]?\d+)?")
_DOLLAR_RE = re.compile(r"\$(?:[^\W\d]\w*)?\$")


def _read_quoted(text: str, i: int, quote: str, backslash: bool) -> tuple[str, int]:
    """Читает '...' или "..." начиная с text[i] == quote. Возвращает (содержимое, позиция после)."""
    n = len(text)
    j = i + 1
    while j < n:
        ch = text[j]
        if backslash and ch == "\\":
            j += 2
            continue
        if ch == quote:
            if j + 1 < n and text[j + 1] == quote:  # удвоенная кавычка внутри
                j += 2
                continue
            return text[i + 1:j], j + 1
        j += 1
    raise SqlGuardError("не закрыта кавычка")


def _tokenize(text: str) -> list[_Tok]:
    toks: list[_Tok] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
            continue
        if text.startswith("--", i):                      # строчный комментарий
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if text.startswith("/*", i):                      # блочный (в PostgreSQL вложенные)
            depth, i = 1, i + 2
            while i < n and depth:
                if text.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            if depth:
                raise SqlGuardError("не закрыт комментарий /* ... */")
            continue
        if c in "'\"":
            if text[max(0, i - 2):i].lower() == "u&":
                raise SqlGuardError("Unicode-экранирование U&'...' не поддерживается")
            if c == "'":
                prev = toks[-1] if toks else None
                # E'...' — строка с обратными слэшами-экранированием
                esc = bool(prev and prev.kind == "word" and prev.value.lower() == "e" and prev.end == i)
                value, end = _read_quoted(text, i, "'", esc)
                toks.append(_Tok("string", value, i, end))
            else:
                value, end = _read_quoted(text, i, '"', False)
                toks.append(_Tok("ident", value.replace('""', '"'), i, end))
            i = end
            continue
        if c == "$":
            m = _DOLLAR_RE.match(text, i)
            if m:                                          # $tag$ ... $tag$
                tag = m.group()
                close = text.find(tag, m.end())
                if close < 0:
                    raise SqlGuardError("не закрыта строка $$ ... $$")
                end = close + len(tag)
                toks.append(_Tok("string", text[m.end():close], i, end))
                i = end
                continue
        m = _WORD_RE.match(text, i)
        if m:
            toks.append(_Tok("word", m.group(), i, m.end()))
            i = m.end()
            continue
        m = _NUM_RE.match(text, i)
        if m:
            toks.append(_Tok("number", m.group(), i, m.end()))
            i = m.end()
            continue
        toks.append(_Tok("punct", c, i, i + 1))
        i += 1
    return toks


def _check_name(name: str) -> None:
    low = name.lower()
    if (
        low in FORBIDDEN_FUNCTIONS
        or low.startswith(FORBIDDEN_PREFIXES)
        or any(s in low for s in FORBIDDEN_SUBSTRINGS)
    ):
        raise SqlGuardError(f"запрещённая функция или объект: {name}")


def validate_readonly_query(text: str) -> str:
    """Проверяет запрос. Возвращает очищенный текст (без завершающего «;»).

    Бросает SqlGuardError с понятным сообщением, если запрос не разрешён.
    """
    if not isinstance(text, str) or not text.strip():
        raise SqlGuardError("запрос пустой")
    if "\x00" in text:
        raise SqlGuardError("недопустимый символ в запросе")
    if len(text) > MAX_QUERY_LENGTH:
        raise SqlGuardError(f"запрос длиннее {MAX_QUERY_LENGTH} символов")

    toks = _tokenize(text)

    # Только один оператор: «;» допустим лишь как самый последний символ.
    semis = [t for t in toks if t.kind == "punct" and t.value == ";"]
    cleaned = text.strip()
    if semis:
        if len(semis) > 1 or toks[-1] is not semis[0]:
            raise SqlGuardError("разрешён только один запрос («;» допускается лишь в самом конце)")
        s = semis[0]
        cleaned = (text[:s.start] + " " + text[s.end:]).strip()
        toks.pop()

    # Первое слово — из белого списка (допускаем «(SELECT ...) UNION (SELECT ...)»).
    k = 0
    while k < len(toks) and toks[k].kind == "punct" and toks[k].value == "(":
        k += 1
    if k >= len(toks) or toks[k].kind != "word" or toks[k].value.upper() not in ALLOWED_FIRST_WORDS:
        raise SqlGuardError("разрешены только запросы, начинающиеся с SELECT, WITH, VALUES или TABLE")

    for t in toks:
        if t.kind == "word":
            if t.value.upper() in FORBIDDEN_KEYWORDS:
                raise SqlGuardError(f"запрещённое ключевое слово: {t.value.upper()}")
            _check_name(t.value)
        elif t.kind == "ident":      # "pg_sleep"(1) — тоже ловим
            _check_name(t.value)
    return cleaned