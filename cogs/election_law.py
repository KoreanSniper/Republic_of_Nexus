"""선거법 사건의 비공개 열람·소유자 최종 승인·영구 집행을 연결한다."""

import asyncio
import json
import logging
import time

import discord
from discord.ext import commands,tasks

from util.db_setup import db
from util.db_utils import add_column
from util.embed import create_embed
from util.election_schedule import load_elections
from util.election_law import (LAW_NAMES,migrate_law,evidence_links,adjudicate,penalty_plan,law_audit)
from util.election_law_views import LawHub,LawCaseView,CaseList,VerdictConfirm
from util.moderation import transaction
from util.punishment import member_policies

LOGGER=logging.getLogger(__name__)


class ElectionLaw(commands.Cog):
    """신고·검토만으로 외부 집행하지 않고 명시적 최종 승인을 분리한다."""

    def __init__(self,bot):
        """공유 DB 잠금과 네트워크 집행 잠금을 분리한다."""
        self.bot,self.db,self.lock=bot,db,bot.get_cog('Economy').lock
        self.effect_lock=asyncio.Lock()
        self.views={}

    def require(self,interaction):
        """지정 단일 서버의 실제 사용자만 허용한다."""
        self.bot.get_cog('Economy').require_guild(interaction)

    def config(self):
        """선거법 집행과 정당 복구의 공개 정책을 다시 읽는다."""
        return load_elections()

    def require_owner(self,interaction):
        """최종 처분·재심은 기존 선거 일정과 같은 소유자 권한을 적용한다."""
        self.bot.get_cog('ElectionRuntime').require_owner(interaction)

    def staff(self,user):
        """소유자와 선거 관리 권한이 설정된 담당자에게만 전체 증거 열람을 허용한다."""
        if user.id==user.guild.owner_id:
            return True
        blocked=set()
        for row in self.db.execute("SELECT e.payload FROM election_law_effects e JOIN reports r ON r.id=e.report_id WHERE r.target_id=? AND r.status='confirmed' AND r.overturned_at IS NULL AND e.kind='revoke_authority' AND e.status!='cancelled'",(user.id,)):
            blocked.update(int(value) for value in json.loads(row[0]).get('roles',[]))
        return any(row['can_manage_election'] and row['role_id'] not in blocked for row in member_policies(self.db.cursor(),user))

    async def error(self,interaction,error):
        """사건 오류를 비공개 안내로 전달한다."""
        await self.bot.get_cog('Economy').cog_app_command_error(interaction,error)

    def read_case(self,interaction,ident):
        """신고자·대상 본인·담당자 이외에는 사건 존재나 자료를 공개하지 않는다."""
        self.require(interaction)
        row=self.db.execute('SELECT * FROM reports WHERE id=? AND law_code IS NOT NULL',(ident,)).fetchone()
        if row is None or (not self.staff(interaction.user) and interaction.user.id not in (row['reporter_id'],row['target_id'])):
            raise ValueError('본인에게 열람 권한이 있는 선거법 사건을 선택하세요.')
        return row

    def hub(self,election):
        """기존 선거 조회의 영구 신고·사건 목록 버튼을 등록한다."""
        key=('hub',election)
        if key not in self.views:
            self.views[key]=LawHub(self,election)
            self.bot.add_view(self.views[key])
        return self.views[key]

    def case_view(self,ident):
        """사건별 영구 조작 버튼을 등록하며 매번 권한을 다시 검사한다."""
        key=('case',ident)
        if key not in self.views:
            self.views[key]=LawCaseView(self,ident)
            self.bot.add_view(self.views[key])
        return self.views[key]

    def verdict_view(self,ident):
        """저장한 심사 초안의 최종 승인 버튼을 재시작 후 복원한다."""
        key=('verdict',ident)
        if key not in self.views:
            self.views[key]=VerdictConfirm(self,ident)
            self.bot.add_view(self.views[key])
        return self.views[key]

    async def cog_load(self):
        """기존 데이터를 확장하고 사건·초안·허브의 영구 View를 재등록한다."""
        migrate_law(self.db)
        with transaction(self.db) as cursor:
            cursor.execute('''CREATE TABLE IF NOT EXISTS election_law_verdict_drafts(id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER NOT NULL,actor_id INTEGER NOT NULL,payload TEXT NOT NULL,created_at INTEGER NOT NULL,
                confirmed_at INTEGER)''')
            add_column(cursor,'election_law_effects','attempt_at','INTEGER')
            add_column(cursor,'election_law_effects','message_id','INTEGER')
        for row in self.db.execute('SELECT id FROM elections WHERE cycle_key IS NOT NULL').fetchall():
            self.hub(row[0])
            self.rerun_view(row[0])
        for row in self.db.execute('SELECT id FROM reports WHERE law_code IS NOT NULL').fetchall():
            self.case_view(row[0])
        for row in self.db.execute('SELECT id FROM election_law_verdict_drafts').fetchall():
            self.verdict_view(row[0])
        self.worker.start()

    def cog_unload(self):
        """해당 기능의 작업과 소유 View만 종료한다."""
        self.worker.cancel()
        for view in self.views.values():
            view.stop()

    async def show_case(self,interaction,ident):
        """당사자별로 허용된 사건 요약과 처리·이의 버튼을 비공개로 표시한다."""
        row=self.read_case(interaction,ident)
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True,thinking=True)
        status={'pending':'증거 검토 대기','confirmed':'위반 확인','dismissed':'위반 미확인'}.get(row['status'],row['status'])
        description=f'조항: {LAW_NAMES[row["law_code"]]}\n대상: <@{row["target_id"]}>\n상태: **{status}**'
        if row['overturned_at']:
            description+='\n재심으로 원처분 취소'
        if row['appeal_status']:
            description+='\n이의제기: '+row['appeal_status']
        embed=create_embed(f'⚖️ 선거법 사건 #{ident}',description,discord.Color(0x9B59B6))
        text=row['review_facts'] if row['verdict_at'] is not None else row['reason'] if self.staff(interaction.user) or interaction.user.id==row['reporter_id'] else '아직 심사 확정 전입니다.'
        embed.add_field(name='사유·심사 요약',value=discord.utils.escape_mentions(discord.utils.escape_markdown(text or '없음'))[:1000],inline=False)
        if row['verdict']:
            verdict=json.loads(row['verdict'])
            plan=verdict.get('plan',{})
            if plan:
                embed.add_field(name='확정 처분',value=self.plan_text(plan),inline=False)
        if self.staff(interaction.user):
            pending=self.db.execute("SELECT COUNT(*) FROM election_law_effects WHERE report_id=? AND status IN ('pending','uncertain')",(ident,)).fetchone()[0]
            embed.add_field(name='담당자 처리 상태',value=f'집행·통지 대기 {pending}건 · 최종 처분/재심은 소유자 승인',inline=False)
        embed.add_field(name='이의제기',value='처분 대상 본인은 아래 이의제기 버튼으로 사유와 추가 자료를 제출할 수 있습니다.',inline=False)
        embed.set_footer(text='Nexus | 증거 부족만으로 신고자를 처벌하지 않습니다.')
        await interaction.followup.send(embed=embed,view=self.case_view(ident),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    def plan_text(self,plan):
        """정수 처분 계획을 표 선택 정보 없이 간단한 한국어 안내로 바꾼다."""
        parts=[]
        for condition,text in ((plan.get('warning'),'경고'),(plan.get('fine'),f'벌금 {plan.get("fine",0):,} Nex'),
            (plan.get('timeout'),f'타임아웃 {plan.get("timeout",0):,}초'),(plan.get('ban_months'),f'출마 제한 {plan.get("ban_months",0)}개월'),
            (plan.get('disqualify'),'후보 조 자격 박탈'),(plan.get('delete'),'관련 홍보 메시지 삭제'),
            (plan.get('revoke_roles'),'입증된 관련 권한 회수'),(plan.get('void_election'),'해당 선거 무효·재선거 검토'),(plan.get('void_party'),'해당 정당 활동 무효')):
            if condition:
                parts.append(text)
        return '\n'.join(parts) or '별도 처벌 없음'

    async def list_cases(self,interaction,page):
        """담당자는 전체, 시민은 본인 신고·처분만 페이지별로 조회한다."""
        self.require(interaction)
        where='law_code IS NOT NULL'
        parameters=[]
        if not self.staff(interaction.user):
            where+=' AND (reporter_id=? OR target_id=?)'
            parameters=[interaction.user.id,interaction.user.id]
        rows=self.db.execute('SELECT * FROM reports WHERE '+where+' ORDER BY id DESC LIMIT 26 OFFSET ?',(*parameters,page*25)).fetchall()
        await interaction.followup.send(embed=create_embed('⚖️ 선거법 사건 목록',f'{page+1}페이지 · 본인 권한에 해당하는 사건만 표시합니다.'),
            view=CaseList(self,interaction.user.id,rows[:25],page,len(rows)>25),ephemeral=True)

    async def show_details(self,interaction,ident):
        """증거는 담당자에게만, 원문 신고는 신고자 본인에게만 추가 표시한다."""
        row=self.read_case(interaction,ident)
        await interaction.response.defer(ephemeral=True,thinking=True)
        texts=[]
        if self.staff(interaction.user) or interaction.user.id==row['reporter_id']:
            texts.extend(['신고 사유\n'+row['reason'],'제출 증거\n'+(row['evidence'] or '없음')])
        texts.append('확인 사실\n'+(row['review_facts'] or '심사 전'))
        if self.staff(interaction.user):
            texts.extend(['검토 증거\n'+(row['review_evidence'] or '없음'),'이의 사유\n'+(row['appeal_reason'] or '없음'),
                '이의 증거\n'+(row['appeal_evidence'] or '없음'),'재심 이유\n'+(row['appeal_review'] or '없음')])
            effects=self.db.execute('SELECT id,kind,status,error FROM election_law_effects WHERE report_id=? ORDER BY id',(ident,)).fetchall()
            texts.append('집행 상태\n'+'\n'.join(f'#{e["id"]} {e["kind"]} · {e["status"]} · {e["error"] or "오류 없음"}' for e in effects))
        elif interaction.user.id==row['target_id']:
            texts.extend(['본인 이의\n'+(row['appeal_reason'] or '없음'),'재심 이유\n'+(row['appeal_review'] or '없음')])
        lines=[]
        for text in texts:
            safe=discord.utils.escape_mentions(discord.utils.escape_markdown(text))
            lines.extend(safe[index:index+3000] for index in range(0,len(safe),3000))
        await self.bot.get_cog('Economy').send_pages(interaction,f'⚖️ 선거법 사건 #{ident} 자료',lines)

    def validate_options(self,options,report,guild,confirmed=True):
        """임의 옵션·보호 역할·다른 서버 자료를 최종 승인 전에 거부한다."""
        allowed={'law_code','intentional','severe','disqualify','recovery_nex','revoke_roles','recovery_roles','recovery_goods','party_activity','delete_messages'}
        if options.keys()-allowed:
            raise ValueError('지원하지 않는 추가 집행 자료 키가 있습니다.')
        for name in ('revoke_roles','recovery_roles'):
            values=options.get(name,[])
            if not isinstance(values,list) or len(values)>100:
                raise ValueError('집행 역할은 최대 100개 ID 목록으로 입력하세요.')
            normalized=[]
            for value in values:
                if not str(value).isascii() or not str(value).isdigit():
                    raise ValueError('집행 역할 ID는 숫자로 입력하세요.')
                role=guild.get_role(int(value))
                if role is None or role.is_default() or role.managed or role>=guild.me.top_role:
                    raise ValueError('역할 존재·관리형 여부·봇 역할 순서를 확인하세요.')
                public=getattr(self.bot,'public_config',{})
                protected={str(v) for key,v in public.items() if any(word in key for word in ('KING_ROLE','MONARCH_ROLE','CITIZEN_ROLE','PRISON_ROLE','FUGITIVE_ROLE','REGION_ROLE','TRAVEL_ROLE'))}
                if str(role.id) in protected:
                    raise ValueError('국왕·시민·수감·지역 등 보호 역할은 이 절차로 회수하지 않습니다.')
                normalized.append(role.id)
            options[name]=list(dict.fromkeys(normalized))
        if not isinstance(options.get('recovery_goods',[]),list):
            raise ValueError('환수 상품은 상품/지역/수량 객체의 목록으로 입력하세요.')
        amount=options.get('recovery_nex',0)
        if type(amount) is not int or not 0<=amount<=10**12:
            raise ValueError('입증된 Nex 환수액은 0~1조 정수로 입력하세요.')
        for item in options.get('recovery_goods',[]):
            if not isinstance(item,dict) or not isinstance(item.get('product'),str) or type(item.get('region')) is not int or not 1<=item['region']<=10 or type(item.get('quantity')) is not int or not 0<item['quantity']<=10**12:
                raise ValueError('환수 상품의 product·region·quantity 형식을 확인하세요.')
        if options.get('delete_messages') is not None:
            links=options['delete_messages']
            if not isinstance(links,list) or len(links)>100 or any(not isinstance(link,str) or not link.startswith(f'https://discord.com/channels/{guild.id}/') for link in links):
                raise ValueError('삭제 대상은 해당 서버 메시지 HTTPS 링크 목록으로 입력하세요.')
        if confirmed and report['target_id']==guild.owner_id:
            raise ValueError('국왕은 선거법 자동 집행 대상에서 제외합니다.')
        member=guild.get_member(report['target_id'])
        if confirmed and member and member.bot:
            raise ValueError('봇은 선거법 시민 제재 대상이 아닙니다.')
        options['owner_id']=guild.owner_id
        return options

    async def prepare_verdict(self,interaction,ident,confirmed,facts,evidence,options):
        """구체적인 처분·금전·역할 대상을 저장하고 아직 재산을 변경하지 않는다."""
        self.require_owner(interaction)
        report=self.read_case(interaction,ident)
        evidence_links(evidence)
        options=self.validate_options(options,report,interaction.guild,confirmed)
        proposed=dict(report)
        proposed['law_code']=options['law_code']
        plan=penalty_plan(self.db.cursor(),proposed,load_elections(),options.get('severe'),options.get('disqualify')) if confirmed else {}
        payload=dict(confirmed=confirmed,facts=facts,evidence=evidence,options=options)
        async with self.lock:
            with transaction(self.db) as cursor:
                cursor.execute('INSERT INTO election_law_verdict_drafts(report_id,actor_id,payload,created_at) VALUES (?,?,?,?)',
                    (ident,interaction.user.id,json.dumps(payload,ensure_ascii=False),int(time.time())))
                draft=cursor.lastrowid
        text=self.plan_text(plan) if confirmed else '위반 미확인 · 신고자 자동 처벌 없음'
        if options.get('recovery_nex'):
            text+=f'\n별도 입증 재산 환수 {options["recovery_nex"]:,} Nex'
        if options.get('revoke_roles') or options.get('recovery_roles'):
            text+='\n역할 ID: '+', '.join(map(str,options['revoke_roles']+options['recovery_roles']))
        text+='\n\n아직 집행되지 않았습니다. 증거·대상·처분을 확인한 후 최종 승인하세요.'
        await interaction.followup.send(embed=create_embed(f'⚖️ 사건 #{ident} 최종 검토',text,discord.Color(0xE67E22)),view=self.verdict_view(draft),ephemeral=True)

    async def confirm_verdict(self,interaction,draft):
        """원래 소유자가 저장한 초안을 재검사하고 금융·출마 제한을 한 번만 확정한다."""
        self.require_owner(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        row=self.db.execute('SELECT * FROM election_law_verdict_drafts WHERE id=?',(draft,)).fetchone()
        if row is None or row['actor_id']!=interaction.user.id:
            raise ValueError('본인이 작성한 심사 초안이 아닙니다.')
        payload=json.loads(row['payload'])
        report=self.read_case(interaction,row['report_id'])
        self.validate_options({k:v for k,v in payload['options'].items() if k!='owner_id'},report,interaction.guild,payload['confirmed'])
        async with self.lock:
            adjudicate(self.db,report['id'],interaction.user.id,interaction.guild.id,interaction.channel_id,
                payload['confirmed'],payload['facts'],payload['evidence'],int(time.time()),load_elections(),payload['options'])
            with transaction(self.db) as cursor:
                cursor.execute('UPDATE election_law_verdict_drafts SET confirmed_at=COALESCE(confirmed_at,?) WHERE id=?',(int(time.time()),draft))
        await self.flush_effects()
        await self.show_case(interaction,report['id'])

    async def flush_effects(self):
        """Discord 집행은 짧은 DB 확정과 분리하며 원장 기반으로 재시도한다."""
        from util.election_law_enforcement import flush_law_effects
        await flush_law_effects(self)

    def rerun_view(self,election):
        """원선거별 무효·재선거 관리 영구 버튼을 복원한다."""
        from util.election_rerun_views import ElectionRerunView
        key=('rerun',election)
        if key not in self.views:
            self.views[key]=ElectionRerunView(self,election)
            self.bot.add_view(self.views[key])
        return self.views[key]

    async def open_rerun_picker(self,interaction,cycle):
        """기존 소유자 일정 화면에서 해당 주기의 관리 대상을 선택한다."""
        from util.election_rerun_views import RerunElectionPicker
        self.require_owner(interaction)
        rows=self.db.execute('SELECT * FROM elections WHERE cycle_key=? ORDER BY id',(cycle,)).fetchall()
        if not rows:
            raise ValueError('관리할 선거가 없습니다.')
        await interaction.response.send_message(embed=create_embed('🗳️ 기록 보존 무효·재선거',
            '원래 표·추첨·결과·금융 이력을 삭제하지 않습니다. 무효와 기존 미반환액 처리를 각각 명시적으로 확인합니다.'),
            view=RerunElectionPicker(self,rows),ephemeral=True)

    async def show_rerun(self,interaction,election):
        """대상 상태·원래 종료·후속 선거를 소유자에게만 표시한다."""
        self.require_owner(interaction)
        row=self.db.execute('SELECT * FROM elections WHERE id=? AND cycle_key IS NOT NULL',(election,)).fetchone()
        if not row:
            raise ValueError('원선거가 없습니다.')
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True,thinking=True)
        children=self.db.execute("SELECT id,status FROM elections WHERE source_election_id=? AND contest_kind='rerun' ORDER BY id",(election,)).fetchall()
        text=f'{row["name"]}\n상태: {row["status"]}\n원래 임기 종료: <t:{row["term_end"]}:F>\n기존 표·결과·추첨·금융 원장을 유지합니다.'
        if children:
            text+='\n후속 선거: '+', '.join(f'#{child["id"]} ({child["status"]})' for child in children)
        await interaction.followup.send(embed=create_embed(f'🗳️ 원선거 #{election} 관리',text),view=self.rerun_view(election),ephemeral=True)

    async def repair_effect(self,interaction,report,ident,changes,reason):
        """불변 처분은 유지하며 대기 집행의 확인된 외부 참조만 변경한다."""
        self.require_owner(interaction)
        case=self.read_case(interaction,report)
        if not 1<=len(reason.strip())<=1000:
            raise ValueError('집행 자료 보완 이유를 입력하세요.')
        async with self.effect_lock:
            row=self.db.execute('SELECT * FROM election_law_effects WHERE id=? AND report_id=?',(ident,report)).fetchone()
            if not row or row['status'] not in ('pending','uncertain'):
                raise ValueError('같은 사건의 아직 완료되지 않은 집행만 보완할 수 있습니다.')
            allowed={'delete_messages':{'links'},'revoke_authority':{'roles'},'recover_goods_roles':{'roles'},'void_party_activity':{'reference'}}.get(row['kind'],set())
            if not changes or changes.keys()-allowed:
                raise ValueError('대상·금액·기간·집행 종류는 이 화면에서 변경할 수 없습니다.')
            payload=json.loads(row['payload'])
            if 'links' in changes:
                self.validate_options({'delete_messages':changes['links']},case,interaction.guild)
            if 'roles' in changes:
                normalized=self.validate_options({'revoke_roles':changes['roles']},case,interaction.guild)['revoke_roles']
                changes['roles']=normalized
                member=interaction.guild.get_member(case['target_id'])
                if 'applied_roles' in payload and member:
                    owned={role.id:role for role in member.roles if role.id in normalized}
                    payload['applied_roles']=list(dict.fromkeys(payload['applied_roles']+list(owned)))
                    payload.setdefault('role_permissions',{}).update({str(key):role.permissions.value for key,role in owned.items()})
            if 'reference' in changes:
                reference=changes['reference']
                if not isinstance(reference,dict) or type(reference.get('request_id')) is not int:
                    raise ValueError('원래 정당 요청 ID와 필요한 입증 자료를 입력하세요.')
                original=payload.get('reference',{})
                if original.get('request_id')!=reference['request_id']:
                    raise ValueError('확정한 원래 정당 요청은 보완 화면에서 다른 요청으로 바꾸지 않습니다.')
            payload.update(changes)
            async with self.lock:
                with transaction(self.db) as cursor:
                    cursor.execute("UPDATE election_law_effects SET payload=?,next_run=0,error=NULL WHERE id=?",(json.dumps(payload,ensure_ascii=False),ident))
                    law_audit(cursor,report,interaction.user.id,'선거법 집행 참조 보완',f'집행 #{ident} / {reason.strip()}',int(time.time()))

    @tasks.loop(seconds=30)
    async def worker(self):
        """정상 연결 중 승인된 집행·통지의 누락분만 복구한다."""
        if not self.bot.is_ready():
            return
        try:
            await self.flush_effects()
        except Exception:
            LOGGER.exception('선거법 집행 복구 보류')


async def setup(bot):
    """기존 선거 조회에 법률 심사 서비스를 연결한다."""
    await bot.add_cog(ElectionLaw(bot))
