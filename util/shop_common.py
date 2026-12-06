"""상점 입력의 문자열과 정수를 검사한다."""

import unicodedata

from util.economy import validate_amount, MAX_BALANCE


def normalized_name(value):
    """상점명 공백·대소문자·유니코드 표현을 정규화한다."""
    return unicodedata.normalize('NFKC',value).strip().casefold()


def text_value(value, label, maximum=100, empty=False):
    """상점 문자열의 길이와 제어 문자를 검사한다."""
    value=str(value).strip()
    if (not value and not empty) or len(value)>maximum or any(unicodedata.category(c)=='Cc' for c in value if c not in '\n\t'):
        raise ValueError(f'{label}은 {0 if empty else 1}~{maximum}자로 입력해주세요.')
    return value


def integer(value, label, zero=False, maximum=10**12):
    """상점 수량과 가격에 사용할 정수 입력을 검사한다."""
    value=str(value).strip()
    if not value.isascii() or not value.isdecimal() or int(value)<(0 if zero else 1) or int(value)>maximum:
        raise ValueError(f'{label}에는 허용 범위의 정수를 입력해주세요.')
    return int(value)

