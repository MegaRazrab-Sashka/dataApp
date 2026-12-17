"""Проверка данных абонента, не зависит от Qt и PostgreSQL."""
import re

_PHONE = re.compile(r"\+?[0-9 ()-]+")


def validate_surname(value: str) -> str:
    value = " ".join(value.split())
    if not value or not all(part.isalpha() for part in re.split(r"[ '’\-]", value)):
        raise ValueError("Введите фамилию: буквы, пробел, дефис или апостроф.")
    return value


def validate_name(value: str) -> str:
    value = " ".join(value.split())
    if not value or not all(part.isalpha() for part in re.split(r"[ '’\-]", value)):
        raise ValueError("Введите имя: буквы, пробел, дефис или апостроф.")
    return value


def validate_patronymic(value: str) -> str:
    value = " ".join(value.split())
    if not value or not all(part.isalpha() for part in re.split(r"[ '’\-]", value)):
        raise ValueError("Введите отчество: буквы, пробел, дефис или апостроф.")
    return value


def validate_street(value: str) -> str:
    value = " ".join(value.split())
    punctuation = " -–—.'’/(),№«»" + '"'
    if (
        not value
        or not any(ch.isalnum() for ch in value)
        or not all(ch.isalnum() or ch in punctuation for ch in value)
    ):
        raise ValueError("Введите название улицы: буквы, цифры и допустимые знаки пунктуации.")
    return value


def validate_phone(value: str) -> str:
    value = value.strip()
    # Разрешаем привычные разделители, но не буквы и произвольные символы.
    if not _PHONE.fullmatch(value):
        raise ValueError("Введите телефон: цифры, необязательный + в начале, пробелы, скобки или дефисы.")
    without_groups = re.sub(r"\([0-9]+\)", "", value)
    if "(" in without_groups or ")" in without_groups:
        raise ValueError("Проверьте скобки в номере телефона.")
    if not value.lstrip("+").startswith(tuple("0123456789(")) or not value.endswith(tuple("0123456789)")):
        raise ValueError("Проверьте начало и конец номера телефона.")
    normalized = re.sub(r"[ ()-]", "", value)
    if not 5 <= len(normalized.lstrip("+")) <= 15:
        raise ValueError("Номер телефона должен содержать от 5 до 15 цифр.")
    return normalized


def validate_record(*, fam_id, name_id, otc_id, street_id, kor, dom, tel,
                    fam_value=None, name_value=None, otc_value=None, street_value=None
                    ) -> tuple[str, str | None, str | None, str | None, str | None]:
    """Возвращает телефон и новые значения четырёх справочников (если нужны)."""
    if fam_id is None:
        fam_value = validate_surname(fam_value or "")
    else:
        fam_value = None
    if name_id is None:
        name_value = validate_name(name_value or "")
    else:
        name_value = None
    if otc_id is None:
        otc_value = validate_patronymic(otc_value or "")
    else:
        otc_value = None
    if street_id is None:
        street_value = validate_street(street_value or "")
    else:
        street_value = None
    if not isinstance(dom, int) or not 1 <= dom <= 9999:
        raise ValueError("Номер дома должен быть от 1 до 9999.")
    if not isinstance(kor, int) or not 0 <= kor <= 9999:
        raise ValueError("Номер корпуса должен быть от 0 до 9999 (0 — без корпуса).")
    return validate_phone(tel), fam_value, name_value, otc_value, street_value
