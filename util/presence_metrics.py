"""서버 캐시와 읽기 전용 DB로 공개 전광판 통계를 집계한다."""

from contextlib import closing
from datetime import datetime
from decimal import Decimal
import json
import math
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from util.config_values import read_config, nex_value

KST = ZoneInfo('Asia/Seoul')


def number(value, scale=1):
    """고정소수점 정수를 부동소수점 오차 없이 쉼표와 필요한 소수 자리로 표시한다."""
    text = format(Decimal(value)/Decimal(scale), ',f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def guild_snapshot(bot, guild, public, now, started):
    """REST 호출이나 새 인텐트 요구 없이 현재 캐시에서 확실한 정보만 복사한다."""
    result = dict(total=guild.member_count, categories=len(guild.categories), channels=len(guild.channels),
                  roles=len(guild.roles), uptime=max(0, int(now-started)), ready=bot.is_ready())
    if math.isfinite(bot.latency):result['latency']=round(bot.latency*1000)
    members = list(guild.members)
    if guild.chunked:
        people=[member for member in members if not member.bot]
        result.update(humans=len(people),bots=len(members)-len(people))
        result['bot_ids']=[str(member.id) for member in members if member.bot]
        if bot.intents.presences:
            result['online']=sum(str(member.status)!='offline' for member in people)
        for key,setting in (('prison','PRISON_ROLE_ID'),('travelling','TRAVEL_ROLE_ID')):
            raw=str(public.get(setting) or '')
            if raw.isdecimal() and guild.get_role(int(raw)) is not None:
                result[key]=sum(any(role.id==int(raw) for role in member.roles) for member in people)
        try:
            path=Path(__file__).resolve().parents[1]/str(public.get('STATE_SHOP_CONFIG_PATH') or 'config/state_shops.json')
            catalog=json.loads(path.read_text(encoding='utf-8-sig'))
            nobles={int(item['role_id']) for item in catalog['fixed_products'] if str(item.get('role_id') or '').isdecimal()}
            if nobles and all(guild.get_role(ident) is not None for ident in nobles):
                result['nobles']=sum(any(role.id in nobles for role in member.roles) for member in people)
        except (OSError,ValueError,KeyError,TypeError):pass
    voices=[*guild.voice_channels,*guild.stage_channels]
    result['voice']=len({member.id for channel in voices for member in channel.members if not member.bot})
    if hasattr(bot,'engine'):
        result['music']=0
        session=bot.engine.sessions.get(guild.id)
        if session and session.voice.is_connected():
            mixer=session.mixer
            if (mixer.active('music') and 'music' not in mixer.paused) or (mixer.active('radio') and 'radio' not in mixer.paused):
                result['music']=sum(not member.bot and not getattr(member.voice,'deaf',False)
                    and not getattr(member.voice,'self_deaf',False) for member in session.voice.channel.members)
    return result


def readonly(path):
    """존재하는 DB를 읽기 전용으로 열어 통계 조회가 테이블을 생성하지 않게 한다."""
    db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=0.3)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    return db


