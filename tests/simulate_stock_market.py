"""운영 DB 없이 1일·30일·1년·10년 경로와 보존 후 DB 크기를 측정한다."""

import argparse
from collections import deque
from datetime import datetime, timezone
import json
from pathlib import Path
import random
import sqlite3
import statistics
import sys
import tempfile
import time
import tracemalloc

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from util.stock_market import SCALE,SYMBOLS,StockMarket,load_config,move_price,units,money


def simulate(years=10, seed=20261209):
    """실제 가격 함수를 사용해 연속 경로와 명시된 단순 거래 전략을 재현한다."""
    config = load_config()
    rng = random.Random(seed)
    prices = [config['initial_price_units']]*15
    initial = prices[0]
    ticks = int(365*years*86400//config['interval_seconds'])
    horizons = {1440:'1일',43200:'30일',525600:'1년',5256000:'10년'}
    floor, peak, draws = min(prices), max(prices), rng.randrange
    positions, costs = [0]*15,[0]*15
    minted = burned = trades = 0
    daily_mint = daily_turnover = daily_shares = 0
    snapshots, daily_samples, daily_bars, minute_bars, hour_bars = {},[],[],[],[]
    day_open,day_high,day_low = prices[:],prices[:],prices[:]
    hour_open,hour_high,hour_low = prices[:],prices[:],prices[:]
    started = time.perf_counter()
    for tick in range(1,ticks+1):
        for index in range(15):
            previous = prices[index]
            price = move_price(previous,config,draws(1000000))
            prices[index] = price
            if price<floor:
                floor=price
            if price>peak:
                peak=price
            day_high[index] = max(day_high[index],price)
            day_low[index] = min(day_low[index],price)
            hour_high[index] = max(hour_high[index],price)
            hour_low[index] = min(hour_low[index],price)
            if tick>ticks-config['minute_days']*1440:
                minute_bars.append((SYMBOLS[index],'minute',tick*60,previous,max(previous,price),min(previous,price),price,1))
            # 1인·종목당 1주: 40 Nex 이하 매수, 60 Nex 이상 매도하는 재현 가능한 시험 전략이다.
            buy = not positions[index] and price<=units('40')
            sell = positions[index] and price>=units('60')
            if (buy or sell) and daily_shares<config['daily_user_shares'] and daily_turnover+price<=config['daily_user_turnover_units']:
                fee=(price*config['fee_bps']+9999)//10000
                if buy:
                    positions[index],costs[index]=1,price+fee
                    burned+=price+fee
                    trades+=1
                elif daily_mint+price<=min(config['daily_user_mint_units'],config['daily_global_mint_units']):
                    positions[index]=0
                    minted+=price
                    burned+=fee
                    daily_mint+=price
                    trades+=1
                daily_shares+=1
                daily_turnover+=price
        if tick%60==0:
            if tick>ticks-config['hour_days']*1440:
                for index,symbol in enumerate(SYMBOLS):
                    hour_bars.append((symbol,'hour',(tick-60)*60,hour_open[index],hour_high[index],hour_low[index],prices[index],60))
            hour_open,hour_high,hour_low=prices[:],prices[:],prices[:]
        if tick%1440==0:
            daily_samples.extend(prices)
            for index,symbol in enumerate(SYMBOLS):
                daily_bars.append((symbol,'day',(tick-1440)*60,day_open[index],day_high[index],day_low[index],prices[index],1440))
            day_open,day_high,day_low=prices[:],prices[:],prices[:]
            daily_mint=daily_turnover=daily_shares=0
        if tick in horizons:
            snapshots[horizons[tick]]=dict(minutes=tick,prices=[money(p) for p in prices],minimum_seen=money(floor),maximum_seen=money(peak),
                mean_daily_close=money(sum(daily_samples)//len(daily_samples)),
                median_daily_close=money(int(statistics.median(daily_samples))),
                minted=money(minted),burned=money(burned),net_issuance=money(minted-burned),trades=trades,
                net_issuance_per_day=money((minted-burned)//(tick//1440)))
            print(f'{horizons[tick]} 경로 완료 · {time.perf_counter()-started:.1f}초',flush=True)
    elapsed=time.perf_counter()-started
    with tempfile.TemporaryDirectory() as folder:
        market=StockMarket(Path(folder)/'retention.sqlite3',config)
        market.initialize(ticks*60)
        with market.transaction() as db:
            db.executemany('INSERT INTO market_bars VALUES (?,?,?,?,?,?,?,?)',minute_bars+hour_bars+daily_bars)
        db=market.connect()
        try:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            size=market.path.stat().st_size
            integrity=db.execute('PRAGMA integrity_check').fetchone()[0]
        finally:
            db.close()
    return dict(seed=seed,independent_paths=15,price_draws=ticks*15,elapsed_seconds=round(elapsed,3),horizons=snapshots,
        retention=dict(minute_rows=len(minute_bars),hour_rows=len(hour_bars),day_rows=len(daily_bars),sqlite_bytes=size,integrity=integrity),
        assumptions=['15종목 독립 단일 연속 경로이며, 표본은 일별 종가와 각 기간 최종가입니다.',
            '경제 수치는 1인·종목당 1주·40 이하 매수/60 이상 매도 시험 전략의 결과이며 전체 서버 발행량 예측이 아닙니다.',
            '장기 DB 크기는 실제 경로의 보존 대상 OHLC만 임시 DB에 적재해 측정했습니다. 10년치 분봉 전체를 SQLite에 순차 입력한 부하 시험은 아닙니다.',
            '백업·체결 감사 장부·SQLite 일시 WAL 파일의 크기는 보존 봉 DB 측정치에 포함하지 않습니다.'])


def main():
    """장기 시뮬레이션 결과를 재현 가능한 JSON 보고서로 저장한다."""
    parser=argparse.ArgumentParser()
    parser.add_argument('--years',type=int,default=10)
    parser.add_argument('--output',default='docs/stock_reports/simulation.json')
    args=parser.parse_args()
    result=simulate(args.years)
    try:
        import ctypes
        if sys.platform=='win32':
            class Counters(ctypes.Structure):
                """Windows가 제공하는 프로세스 최고 작업 집합 메모리 구조다."""
                _fields_=[('cb',ctypes.c_ulong),('PageFaultCount',ctypes.c_ulong)]+[(name,ctypes.c_size_t) for name in ('PeakWorkingSetSize','WorkingSetSize','QuotaPeakPagedPoolUsage','QuotaPagedPoolUsage','QuotaPeakNonPagedPoolUsage','QuotaNonPagedPoolUsage','PagefileUsage','PeakPagefileUsage')]
            counters=Counters()
            counters.cb=ctypes.sizeof(counters)
            handle=ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(handle,ctypes.byref(counters),counters.cb):
                result['peak_working_set_bytes']=counters.PeakWorkingSetSize
    except (AttributeError,OSError):
        pass
    path=Path(args.output)
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('결과 저장: '+str(path),flush=True)


if __name__=='__main__':
    main()
