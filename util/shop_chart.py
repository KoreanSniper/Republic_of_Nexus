"""DB와 봇을 시작하지 않는 독립 상점 매출 그래프 렌더러다."""

from io import BytesIO
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo


def render_shop_chart(points):
    """총매출·순매출·영업 손익을 한국 날짜 축의 PNG로 만든다."""
    import matplotlib
    matplotlib.use('Agg')
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.font_manager import FontProperties
    font_path=Path('C:/Windows/Fonts/malgun.ttf')
    font=FontProperties(fname=str(font_path)) if font_path.is_file() else FontProperties()
    figure=Figure(figsize=(9,4.5),dpi=120)
    axis=figure.subplots()
    for field,label,color in [('gross','총매출','#3498DB'),('net','순매출','#2ECC71'),('profit','영업 손익','#D4AF37')]:
        axis.plot(range(len(points)),[row[field] for row in points],label=label,color=color,marker='o' if len(points)<=30 else None)
    ticks=sorted({0,len(points)-1,*range(0,len(points),max(1,len(points)//6))})
    axis.set_xticks(ticks,[datetime.fromtimestamp(points[i]['day'],ZoneInfo('Asia/Seoul')).strftime('%m/%d') for i in ticks],fontproperties=font)
    axis.set_title('상점 매출 · 실제 입고/운영 비용 반영',fontproperties=font)
    axis.set_ylabel('Nex')
    axis.axhline(0,color='#95A5A6',linewidth=0.7)
    axis.legend(prop=font)
    figure.tight_layout()
    output=BytesIO()
    FigureCanvasAgg(figure).print_png(output)
    output.seek(0)
    return output