def database_metrics(path, now, guild_id, live):
    """각 통계의 원장이 없거나 쿼리에 실패하면 그 항목만 생략한다."""
    result={}
    start=int(datetime.fromtimestamp(now,KST).replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
    end=start+86400
    try:
        with closing(readonly(path)) as db:
            queries={
                'cities':('SELECT count(*) FROM departments',()),
                'money':('SELECT COALESCE(SUM(balance),0) FROM citizens',()),
                'accounts':('SELECT count(*) FROM citizens',()),
                'turnover':("SELECT COALESCE(SUM(amount),0) FROM transactions WHERE created_at>=? AND created_at<? AND source_account LIKE 'user:%' AND transaction_type<>'stock_settlement'",(start,end)),
                'listed':('SELECT count(*) FROM market_symbols',()),
                'attendance':("SELECT count(DISTINCT user_id) FROM attendance_records WHERE day=? AND kind IN ('normal','offline')",(start,)),
                'boxes':("SELECT count(*) FROM random_boxes WHERE guild_id=? AND status='claimed' AND claimed_at>=? AND claimed_at<?",(guild_id,start,end)),
                'events':("SELECT count(*) FROM irregular_events WHERE guild_id=? AND status='OPEN' AND deadline>?",(guild_id,int(now))),
                'advertisements':("SELECT count(*) FROM advertising_subscriptions WHERE state='ACTIVE' AND channel_id IS NOT NULL",()),
            }
            for key,(sql,args) in queries.items():
                try:result[key]=db.execute(sql,args).fetchone()[0]
                except sqlite3.Error:pass
            try:
                row=db.execute('SELECT scale FROM market_state WHERE id=1').fetchone()
                scale=row[0]
                result['money_scale']=scale
                fraction=db.execute('SELECT COALESCE(SUM(units),0) FROM market_cash_fractions').fetchone()[0]
                result['money_units']=result['money']*scale+fraction
                traded=db.execute('SELECT COALESCE(SUM(gross),0) FROM market_trades WHERE created_at>=? AND created_at<?',(start,end)).fetchone()[0]
                result['turnover_units']=result['turnover']*scale+traded
            except (sqlite3.Error,TypeError,KeyError):pass
            # 총 발행 주식 수가 없는 시장에서는 보유 주식 평가액을 시가총액으로 대체하지 않는다.
            try:
                scale=db.execute('SELECT scale FROM market_state WHERE id=1').fetchone()[0]
                cap=db.execute('SELECT COALESCE(SUM(price*issued_shares),0) FROM market_symbols').fetchone()[0]
                result['market_cap']=number(cap,scale)
            except (sqlite3.Error,TypeError):pass
            try:
                result['messages']=db.execute("SELECT count(*) FROM system_log_entries WHERE title='메시지 전송' AND occurred_at>=? AND occurred_at<?",(start,end)).fetchone()[0]
            except sqlite3.Error:pass
            try:
                row=db.execute("SELECT schedule_json FROM nexus_president_elections WHERE active=1 ORDER BY created_at DESC LIMIT 1").fetchone()
                vote=json.loads(row[0])['VOTING']['start'] if row else None
                if vote is not None and vote>=now:result['election']=math.ceil((vote-now)/86400)
                elif vote is not None:
                    schedule=json.loads(row[0])
                    if now<schedule['VOTING']['end']:result['election']=0
            except (sqlite3.Error,KeyError,ValueError,TypeError):pass
            try:
                from util.national_calendar import holidays_on
                result['allowance']=nex_value('holidays.daily_allowance') if holidays_on(db.cursor(),now) else nex_value('accounts.daily_amount')
            except (sqlite3.Error,OSError,ValueError,KeyError):pass
            try:
                result['recent_errors']=db.execute('SELECT count(*) FROM system_errors WHERE created_at>=?',(int(now)-60,)).fetchone()[0]
            except sqlite3.Error:pass
            try:
                legacy=db.execute("SELECT count(*) FROM nexus_voice_ads WHERE status='ACTIVE' AND expires_at>?",(int(now),)).fetchone()[0]
                if 'advertisements' in result:result['advertisements']+=legacy
            except sqlite3.Error:pass
    except sqlite3.Error:pass
    return result


def product_count(root, public, now):
    """현재 판매 지역과 기간의 설정 완료 상품을 고유 상품 ID 기준으로 집계한다."""
    from util.state_shops import validate_catalog, products
    config=validate_catalog(read_config(root/str(public.get('STATE_SHOP_CONFIG_PATH') or 'config/state_shops.json')))
    # 공휴일 상품은 현재 활성 목록만 더한다. 지역 공통 고정 상품은 한 번 센다.
    found=set()
    for region in range(1,11):
        for category in ('fixed','limited'):
            for item in products(config,region,category,now):
                if item.get('role_id') and type(item.get('price')) is int and item['price']>0:
                    found.add(item['id'])
    from util.virtual_shop_views import available_products
    for region in range(1,11):
        for item in available_products(region,now):found.add('virtual:'+item['id'])
    try:
        from util.national_calendar import holidays_on
        with closing(readonly(root/str(public.get('ORBIT_NEXUS_DATABASE_PATH') or 'data/nexus.db'))) as db:
            for holiday in holidays_on(db.cursor(),now):
                for item in holiday.get('products',[]):
                    if item.get('role_id') and type(item.get('price')) is int and item['price']>0:found.add(item['id'])
    except (sqlite3.Error,OSError,ValueError,KeyError,TypeError):pass
    return len(found)


def lines(root, public, settings, snapshots, now):
    """공유된 관측치에서 요청 순서대로 표시 가능한 문구만 만든다."""
    fresh={name:row for name,row in snapshots.items() if now-row['seen']<=45 and row['data'].get('ready')}
    # 멤버 캐시가 완전한 봇의 관측을 우선하여 일부 캐시를 실제 전체 인원으로 표시하지 않는다.
    ordered=[fresh[name]['data'] for name in ('Nexus','ORBIT','DECOY') if name in fresh]
    live=dict(ordered[0]) if ordered else {}
    for key in ('humans','bots','bot_ids','online','nobles','prison','travelling'):
        value=next((data[key] for data in ordered if key in data),None)
        if value is not None:live[key]=value
    path=root/str(public.get('ORBIT_NEXUS_DATABASE_PATH') or 'data/nexus.db')
    metrics=database_metrics(path,now,int(public['NEXUS_GUILD_ID']),live)
    values={**live,**metrics}
    if 'election' not in values:
        try:
            from util.election_calendar import schedule_for
            config=read_config(root/'config/elections.json')
            if config.get('enabled') and config.get('calendar',{}).get('mode')=='monthly':
                vote=schedule_for(now,config)['VOTING']['start']
                values['election']=math.ceil((vote-now)/86400)
        except (OSError,ValueError,KeyError,TypeError):pass
    try:values['products']=product_count(root,public,now)
    except (OSError,ValueError,KeyError,TypeError):pass
    if 'ORBIT' in fresh and 'music' in fresh['ORBIT']['data']:values['music']=fresh['ORBIT']['data']['music']
    try:
        from util.system_runtime import read_state
        normal=len(fresh)==3 and all(row['data'].get('healthy',False) for row in fresh.values()) and not read_state(root)['maintenance'] and metrics.get('recent_errors')==0
    except (OSError,ValueError):normal=False
    latencies=[row['data']['latency'] for row in fresh.values() if 'latency' in row['data']]
    if latencies:values['latency']=sum(latencies)//len(latencies)
    if 'Nexus' in fresh:values['uptime']=fresh['Nexus']['data']['uptime']//86400
    else:values.pop('uptime',None)
    values['founded']=(datetime.fromtimestamp(now,KST).date()-datetime.strptime(settings['founded_on'],'%Y-%m-%d').date()).days+1
    result=[f'🏳️ {public.get("NATION_NAME","Nexus")} 제{int(public.get("REPUBLIC_NUMBER",1)):,}공화국']
    templates=(('total','👥 총인구 {}명'),('humans','👤 국민 {}명'),('bots','🤖 봇 {}개'),
        ('online','🟢 접속 중인 국민 {}명'),('cities','🏙️ 도시 {}개'),('nobles','👑 귀족 {}명'),
        ('prison','⚖️ 수감자 {}명'),('money','💰 유통 화폐 {} Nex'),('accounts','🏦 등록 계좌 {}개'),
        ('turnover','💸 오늘 거래액 {} Nex'),('listed','📈 상장 기업 {}개'),('market_cap','📊 시가총액 {} Nex'),
        ('products','🛒 판매 상품 {}개'),('advertisements','📢 게시 중인 광고 {}개'),('allowance','💵 일일 지원금 {} Nex'),
        ('attendance','📅 오늘 출석자 {}명'),('messages','💬 오늘 메시지 {}개'),('voice','🎙️ 음성채널 이용자 {}명'),
        ('music','🎵 음악 감상 중 {}명'),('travelling','✈️ 이동 중인 국민 {}명'),('boxes','📦 오늘 지급된 랜덤박스 {}개'),
        ('events','🎉 진행 중인 이벤트 {}개'),('election','🗳️ 다음 선거까지 {}일'),('categories','📁 카테고리 {}개'),
        ('channels','💬 채널 {}개'),('roles','🎭 역할 {}개'),('protected','🛡️ 국민 {}명 보호 중'),
        ('latency','📡 응답속도 {}ms'),('uptime','⏱️ 가동 시간 {}일'),('founded','📆 건국 {}일차'))
    if 'DECOY' in fresh and fresh['DECOY']['data'].get('healthy') and 'humans' in values:values['protected']=values['humans']
    for key,template in templates:
        if key not in values or values[key] is None:continue
        text=str(values[key]) if key=='market_cap' else number(values[key])
        if key=='money' and 'money_units' in values:text=number(values['money_units'],values['money_scale'])
        if key=='turnover' and 'turnover_units' in values:text=number(values['turnover_units'],values['money_scale'])
        result.append(template.format(text))
    if normal:result.append('✅ 모든 시스템 정상 작동')
    return result
