"""독립 그래프 작업자에서 가상 주가와 OHLC를 PNG로 그린다."""

from datetime import datetime, timezone, timedelta
from io import BytesIO


def render_stock_chart(points):
    """실제 OHLC는 캔들로, 종가만 있는 지수는 선으로 어두운 거래 화면에 표시한다."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import matplotlib.dates as dates_api
    from matplotlib.patches import Rectangle
    from matplotlib.ticker import FuncFormatter,MaxNLocator
    from statistics import median
    from util.stock_market import SCALE
    fig, axis = plt.subplots(figsize=(12,5.5),dpi=150)
    try:
        background='#131722';muted='#b2b5be';up='#26a69a';down='#ef5350'
        fig.patch.set_facecolor(background);axis.set_facecolor(background)
        zone=timezone(timedelta(hours=9))
        dates = [datetime.fromtimestamp(point['bucket'],zone) for point in points]
        positions=dates_api.date2num(dates)
        closes = [point['close']/SCALE for point in points]
        candles=bool(points) and all(all(key in point for key in ('open','high','low','close')) for point in points)
        color=up if not points or closes[-1]>=closes[-2 if len(closes)>1 else -1] else down
        if candles:
            gaps=[b-a for a,b in zip(positions,positions[1:]) if b>a];width=(median(gaps) if gaps else 1/1440)*.65
            for x,point in zip(positions,points):
                opening,high,low,close=(point[key]/SCALE for key in ('open','high','low','close'))
                shade=up if close>=opening else down
                axis.vlines(x,low,high,color=shade,linewidth=.9,zorder=2)
                if close==opening:axis.hlines(close,x-width/2,x+width/2,color=shade,linewidth=1.1,zorder=3)
                else:axis.add_patch(Rectangle((x-width/2,min(opening,close)),width,abs(close-opening),facecolor=shade,edgecolor=shade,linewidth=.6,zorder=3))
            color=up if closes[-1]>=points[-1]['open']/SCALE else down
        else:
            axis.plot(dates,closes,color='#2962ff',linewidth=1.6,zorder=3)
        axis.set_axisbelow(True);axis.grid(color='#2a2e39',linewidth=.65)
        axis.yaxis.tick_right();axis.yaxis.set_major_locator(MaxNLocator(nbins=8))
        axis.yaxis.set_major_formatter(FuncFormatter(price_label))
        locator=dates_api.AutoDateLocator(minticks=4,maxticks=8,tz=zone)
        axis.xaxis.set_major_locator(locator);axis.xaxis.set_major_formatter(dates_api.ConciseDateFormatter(locator,tz=zone))
        axis.tick_params(axis='both',colors=muted,labelsize=9,length=0,pad=9)
        for side,spine in axis.spines.items():
            spine.set_color('#363a45');spine.set_visible(side in ('bottom','right'))
        axis.set_title('NEXUS MARKET  /  '+('CANDLES' if candles else 'INDEX'),loc='left',color='#d1d4dc',fontsize=13,fontweight='bold',pad=36)
        if points:
            last=points[-1]
            text='  '.join(f'{key[0].upper()} {last[key]/SCALE:,.2f}' for key in ('open','high','low','close') if key in last)
            axis.text(0,1.025,text,transform=axis.transAxes,color=color,fontsize=9)
            axis.axhline(closes[-1],color=color,linewidth=.8,linestyle=(0,(4,4)),alpha=.8)
            axis.text(1.005,closes[-1],f'{closes[-1]:,.2f}',transform=axis.get_yaxis_transform(),ha='left',va='center',
                color='white',fontsize=9,bbox=dict(boxstyle='round,pad=.3',facecolor=color,edgecolor=color),clip_on=False)
            values=[point.get(key,point['close'])/SCALE for point in points for key in ('low','high')]
            span=max(max(values)-min(values),max(values)*.01,.01)
            axis.set_ylim(min(values)-span*.08,max(values)+span*.08)
            axis.margins(x=.025)
        axis.text(1,-.15,'Nex / Index  |  UTC+9 (KST)',transform=axis.transAxes,ha='right',color=muted,fontsize=8)
        fig.subplots_adjust(left=.035,right=.89,bottom=.18,top=.82)
        output = BytesIO()
        fig.savefig(output,format='png',facecolor=fig.get_facecolor())
        output.seek(0)
        return output
    finally:
        plt.close(fig)


def price_label(value,position):
    """가격 축의 숫자를 일정한 소수 두 자리 형식으로 표시한다."""
    return f'{value:,.2f}'
