"""정기 선거의 한국 표준시 일정을 달 경계와 무관하게 계산한다."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import copy

from util.economy import KST

ROOT = Path(__file__).resolve().parents[1]
KINDS = {'president':'대통령·부통령','parliament':'국회의장·국회부의장','governor':'도지사'}


def with_public_roles(config,public):
    """명시한 선거 역할을 우선하고 빈 ID는 서버에서 발견한 공개 설정으로 보완한다."""
    config=copy.deepcopy(config)
    for office in ('president','vice_president','speaker','deputy_speaker'):
        if not config['roles'].get(office):
            config['roles'][office]=public.get(f'ELECTION_{office.upper()}_ROLE_ID','')
    for region in range(1,11):
        if not config['roles']['governors'].get(str(region)):
            config['roles']['governors'][str(region)]=public.get(f'ELECTION_GOVERNOR_ROLE_{region}_ID','')
    return config


def load_elections(path=None):
    """토큰 없이 공개 선거 설정과 달력 단계 순서를 검사한다."""
    path = Path(path) if path else ROOT/'config/elections.json'
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    if type(value.get('enabled')) is not bool:
        raise ValueError('선거 enabled는 true 또는 false로 지정하세요.')
    schedule = value['schedule']
    bounds = dict(election_day=(1,28),notice_days_before=(1,60),registration_days_before=(1,60),
                  registration_close_days_before=(1,60),debate_days_before=(1,60),campaign_end_days_before=(1,60),
                  vote_start_hour=(0,23),vote_end_hour=(0,23),result_delay_minutes=(1,59),term_start_days_after=(1,7),runoff_hours=(1,168))
    for key,(minimum,maximum) in bounds.items():
        if type(schedule[key]) is not int or not minimum<=schedule[key]<=maximum:
            raise ValueError(f'선거 설정 {key}는 {minimum}~{maximum} 정수여야 합니다.')
    if not schedule['registration_days_before']>schedule['registration_close_days_before']>schedule['debate_days_before']>schedule['campaign_end_days_before']:
        raise ValueError('후보 등록·마감·토론·운동 종료의 단계 순서를 확인하세요.')
    if schedule['vote_start_hour']>=schedule['vote_end_hour']:
        raise ValueError('투표 종료 시각은 시작 시각보다 뒤여야 합니다.')
    for key,(minimum,maximum) in dict(maximum=(1,100),minimum_founders=(2,25),founding_fee=(0,10**12),
        rename_fee=(0,10**12),rename_cooldown_days=(0,3650),dissolution_hours=(1,8760),maintenance=(0,0)).items():
        setting=value['parties'][key]
        if type(setting) is not int or not minimum<=setting<=maximum:
            raise ValueError(f'정당 설정 {key}는 {minimum}~{maximum} 정수여야 합니다.')
    for key in ('candidate_min_citizenship_days','voter_min_citizenship_days','maximum_consecutive_terms'):
        minimum=1 if key=='maximum_consecutive_terms' else 0
        if type(value[key]) is not int or not minimum<=value[key]<=3650:
            raise ValueError(f'선거 설정 {key}의 정수 범위를 확인하세요.')
    for kind in KINDS:
        if type(value['fees'][kind]) is not int or not 0<=value['fees'][kind]<=10**12:
            raise ValueError('후보 등록비는 0 이상의 정수 Nex여야 합니다.')
    for office in ('president','vice_president','speaker','deputy_speaker','governor'):
        amount=value['daily_salaries'].get(office)
        if type(amount) is not int or not 0<=amount<=10**12:
            raise ValueError(f'공직 급여 {office}는 0~1조 사이 정수 Nex여야 합니다.')
    advertising=value['advertising']
    if type(advertising['voice_price_per_hour']) is not int or not 0<=advertising['voice_price_per_hour']<=10**12:
        raise ValueError('음성 광고 시간당 요금은 0~1조 사이 정수 Nex여야 합니다.')
    if type(advertising['message_interval']) is not int or advertising['message_interval']<1:
        raise ValueError('광고 유효 메시지 간격은 양수 정수여야 합니다.')
    if not isinstance(advertising.get('ordinary_folder','AD'),str) or not isinstance(advertising['campaign_images'],dict) or not isinstance(advertising['public_service_images'],list):
        raise ValueError('광고 폴더·후보 이미지·공익 이미지 설정 형식을 확인하세요.')
    debate=value['debate']
    if debate.get('mode')!='shared_voice_channel' or not isinstance(debate.get('bridge_path','data/election_debate.db'),str):
        raise ValueError('토론은 같은 음성채널 방식과 별도 연동 DB 경로를 사용하세요.')
    if debate.get('speaking_seconds') is not None and (type(debate['speaking_seconds']) is not int or not 1<=debate['speaking_seconds']<=2**31-1):
        raise ValueError('공통 발언 시간은 양수 정수의 초 또는 미확정 null이어야 합니다.')
    return value


def monthly_schedule(year,month,config):
    """투표일을 기준으로 등록·운동·토론·개표·취임·다음 임기 경계를 UTC로 반환한다."""
    rule = config['schedule']
    day = datetime(year,month,rule['election_day'],tzinfo=KST)
    next_index = year*12+month
    next_vote = datetime(next_index//12,next_index%12+1,rule['election_day'],tzinfo=KST)
    values = dict(notice=day-timedelta(days=rule['notice_days_before']),
        registration_start=day-timedelta(days=rule['registration_days_before']),
        registration_end=day-timedelta(days=rule['registration_close_days_before']),
        campaign_start=day-timedelta(days=rule['registration_close_days_before']),
        debate=day-timedelta(days=rule['debate_days_before']),
        campaign_end=day-timedelta(days=rule['campaign_end_days_before']),
        vote_start=day+timedelta(hours=rule['vote_start_hour']),vote_end=day+timedelta(hours=rule['vote_end_hour']),
        result=day+timedelta(hours=rule['vote_end_hour'],minutes=rule['result_delay_minutes']),
        term_start=day+timedelta(days=rule['term_start_days_after']),
        term_end=next_vote+timedelta(days=rule['term_start_days_after']))
    return {key:int(value.timestamp()) for key,value in values.items()}


def upcoming_schedule(stamp,config):
    """취임 전까지는 해당 월 일정을, 이후에는 다음 월 정기 일정을 조회한다."""
    now = datetime.fromtimestamp(stamp,KST)
    current = monthly_schedule(now.year,now.month,config)
    if stamp >= current['term_start']:
        index = now.year*12+now.month
        current = monthly_schedule(index//12,index%12+1,config)
    return current
