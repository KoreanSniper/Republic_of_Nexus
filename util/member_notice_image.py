"""여권 형태의 입국·출국 카드를 외부 이미지 생성 서비스 없이 렌더링한다."""

import io
import math
import os
import unicodedata
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont, ImageOps

ROOT = Path(__file__).resolve().parents[1]
SIZE = (1080, 1400)


def card_font(size, bold=False, configured_path=None):
    """한국어 글꼴을 선택하고 없으면 깨진 카드 대신 설치 안내 오류를 낸다."""
    if configured_path:
        path = Path(configured_path).expanduser()
        path = path if path.is_absolute() else ROOT / path
        try:
            return ImageFont.truetype(str(path), size)
        except OSError as error:
            key = "CARD_FONT_BOLD_PATH" if bold else "CARD_FONT_REGULAR_PATH"
            raise RuntimeError(f"config.json의 {key}에 지정한 글꼴을 읽을 수 없습니다.") from error
    filename = "malgunbd.ttf" if bold else "malgun.ttf"
    candidates = [Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / filename,
                  ROOT / "asset" / "fonts" / ("NotoSansKR-Bold.ttf" if bold else "NotoSansKR-Regular.ttf"),
                  Path("/usr/share/fonts/truetype/nanum/NanumGothic.ttf")]
    for path in candidates:
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    raise RuntimeError("한국어 글꼴이 없습니다. config.json의 CARD_FONT_REGULAR_PATH·CARD_FONT_BOLD_PATH를 설정하세요.")


def clean_text(value):
    """닉네임 등의 줄바꿈·제어문자·양방향 제어를 제거한다."""
    return "".join(char for char in str(value) if not unicodedata.category(char).startswith("C")).strip()


def fit_text(draw, value, width, size=30, bold=False, font_paths=None):
    """긴 이름도 정해진 칸 안에 들어가도록 축소하고 말줄임한다."""
    text = clean_text(value)
    for current in range(size, 19, -1):
        font = card_font(current, bold, (font_paths or {}).get("bold" if bold else "regular"))
        if draw.textlength(text, font=font) <= width:
            return text, font
    font = card_font(20, bold, (font_paths or {}).get("bold" if bold else "regular"))
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text + "…", font


def centered(draw, text, y, font, color):
    """카드 폭을 기준으로 제목과 설명을 가운데 정렬한다."""
    draw.text(((SIZE[0] - draw.textlength(text, font=font)) / 2, y), text, font=font, fill=color)


def card_labels(kind, payload):
    """확인된 사건만 국외 이주·강제 퇴장으로 이름 붙이고 미확인은 중립 표시한다."""
    if kind == "welcome":
        return "입국 허가증", "ENTRY PERMIT", "봇 입장" if payload.get("bot") else "입국 완료"
    departure = payload.get("departure_type", "unknown")
    title = {"voluntary": "국외 이주 기록", "kick": "강제 퇴장 기록", "ban": "차단 퇴장 기록"}.get(departure, "출국 기록")
    status = {"voluntary": "국외 이주", "kick": "강제 퇴장", "ban": "서버 차단"}.get(departure, "서버 퇴장")
    return title, "DEPARTURE RECORD", "봇 퇴장" if payload.get("bot") else status


