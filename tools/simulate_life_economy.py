"""운영 DB와 접속하지 않는 생활·직업 경제 개발용 시뮬레이터."""

import argparse
from datetime import datetime,timedelta
import json
from pathlib import Path
import random

ROOT=Path(__file__).resolve().parents[1]
PROFILES={
    '저활동':dict(active_probability=.2,minutes=5,rotation=True,growth=False),
    '일반':dict(active_probability=.65,minutes=15,rotation=True,growth=False),
    '고활동':dict(active_probability=.95,minutes=90,rotation=True,growth=False),
    '직업 집중':dict(active_probability=.8,minutes=30,rotation=False,growth=False),
    '직업 순환':dict(active_probability=.8,minutes=30,rotation=True,growth=False),
    '최대 성장':dict(active_probability=.9,minutes=60,rotation=True,growth=True),
    '장기 미접속 후 복귀':dict(active_probability=.7,minutes=20,rotation=True,growth=False),
    '최대 수익 추구':dict(active_probability=1.0,minutes=240,rotation=True,growth=True),
}


def run(days,seed,assumptions,config):
    """명시한 플레이 속도 가정과 기존 발행·소각 항목을 사용자 유형별로 비교한다."""
    rng=random.Random(seed)
    jobs=['office','construction','farming','technical','management']
    results={}
    for name,profile in PROFILES.items():
        minted=burned=unpaid=streak=0;active_minutes=0;job_income={job:0 for job in jobs};growth_cost=0
        for day in range(days):
            active=rng.random()<profile['active_probability']
            if name=='장기 미접속 후 복귀' and day%365<120:active=False
            minted+=assumptions['daily_allowance']
            if not active:
                streak=0
                continue
            streak+=1
            minted+=assumptions['attendance_base']+streak/10
            minutes=profile['minutes'];active_minutes+=minutes
            job=jobs[day%len(jobs)] if profile['rotation'] else 'construction'
            # 게임별 수익률은 실측값이 아니라 사용자가 바꾸는 모델 입력이다.
            rates=assumptions['nex_per_active_minute']
            multiplier=assumptions['maximum_growth_multiplier'] if profile['growth'] else 1
            income=minutes*rates[job]*multiplier
            if job=='farming':
                farm=config['farming'];species=farm['species'][-1] if profile['growth'] else farm['species'][0]
                slots=farm['max_plots'] if profile['growth'] else farm['initial_plots']
                income=min(income,slots*species['yield']*species['price']*(1+farm['bumper_percent']/100))
                burned+=slots*species['seed_price']
            # 미지급이 남으면 실제 서비스처럼 신규 보상 작업을 추가하지 않는다.
            earned=max(0,round(income)) if unpaid<config['daily_cap'] else 0
            capacity=config['daily_cap'];payment=min(capacity,earned+unpaid)
            unpaid=max(0,unpaid+earned-payment);minted+=payment;job_income[job]+=payment
            minted+=assumptions['daily_stock_sale_mint']
            burned+=assumptions['active_day_shop_spend']+assumptions['active_day_transport_spend']+assumptions['active_day_stock_burn']
            if job=='construction' and day<config['construction']['equipment_cap']:
                cost=config['construction']['equipment_price']*(day+1);growth_cost+=cost;burned+=cost
        results[name]=dict(days=days,minted=round(minted,2),burned=round(burned,2),net=round(minted-burned,2),
            job_income=job_income,pending=unpaid,active_minutes=active_minutes,
            job_nex_per_active_minute=round(sum(job_income.values())/max(1,active_minutes),3),
            growth_spend=growth_cost,role_affordability_at_1000=round(max(0,minted-burned)/1000,2))
    return results


def main():
    """직접 실행했을 때만 분리된 출력 경로에 개발용 경제 모델 결과를 저장한다."""
    parser=argparse.ArgumentParser(description='운영 DB 없는 직업 경제 모델; 실제 플레이 성능 검증과 별개입니다.')
    parser.add_argument('--output',type=Path,default=ROOT/'data/life_simulation.json')
    parser.add_argument('--seed',type=int,default=20261210)
    parser.add_argument('--assumptions',type=Path,default=ROOT/'config/life_simulation.json')
    args=parser.parse_args()
    assumptions=json.loads(args.assumptions.read_text(encoding='utf-8'))
    config=json.loads((ROOT/'config/jobs.json').read_text(encoding='utf-8'))
    report=dict(model='개발 가정 기반; 실측 성능·시장 가격 형성·확률 분포 검증 아님',
        assumptions=assumptions,config=config,results={str(days):run(days,args.seed,assumptions,config) for days in (30,90,365,1095,3650)})
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('경제 모델 보고서 저장:',args.output)


if __name__=='__main__':
    main()
