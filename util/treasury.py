"""국고 지급·장부 조회·거래 기록 기반 30일 잔액 복원을 제공한다."""

from datetime import datetime
from io import BytesIO
from pathlib import Path
import threading

from util.economy import KST, adjust_property, midnight

GRAPH_LOCK = threading.Lock()


def pay_from_treasury(db, actor_id, target_id, amount, reason, request_key, stamp):
    """신규 발행 없이 기존 국고에서 시민 계좌로 지급하고 명시적인 지출 종류로 기록한다."""
    if not reason.strip():
        raise ValueError("국고 지급 사유를 입력하세요.")
    return adjust_property(db, actor_id, target_id, amount, "grant", reason, request_key, stamp,
                           transaction_type="treasury_payment", audit_action="국고 지급")


def treasury_series(cursor, stamp, days=30):
    """현재 잔액에서 기록된 국고 입출금을 역산해 한국 날짜별 마감 잔액을 복원한다."""
    if type(days) is not int or not 1 <= days <= 366:
        raise ValueError("조회 일수는 1~366일 사이 정수여야 합니다.")
    today = midnight(stamp)
    start = today - (days - 1) * 86400
    current = cursor.execute("SELECT balance FROM treasury WHERE id=1").fetchone()[0]
    rows = cursor.execute(
        "SELECT amount,source_account,destination_account,created_at FROM transactions "
        "WHERE (source_account='treasury' OR destination_account='treasury') AND created_at>=? AND created_at<=? ORDER BY created_at,id",
        (start, stamp),
    ).fetchall()
    changes = {}
    for row in rows:
        delta = (row["amount"] if row["destination_account"] == "treasury" else 0) - (row["amount"] if row["source_account"] == "treasury" else 0)
        day = midnight(row["created_at"])
        changes[day] = changes.get(day, 0) + delta
    opening = current - sum(changes.values())
    balance, points = opening, []
    for offset in range(days):
        day = start + offset * 86400
        balance += changes.get(day, 0)
        if balance < 0:
            raise ValueError("거래 기록으로 복원한 국고 잔액이 음수입니다. 장부와 직접 조정 기록을 확인하세요.")
        points.append({"day": day, "balance": balance})
    return points


def treasury_chart(points):
    """메모리에서 한국어 국고 잔액 선 그래프 PNG를 생성한다."""
    with GRAPH_LOCK:
        return render_treasury_chart(points)


def render_treasury_chart(points):
    """그래프 전용 잠금 안에서 Matplotlib 렌더링을 수행한다."""
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.font_manager import FontProperties
    from matplotlib.ticker import StrMethodFormatter

    font_path = Path("C:/Windows/Fonts/malgun.ttf")
    font = FontProperties(fname=str(font_path)) if font_path.is_file() else FontProperties()
    figure = Figure(figsize=(10, 4.8), dpi=130, facecolor="#171b24")
    axis = figure.subplots()
    axis.set_facecolor("#171b24")
    values = [point["balance"] for point in points]
    indices = list(range(len(points)))
    axis.plot(indices, values, color="#e5c676", linewidth=2.3, marker="o", markersize=3)
    axis.fill_between(indices, values, color="#e5c676", alpha=0.12)
    stride = max(1, len(points) // 6)
    ticks = sorted(set([*range(0, len(points), stride), len(points) - 1]))
    axis.set_xticks(ticks, [datetime.fromtimestamp(points[index]["day"], KST).strftime("%m/%d") for index in ticks], fontproperties=font)
    axis.yaxis.set_major_formatter(StrMethodFormatter("{x:,.0f}"))
    axis.set_title("국고 잔액 추이 · 최근 30일", fontproperties=font, color="#e7eaf0", pad=18)
    axis.set_ylabel("잔액 (Nex)", fontproperties=font, color="#e7eaf0")
    axis.tick_params(colors="#d3dbe8")
    for edge in axis.spines.values():
        edge.set_color("#586174")
    axis.grid(alpha=0.15, color="#a0aec0")
    axis.set_ylim(bottom=0)
    figure.tight_layout()
    output = BytesIO()
    FigureCanvasAgg(figure).print_png(output)
    output.seek(0)
    return output
