"""대통령 정기 선거의 월별 날짜를 한국 표준시에 고정한다."""

from datetime import datetime
from zoneinfo import ZoneInfo

KST=ZoneInfo('Asia/Seoul')
ORDER=('REGISTRATION','CAMPAIGN','DEBATE','SILENCE','VOTING','RESULT')


def monthly(config):
    """정기 선거 날짜 고정 정책을 사용하는지 확인한다."""
    return config.get('calendar',{}).get('mode')=='monthly'


def validate_calendar(config):
    """존재하는 월별 날짜와 투표·발표 시각만 허용한다."""
    calendar=config.get('calendar',{})
    if not calendar:return
    if calendar.get('mode')!='monthly' or calendar.get('timezone')!='Asia/Seoul':raise ValueError('선거 달력은 한국 시간 월별 일정으로 설정해주세요.')
    for name,low,high in [('day',1,28),('open_hour',0,23),('close_hour',1,23),('result_delay_seconds',1,3600)]:
        value=calendar.get(name)
        if type(value) is not int or not low<=value<=high:raise ValueError('정기 선거 날짜·시각 설정을 확인해주세요.')
    if calendar['open_hour']>=calendar['close_hour']:raise ValueError('투표 종료는 시작 시각보다 늦어야 합니다.')


def schedule_for(now,config,after=None):
    """다음 정기 투표일에 맞춰 기존 준비 단계의 기간을 역산한다."""
    calendar=config['calendar'];point=datetime.fromtimestamp(max(now,after or 0),KST)
    vote=point.replace(day=calendar['day'],hour=calendar['open_hour'],minute=0,second=0,microsecond=0)
    if vote.timestamp()<=max(now,after or 0):
        year,month=(vote.year+1,1) if vote.month==12 else (vote.year,vote.month+1)
        vote=vote.replace(year=year,month=month)
    close=vote.replace(hour=calendar['close_hour']);vote_start=int(vote.timestamp());vote_end=int(close.timestamp())
    result=dict(VOTING=dict(start=vote_start,end=vote_end),RESULT=dict(start=vote_end,end=vote_end+calendar['result_delay_seconds']))
    end=vote_start
    for phase in reversed(ORDER[:4]):
        result[phase]=dict(start=end-config['phases'][phase],end=end);end=result[phase]['start']
    return {phase:result[phase] for phase in ORDER}


def phase_at(schedule,now):
    """개최 전에는 후보 등록 대기로 두고 현재 시각의 진행 단계를 반환한다."""
    for phase in ORDER:
        if now<schedule[phase]['end']:return phase
    return 'RESULT'
