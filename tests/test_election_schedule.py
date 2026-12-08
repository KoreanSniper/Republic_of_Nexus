"""선거 일정 계산과 명령어 유형을 실제 DB 없이 검증한다."""

from datetime import datetime
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from util.economy import KST
from util.election_schedule import load_elections,monthly_schedule,upcoming_schedule,KINDS


class ElectionScheduleTests(unittest.TestCase):
    """월말·윤년·연말에도 한국 시간 날짜가 일관되는지 확인한다."""

    def test_every_month_and_leap_year(self):
        """매월 이 일 선거·삼 일 취임과 열흘 전 공고를 검증한다."""
        config=load_elections()
        for year in (2026,2027,2028):
            for month in range(1,13):
                schedule=monthly_schedule(year,month,config)
                vote=datetime.fromtimestamp(schedule['vote_start'],KST)
                self.assertEqual((vote.day,vote.hour),(2,0))
                self.assertEqual(schedule['vote_start']-schedule['notice'],10*86400)
                self.assertEqual(schedule['vote_start']-schedule['campaign_start'],7*86400)
                self.assertEqual(datetime.fromtimestamp(schedule['term_start'],KST).day,3)
                self.assertEqual(schedule['result']-schedule['vote_end'],300)

    def test_upcoming_december_to_january(self):
        """십이월 팔 일 조회는 다음 해 일월 이 일 선거를 안내한다."""
        config=load_elections()
        stamp=int(datetime(2026,12,8,tzinfo=KST).timestamp())
        schedule=upcoming_schedule(stamp,config)
        self.assertEqual(datetime.fromtimestamp(schedule['vote_start'],KST),datetime(2027,1,2,tzinfo=KST))
        self.assertEqual(set(KINDS),{'president','parliament','governor'})

    def test_result_before_inauguration_and_month_end(self):
        """개표 뒤 취임 전에는 같은 선거 일정을 유지한다."""
        config=load_elections()
        stamp=int(datetime(2028,2,2,23,tzinfo=KST).timestamp())
        schedule=upcoming_schedule(stamp,config)
        self.assertEqual(datetime.fromtimestamp(schedule['term_end'],KST),datetime(2028,3,3,tzinfo=KST))