def render_member_card(kind, payload, avatar=None, font_paths=None):
    """기존 국장·사용자 프로필·DB 스냅샷을 PNG 카드로 만들고 바이트를 반환한다."""
    if kind not in ("welcome", "departure"):
        raise ValueError("지원하지 않는 입퇴장 카드 종류입니다.")
    def font(size, bold=False):
        """카드 전체에 같은 공개 설정의 글꼴 경로를 적용한다."""
        return card_font(size, bold, (font_paths or {}).get("bold" if bold else "regular"))
    entry = kind == "welcome"
    ink = "#123E42" if entry else "#632E31"
    gold = "#AE9062"
    paper = "#F4F0E6" if entry else "#F5EBE4"
    image = Image.new("RGB", SIZE, paper)
    draw = ImageDraw.Draw(image)
    # 미세 선과 곡선을 겹쳐 보안 문서의 기요셰 무늬를 만든다.
    for offset in range(-300, 1600, 15):
        points = [(x, offset + 24 * math.sin(x / 85 + offset / 80)) for x in range(0, 1081, 8)]
        draw.line(points, fill="#DEDCD0" if entry else "#E2D5CC", width=1)
    for inset, color, width in ((16, ink, 4), (26, gold, 2), (37, ink, 1), (47, gold, 1)):
        draw.rounded_rectangle((inset, inset, 1080-inset, 1400-inset), radius=26, outline=color, width=width)
    draw.rounded_rectangle((48, 48, 1032, 262), radius=15, fill=ink)
    draw.rectangle((48, 210, 1032, 262), fill=ink)
    draw.line((55, 270, 1025, 270), fill=gold, width=4)
    for x in range(70, 1020, 18):
        draw.line((x, 254, x+6, 254), fill=gold, width=2)
    crest_path = ROOT / "asset" / "coat_of_arms.png"
    if crest_path.is_file():
        with Image.open(crest_path) as source:
            crest = ImageOps.fit(source.convert("RGB"), (158, 158))
        mask = Image.new("L", crest.size)
        ImageDraw.Draw(mask).ellipse((0, 0, 157, 157), fill=255)
        image.paste(crest, (75, 76), mask)
    draw.text((258, 93), "Nexus 제1공화국", font=font(52, True), fill="#FFF6DE")
    draw.text((262, 171), "THE FIRST REPUBLIC OF NEXUS", font=font(22), fill="#E4CFA4")
    draw.line((876, 91, 876, 218), fill=gold, width=2)
    draw.rounded_rectangle((912, 107, 978, 150), radius=4, outline="#E4CFA4", width=3)
    draw.ellipse((936, 116, 953, 139), outline="#E4CFA4", width=2)
    draw.text((901, 176), "PASSPORT", font=font(17), fill="#E4CFA4")
    title, english, status = card_labels(kind, payload)
    centered(draw, title, 297, font(55, True), ink)
    centered(draw, english, 379, font(21), ink)
    draw.line((80, 432, 1000, 432), fill=gold, width=2)
    # 프로필이 없거나 손상된 경우 개인을 추정하지 않는 기본 실루엣을 사용한다.
    portrait = Image.new("RGB", (270, 338), "#DADDD8")
    pd = ImageDraw.Draw(portrait)
    pd.ellipse((82, 54, 188, 172), fill="#78888A")
    pd.ellipse((20, 180, 250, 440), fill="#78888A")
    if avatar:
        try:
            with Image.open(io.BytesIO(avatar)) as source:
                portrait = ImageOps.fit(source.convert("RGB"), portrait.size, centering=(0.5, 0.4))
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    image.paste(portrait, (88, 485))
    draw.rectangle((78, 475, 368, 833), outline=ink, width=3)
    draw.rectangle((84, 481, 362, 827), outline=gold, width=1)
    stamp = datetime.fromtimestamp(payload["stamp"], ZoneInfo("Asia/Seoul"))
    rows = [("이름", payload["name"]), ("시민번호", payload.get("citizen_id", "미등록")),
            ("행정구역", payload.get("department") or "미등록"),
            ("시민권" if entry else "체류 상태", ("등록 기록 있음" if payload.get("registered") else "신청 전") if entry else status),
            ("상태" if entry else "퇴장 사유", status if entry else payload.get("reason", "퇴장 원인 미확인")),
            ("입국일" if entry else "퇴장일", stamp.strftime("%Y.%m.%d %H:%M"))]
    for index, (label, value) in enumerate(rows):
        y = 482 + index*58
        draw.rectangle((408, y, 990, y+52), fill="#EEE7D9", outline="#C9BFAE")
        draw.line((570, y, 570, y+52), fill="#C9BFAE")
        draw.text((423, y+9), label, font=font(25, True), fill=ink)
        text, value_font = fit_text(draw, value, 389, size=29, bold=index==0, font_paths=font_paths)
        draw.text((588, y+8), text, font=value_font, fill="#222C30")
    draw.line((80, 883, 1000, 883), fill=gold, width=2)
    headline = "Nexus 제1공화국에 오신 것을 환영합니다." if entry else "Nexus 제1공화국에서의 활동을 기록합니다."
    subline = "시민권 신청 안내를 확인하고 새로운 여정을 시작하세요." if entry else "시민번호와 기존 기록은 보존됩니다."
    centered(draw, headline, 923, font(32, True), ink)
    centered(draw, subline, 982, font(24), ink)
    # 창문과 기둥을 직접 그려 국립 청사 형태의 하단 장식을 구성한다.
    draw.polygon(((100, 1210), (230, 1125), (360, 1210)), outline=gold, width=3)
    draw.rectangle((123, 1210, 338, 1290), outline=gold, width=2)
    for x in range(140, 335, 35):
        draw.rectangle((x, 1218, x+12, 1289), outline=gold, width=2)
    draw.line((89, 1301, 372, 1301), fill=gold, width=3)
    seal = Image.new("RGBA", (420, 210))
    sd = ImageDraw.Draw(seal)
    sd.ellipse((8, 8, 410, 199), outline=ink, width=5)
    sd.ellipse((17, 17, 401, 190), outline=ink, width=2)
    sd.text((70, 36), "NEXUS IMMIGRATION", font=font(22, True), fill=ink)
    seal_text = "입국 승인" if entry else "퇴장 기록"
    sd.text((110, 78), seal_text, font=font(43, True), fill=ink)
    sd.text((91, 143), "ENTRY APPROVED" if entry else "EXIT RECORDED", font=font(20), fill=ink)
    seal = seal.rotate(12, resample=Image.Resampling.BICUBIC, expand=True)
    image.paste(seal, (568, 1063), seal)
    centered(draw, "NEXUS 제1공화국 · 출입국관리국", 1309, font(21, True), ink)
    centered(draw, "DISCORD COMMUNITY  /  VIRTUAL IMMIGRATION RECORD", 1343, font(11), ink)
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()
