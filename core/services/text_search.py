from sqlalchemy import Text, func

# PostgreSQL's C locale folds ASCII only. Normalize Russian letters explicitly
# and keep the database's usual case matching for other alphabets.
_UPPER = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
_LOWER = _UPPER.lower()
_FOLD = str.maketrans(_UPPER, _LOWER)


def contains_text(column, term: str):
    normalized = func.translate(column, _UPPER, _LOWER, type_=Text())
    return normalized.icontains(term.translate(_FOLD), autoescape=True)
