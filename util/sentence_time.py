"""감옥 기간의 단위 표기를 해석하며 달력·집행 정책과 분리하여 정규화한다."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SentenceTime:
    """개월 수와 고정 단위 기간 및 무기징역 여부를 손실 없이 저장한다."""

    months: int = 0
    days: int = 0
    hours: int = 0
    minutes: int = 0
    seconds: int = 0
    indefinite: bool = False

    def normalized(self):
        """30일을 1개월로 계산한 정규화된 형기 문자열을 반환한다."""
        if self.indefinite:
            return "-1"
        return " ".join(f"{value}{unit}" for value, unit in (
            (self.months, "Mo"), (self.days, "D"), (self.hours, "H"),
            (self.minutes, "M"), (self.seconds, "S"),
        ) if value) or "0S"

    def total_seconds(self):
        """1개월을 30일로 환산하고 무기징역은 -1로 반환한다."""
        if self.indefinite:
            return -1
        return ((self.months * 30 + self.days) * 24 + self.hours) * 3600 + self.minutes * 60 + self.seconds


def parse_sentence_time(value):
    """단독 -1 또는 정수 Mo·D·H·M·S 조합을 읽고 고정 단위의 초과분을 정규화한다."""
    text = value.strip()
    if text == "-1":
        return SentenceTime(indefinite=True)
    values = {"Mo": 0, "D": 0, "H": 0, "M": 0, "S": 0}
    end = 0
    matched = False
    for match in re.finditer(r"([0-9]+)\s*(Mo|D|H|M|S)", text):
        if text[end:match.start()].strip():
            raise ValueError("시간은 12Mo 9D 8H 23M 12S 형식 또는 단독 -1로 입력하세요.")
        values[match[2]] += int(match[1])
        matched = True
        end = match.end()
    if not matched or text[end:].strip() or not any(values.values()):
        raise ValueError("시간은 양의 정수와 Mo·D·H·M·S 단위의 조합 또는 단독 -1로 입력하세요.")
    total = values["D"] * 86400 + values["H"] * 3600 + values["M"] * 60 + values["S"]
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    months, days = divmod(days, 30)
    return SentenceTime(months=values["Mo"] + months, days=days, hours=hours, minutes=minutes, seconds=seconds)
