"""기존 제재 명령에 법률 판단서·수신 확인·독립 이의 심사를 연결한다."""

import asyncio
import json
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

from util.db_setup import db
from util.embed import create_embed
from util.legal_policy import catalog, evaluate, cancel_legal_action, suspend_legal_action, resume_legal_action
from util.command_guide import require_admin, is_staff
from util.punishment import require_authority

LOGGER = logging.getLogger(__name__)
DEFAULT_FACTS = {'victims': 1, 'loss': 0, 'directed': 0, 'self_report': False,
                 'restored': False, 'attempt': False, 'actual_gain': 0,
                 'settlement_confirmed': False, 'interested_ids': [], 'victim_ids': [],
                 'intentional': True, 'criteria_confirmed': False, 'deleted_objects': 0}
SPECIAL = {
    'S01': '성적 착취 자료 유통', 'S02': '타인 계정 탈취',
    'S03': '계정 탈취 목적의 악성 프로그램·피싱 자료 배포',
    'S04': '실제 계정 접근 정보 공개', 'S05': '개인정보 공개와 실제 위해·집단 괴롭힘 요구',
    'S06': '무단 관리자 권한 취득·부여 또는 계좌·투표·제재 기록 고의 변조',
    'S07': '무단 채널·카테고리·역할 합계 3개 이상 삭제', 'S08': '확인된 영구 차단 회피 계정',
}


class LegalDecision(discord.ui.Modal, title='법률 판단서 · 사실과 증거 확인'):
    """관리자가 확인한 사실만 입력받고 제재 단계는 법률에 따라 계산한다."""

    def __init__(self, cog, actor, target, kind, value, reason, message):
        """명령에서 정한 대상과 요청 수량을 변경할 수 없도록 보관한다."""
        super().__init__(timeout=600)
        self.cog, self.actor, self.target, self.kind, self.value = cog, actor, target, kind, value
        self.warning_message = message
        self.codes = discord.ui.TextInput(label='적용 코드 (예: C13 / 여러 개는 쉼표)', max_length=100)
        self.occurred = discord.ui.TextInput(label='행위 시각 (한국 시간 YYYY-MM-DD HH:MM:SS)', default=datetime.now(ZoneInfo('Asia/Seoul')).strftime('%Y-%m-%d %H:%M:%S'), max_length=19)
        self.finding = discord.ui.TextInput(label='인정 사실·구성요건·예외 검토', style=discord.TextStyle.paragraph, default=reason[:1500] or None, max_length=1500)
        self.evidence = discord.ui.TextInput(label='증거와 반대 자료 검토 (메시지 링크 등)', style=discord.TextStyle.paragraph, max_length=1500)
        self.facts = discord.ui.TextInput(label='확인된 양정 사실 (JSON · 미수는 기수와 구분)', style=discord.TextStyle.paragraph, default=json.dumps(DEFAULT_FACTS), max_length=1800)
        for item in (self.codes, self.occurred, self.finding, self.evidence, self.facts):
            self.add_item(item)

    async def on_submit(self, interaction):
        """수량·권한·양정을 다시 확인하고 기존 집행기를 통해 실제 처벌을 처리한다."""
        if interaction.user.id != self.actor:
            raise ValueError('판단서 작성자가 다릅니다.')
        require_admin(interaction, self.cog.bot.public_config, self.cog.bot.target_guild.id)
        stamp = int(time.time())
        occurred = int(datetime.strptime(str(self.occurred), '%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo('Asia/Seoul')).timestamp())
        if occurred > stamp:
            raise ValueError('미래의 행위를 제재할 수 없습니다.')
        installed = db.execute('SELECT MIN(installed_at) FROM legal_versions').fetchone()[0]
        if occurred < installed:
            raise ValueError('새 법률을 시행 전 행위에 소급 적용할 수 없습니다. 이전 근거의 적법한 검토가 필요합니다.')
        raw = json.loads(str(self.facts))
        if not isinstance(raw, dict) or set(raw) != set(DEFAULT_FACTS):
            raise ValueError('양정 정보의 항목을 추가하거나 삭제하지 마세요.')
        for key in ('victims', 'loss', 'directed', 'actual_gain','deleted_objects'):
            if type(raw[key]) is not int or not 0 <= raw[key] <= 10**12:
                raise ValueError(key + '에는 음수가 아닌 정수를 입력하세요.')
        for key in ('self_report', 'restored', 'attempt', 'settlement_confirmed','intentional','criteria_confirmed'):
            if type(raw[key]) is not bool:
                raise ValueError(key + '에는 true 또는 false를 입력하세요.')
        if not isinstance(raw['interested_ids'], list) or any(type(ident) is not int or ident <= 0 for ident in raw['interested_ids']):
            raise ValueError('interested_ids에는 신고자·피해자·직접 이해관계자의 사용자 ID 목록을 입력하세요.')
        if not isinstance(raw['victim_ids'],list) or any(type(ident) is not int or ident<=0 for ident in raw['victim_ids']):
            raise ValueError('victim_ids에는 직접 피해자의 사용자 ID 목록을 입력하세요.')
        if not raw['criteria_confirmed']:
            raise ValueError('구성요건·예외·반대 자료·고의 여부를 검토한 후 criteria_confirmed를 true로 확인하세요.')
        raw['interested_ids'] = list(set(raw['interested_ids']) | set(raw['victim_ids']))
        codes = list(dict.fromkeys(item.strip().upper() for item in str(self.codes).split(',')))
        if self.kind == 'ban':
            if len(codes) != 1 or codes[0] not in SPECIAL:
                raise ValueError('영구 차단은 형법 제21조 특별 제재 코드 S01~S08 중 하나를 선택하세요.')
            decision = dict(code=codes[0], label=SPECIAL[codes[0]], kind='ban', value=0, stage=None)
            if codes[0]=='S07' and raw['deleted_objects']<3:
                raise ValueError('S07은 무단 삭제한 채널·카테고리·역할이 합계 3개 이상이어야 합니다.')
            version = catalog(db.cursor())[1]
        elif self.value == -1 and self.kind == 'prison':
            if codes != ['L01'] or not raw['victim_ids']:
                raise ValueError('무기징역은 L01 코드와 victim_ids의 같은 피해자 정보가 필요합니다.')
            prior = db.execute('''SELECT l.* FROM legal_assessments l JOIN moderation_actions a ON a.id=l.action_id
                WHERE l.guild_id=? AND l.target_id=? AND l.occurred_at>=? AND l.occurred_at<?
                AND l.finalized_at<=? AND a.is_revoked=0 AND a.is_false_positive=0
                AND (l.appealed_at IS NULL OR l.review_outcome='uphold')''',
                (interaction.guild_id,self.target,occurred-90*86400,occurred,occurred)).fetchall()
            qualified = any(sum('C06' in json.loads(item['codes']) and json.loads(item['decision'])['kind']=='prison'
                and json.loads(item['decision'])['value']>=7*86400 and victim in json.loads(item['facts']).get('victim_ids',[])
                for item in prior)>=2 for victim in raw['victim_ids'])
            if not qualified:
                raise ValueError('최근 90일 같은 피해자에 대한 7일 이상 괴롭힘 징역의 이전 확정 2건이 없습니다.')
            decision = dict(code='L01',label='확정 징역 이후 같은 피해자에 대한 반복 괴롭힘',kind='prison',value=-1,stage=None)
            version = catalog(db.cursor())[1]
        else:
            decision = evaluate(db.cursor(), interaction.guild_id, self.target, codes, raw, occurred)
            version = decision['version']
            if self.kind == 'confiscate':
                if not all(code in {'C13','C14','C15','C16'} for code in codes) or raw['attempt'] or not raw['settlement_confirmed'] or not raw['intentional']:
                    raise ValueError('몰수는 고의적 경제 위반의 기수와 선행 피해 복구·벌금 정산 확인이 필요합니다.')
                prior = db.execute('''SELECT l.codes FROM legal_assessments l JOIN moderation_actions a ON a.id=l.action_id
                    WHERE l.guild_id=? AND l.target_id=? AND l.occurred_at>=? AND l.occurred_at<?
                    AND l.finalized_at<=? AND l.appealed_at IS NULL AND a.is_revoked=0 AND a.is_false_positive=0
                    AND a.punishment_type!='confiscate' ''', (interaction.guild_id,self.target,occurred-2592000,occurred,occurred)).fetchall()
                count = sum(bool(set(json.loads(row[0])) & {'C13','C14','C15','C16'}) for row in prior)
                if raw['actual_gain'] < 10000 and count < 2:
                    raise ValueError('실제 부당 취득 10,000 Nex 이상 또는 이전 확정 경제 위반 2건 조건을 충족하지 않습니다.')
                decision.update(kind='confiscate', value=0)
        finding_only = self.kind=='warn' and decision['kind']=='finding'
        if not finding_only and (decision['kind'] != self.kind or decision['value'] != self.value):
            raise ValueError(f"법률 계산 결과는 {decision['kind']} · {decision['value']}입니다. 이 수량으로 명령을 다시 실행하세요. (징역은 초 단위)")
        authority_kind = 'timeout' if self.kind == 'prison' else self.kind
        require_authority(db.cursor(), interaction, interaction.guild_id, authority_kind,
                          seconds=max(1,self.value) if self.kind=='prison' else 0, amount=self.value if self.kind=='fine' else 0)
        if (self.kind in {'ban','confiscate'} or self.value==-1) and interaction.user.id != interaction.guild.owner_id:
            raise ValueError('국왕의 확인이 필요합니다.')
        with db:
            cur = db.execute('''INSERT INTO legal_assessments(request_id,guild_id,actor_id,target_id,version,codes,decision,facts,evidence,occurred_at,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)''', (interaction.id, interaction.guild_id, interaction.user.id, self.target, version,
                    json.dumps([decision['code']]), json.dumps(decision,ensure_ascii=False), json.dumps(raw),
                    json.dumps({'finding':str(self.finding),'evidence':str(self.evidence)},ensure_ascii=False), occurred,stamp))
            ident = cur.lastrowid
        reason = f"[법률#{ident}] {decision['code']} · {decision.get('stage','특별')}단계 · {str(self.finding)[:650]}"
        member = await interaction.guild.fetch_member(self.target)
        if finding_only:
            from util.punishment import protect_target,member_level
            from util.db_utils import insert_data
            from util.moderation import audit_change
            from util.legal_policy import bind_action
            # 0단계 경고 면제는 처벌을 보내지 않고 위반 판단과 이의제기 경로만 남긴다.
            level=member_level(db.cursor(),interaction.user)
            target_level=protect_target(db.cursor(),interaction.user,member,'warn')
            with db:
                action_id=insert_data(db.cursor(),'moderation_actions',dict(message_id=interaction.id,guild_id=interaction.guild_id,
                    channel_id=interaction.channel_id,user_id=self.target,rule_ids='[]',punishment_type='finding',
                    reason=reason,source='legal_finding',executor_id=interaction.user.id,executor_level=level,
                    target_level=target_level,timeout_seconds=0,created_at=stamp,finished_at=stamp,sanction_status='success',status='success'))
                bind_action(db.cursor(),reason,action_id)
                audit_change(db.cursor(),interaction.user.id,'제재 면제 · 위반 판단',reason,self.target)
            await interaction.response.send_message('0단계로 제재를 면제하고 위반 판단만 기록했습니다. 당사자는 통지 후 이의를 제기할 수 있습니다.',ephemeral=True)
            return
        if self.kind == 'fine':
            await self.cog.bot.get_cog('Fines').levy(interaction, member, self.value, reason)
        elif self.kind == 'confiscate':
            await self.cog.bot.get_cog('Fines').confiscation(interaction, member, reason)
        elif self.kind == 'prison':
            await self.cog.bot.get_cog('Prison').imprison(interaction, member, '-1' if self.value==-1 else str(self.value)+'S', reason)
        elif self.kind == 'ban':
            cog = self.cog.bot.get_cog('Punishments')
            await cog.ban.callback(cog, interaction, member, reason)
        else:
            await self.cog.bot.get_cog('Punishments').execute_punishment(interaction, self.target, 'warn', reason, warning_message=self.warning_message)

    async def on_error(self, interaction, error):
        """입력·집행 오류를 비공개로 안내한다."""
        await self.cog.error(interaction, error)


class AppealModal(discord.ui.Modal, title='제재 이의제기'):
    """대상자에게만 이의제기 이유와 새 자료를 받는다."""

    reason = discord.ui.TextInput(label='이의제기 이유와 근거 자료', style=discord.TextStyle.paragraph, max_length=1800)

    def __init__(self, cog, ident):
        """이의를 제기할 법률 판단서 번호를 고정한다."""
        super().__init__()
        self.cog, self.ident = cog, ident

    async def on_submit(self, interaction):
        """사건을 심사 대기로 전환하고 추가 집행 정지를 예약한다."""
        row = db.execute('SELECT * FROM legal_assessments WHERE id=?', (self.ident,)).fetchone()
        if not row or row['target_id'] != interaction.user.id:
            raise ValueError('본인 사건만 이의를 제기할 수 있습니다.')
        if row['appealed_at']:
            raise ValueError('이미 접수된 이의제기입니다. 추가 자료는 기존 민원·신고 경로로 제출하세요.')
        with db:
            db.execute('UPDATE legal_assessments SET appeal=?,appealed_at=?,finalized_at=NULL WHERE id=? AND appealed_at IS NULL',
                       (str(self.reason),int(time.time()),self.ident))
        suspend_legal_action(db,self.ident,int(time.time()))
        await interaction.response.send_message(embed=create_embed('이의제기 접수', '추가 집행·징수를 정지하고 독립 심사를 요청합니다. 결정 기한은 접수부터 7일이며, 사유를 고지한 경우 한 번만 7일 연장할 수 있습니다.'), ephemeral=True)

    async def on_error(self, interaction, error):
        """접수 실패를 신청자에게만 알린다."""
        await self.cog.error(interaction, error)


class ReviewModal(discord.ui.Modal, title='독립 심사 결정'):
    """제척 검사를 통과한 담당자에게 결정 이유를 받는다."""

    reason = discord.ui.TextInput(label='자료 검토·상대방 설명·결정 이유', style=discord.TextStyle.paragraph, max_length=1800)

    def __init__(self, cog, ident, outcome):
        """유지·취소·기간 연장 중 선택한 작업을 보관한다."""
        super().__init__()
        self.cog, self.ident, self.outcome = cog, ident, outcome

    async def on_submit(self, interaction):
        """최초 집행자와 이해관계자의 심사를 차단하고 결정 기록을 보존한다."""
        self.cog.require_reviewer(interaction, self.ident)
        if self.outcome=='extend':
            with db:
                changed=db.execute('''UPDATE legal_assessments SET extended_at=?,extension_by=?,extension_reason=?
                    WHERE id=? AND extended_at IS NULL AND review_outcome IS NULL AND appealed_at+604800>?''',
                    (int(time.time()),interaction.user.id,str(self.reason),self.ident,int(time.time()))).rowcount
            if not changed:
                raise ValueError('한 번만, 기존 결정 기한이 지나기 전에 연장할 수 있습니다.')
            await interaction.response.send_message('추가 자료 검토 사유와 7일 연장을 기록했습니다. 대상자에게 사유를 안내합니다.',ephemeral=True)
            return
        with db:
            changed = db.execute('''UPDATE legal_assessments SET review_by=?,review_reason=?,reviewed_at=?,review_outcome=?
                WHERE id=? AND review_outcome IS NULL''', (interaction.user.id,str(self.reason),int(time.time()),self.outcome,self.ident)).rowcount
        if not changed:
            raise ValueError('이미 결정된 사건입니다.')
        await interaction.response.send_message(embed=create_embed('심사 결정 기록', '결정 이유를 저장했습니다. 기존 제재의 취소·복구 또는 재개 결과는 처리 후 당사자에게 안내됩니다.'), ephemeral=True)

    async def on_error(self, interaction, error):
        """심사 권한·처리 오류를 비공개로 안내한다."""
        await self.cog.error(interaction, error)


class CaseButton(discord.ui.DynamicItem[discord.ui.Button], template=r'nexus:legal:(?P<id>\d+):(?P<op>ack|appeal|uphold|cancel|extend)'):
    """재시작 후에도 당사자 확인과 독립 심사 버튼을 복구한다."""

    def __init__(self, ident, op, label):
        """사건 번호와 수행할 작업을 버튼에 저장한다."""
        self.ident, self.op = ident, op
        super().__init__(discord.ui.Button(label=label, custom_id=f'nexus:legal:{ident}:{op}'))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        """저장된 사건 버튼을 다시 연결한다."""
        return cls(int(match['id']),match['op'],item.label)

    async def callback(self, interaction):
        """DM에서도 본인 사건인지 검사하고 서버에서는 독립 담당자 권한을 확인한다."""
        cog = interaction.client.get_cog('LegalAdjudication')
        try:
            row = db.execute('SELECT * FROM legal_assessments WHERE id=?', (self.ident,)).fetchone()
            if not row:
                raise ValueError('사건을 찾을 수 없습니다.')
            if self.op in {'ack','appeal'}:
                if row['target_id'] != interaction.user.id:
                    raise ValueError('본인 사건만 사용할 수 있습니다.')
                if self.op == 'appeal':
                    await interaction.response.send_modal(AppealModal(cog,self.ident))
                else:
                    with db:
                        db.execute('UPDATE legal_assessments SET acknowledged_at=COALESCE(acknowledged_at,?) WHERE id=?', (int(time.time()),self.ident))
                    await interaction.response.send_message('통지 수신을 확인했습니다. 이의제기 권리는 유지됩니다.', ephemeral=True)
            else:
                cog.require_reviewer(interaction,self.ident)
                await interaction.response.send_modal(ReviewModal(cog,self.ident,self.op))
        except Exception as error:
            await cog.error(interaction,error)


def case_view(ident, review=False):
    """사용자용과 독립 심사용 버튼을 서로 구분한다."""
    view = discord.ui.View(timeout=None)
    for op,label in ([('uphold','유지 결정'),('cancel','취소 결정'),('extend','7일 연장')] if review else [('ack','통지 확인'),('appeal','이의제기')]):
        view.add_item(CaseButton(ident,op,label))
    return view


class PersonalCases(discord.ui.View):
    """본인 기록만 조회하고 기존 자동 제재도 이의제기 절차로 연결한다."""

    def __init__(self, cog, user_id, rows):
        """공개된 사용자 정보 없이 개인용 선택 목록을 구성한다."""
        super().__init__(timeout=300)
        self.cog,self.user_id=cog,user_id
        self.select=discord.ui.Select(placeholder='조회하거나 이의를 제기할 처벌을 선택하세요.',options=[
            discord.SelectOption(label=f"#{row['id']:06d} · {row['punishment_type']}"[:100],value=str(row['id']),description=(row['reason'] or '기록 확인')[:100]) for row in rows])
        self.select.callback=self.selected
        self.add_item(self.select)

    async def selected(self, interaction):
        """기존 제재를 소급 재판하지 않고 통지와 이의제기 기록만 추가한다."""
        if interaction.user.id!=self.user_id:
            return
        action=db.execute('SELECT * FROM moderation_actions WHERE id=? AND user_id=? AND guild_id=?',
            (int(self.select.values[0]),self.user_id,self.cog.bot.target_guild.id)).fetchone()
        if not action or action['is_revoked']:
            raise ValueError('이미 취소되었거나 본인 사건이 아닙니다.')
        case=db.execute('SELECT id FROM legal_assessments WHERE action_id=?',(action['id'],)).fetchone()
        if case:
            ident=case[0]
        else:
            if action['punishment_type'] not in {'warn','timeout','fine','confiscate','ban','finding'} or action['sanction_status'] not in {'success','review'}:
                raise ValueError('확인되지 않은 집행 결과는 먼저 민원 경로로 확인하세요.')
            stamp=int(time.time())
            value=action['fine_amount'] if action['punishment_type']=='fine' else action['timeout_seconds']
            decision=dict(code='SPAM' if action['source']=='spam' else '기존 근거',label=action['reason'],kind=action['punishment_type'],value=value,stage=action['spam_count'])
            with db:
                cur=db.execute('''INSERT INTO legal_assessments(request_id,guild_id,actor_id,target_id,version,codes,decision,facts,evidence,occurred_at,created_at,action_id)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',(interaction.id,action['guild_id'],action['executor_id'] or self.cog.bot.user.id,self.user_id,
                    '기존 기록 조회 · 소급 적용 없음','[]',json.dumps(decision,ensure_ascii=False),json.dumps(DEFAULT_FACTS),
                    json.dumps({'finding':action['reason'],'evidence':'기존 처벌 및 감지 로그 참고'},ensure_ascii=False),action['created_at'],stamp,action['id']))
                ident=cur.lastrowid
        await interaction.response.send_message(embed=create_embed('내 제재 기록',f"처벌 **#{action['id']:06d}**\n\n{action['reason']}\n\n아래 버튼에서 통지를 확인하거나 이의를 제기할 수 있습니다."),view=case_view(ident),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def on_error(self, interaction, error, item):
        """개인 기록 오류를 비공개로 안내한다."""
        await self.cog.error(interaction,error)


class MyCasesButton(discord.ui.DynamicItem[discord.ui.Button],template=r'nexus:legal:mine:(?P<page>\d+)'):
    """요약 규칙 아래에서 누구나 본인 제재만 열람하는 영구 버튼이다."""

    def __init__(self,page=0,label='내 제재 · 이의제기'):
        """개인 목록의 페이지 번호를 저장한다."""
        self.page=page
        super().__init__(discord.ui.Button(label=label,custom_id=f'nexus:legal:mine:{page}'))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        """재시작한 뒤에도 개인 목록 버튼을 복구한다."""
        return cls(int(match['page']),item.label)

    async def callback(self, interaction):
        """다른 사람의 제재를 노출하지 않고 최대 25건씩 조회한다."""
        cog=interaction.client.get_cog('LegalAdjudication')
        if interaction.guild_id!=cog.bot.target_guild.id:
            return
        rows=db.execute('''SELECT * FROM moderation_actions WHERE guild_id=? AND user_id=? AND is_revoked=0
            AND punishment_type IN ('warn','timeout','fine','confiscate','ban','finding') ORDER BY id DESC LIMIT 26 OFFSET ?''',
            (interaction.guild_id,interaction.user.id,self.page*25)).fetchall()
        if not rows:
            await interaction.response.send_message('조회할 제재가 없습니다.',ephemeral=True)
            return
        view=PersonalCases(cog,interaction.user.id,rows[:25])
        if self.page>0:
            view.add_item(MyCasesButton(self.page-1,'이전 기록'))
        if len(rows)>25:
            view.add_item(MyCasesButton(self.page+1,'다음 기록'))
        await interaction.response.send_message(embed=create_embed('내 제재 기록','본인에게만 표시됩니다. 기록을 선택해 상세 안내와 이의제기 경로를 확인하세요.'),view=view,ephemeral=True)


class LegalAdjudication(commands.Cog):
    """새 명령 없이 기존 제재 명령과 법률 절차를 연결한다."""

    def __init__(self, bot):
        """기존 제재 잠금과 별도로 통지 대기열 잠금을 준비한다."""
        self.bot, self.lock = bot, asyncio.Lock()

    async def cog_load(self):
        """법률 절차 복구 작업을 시작한다."""
        self.worker.start()

    def cog_unload(self):
        """종료 시 작업을 중지한다."""
        self.worker.cancel()

    async def begin(self, interaction, target, kind, value=0, reason='', message=None):
        """관리자에게 기존 명령 인자를 유지한 법률 판단서를 표시한다."""
        require_admin(interaction,self.bot.public_config,self.bot.target_guild.id)
        await interaction.response.send_modal(LegalDecision(self,interaction.user.id,target.id,kind,value,reason,message))

    async def error(self, interaction, error):
        """예상 가능한 입력 오류와 내부 오류를 구분해 사용자에게 안내한다."""
        from util.audit_logs import mark_command_failure
        mark_command_failure(interaction,error)
        if isinstance(error,(ValueError,discord.app_commands.CheckFailure)):
            text = str(error)
        else:
            LOGGER.exception('법률 절차 처리 실패',exc_info=error)
            text = '법률 절차 처리 중 오류가 발생했습니다. 기존 기록은 유지되며 관리자의 확인이 필요합니다.'
        if interaction.response.is_done():
            await interaction.followup.send(text,ephemeral=True)
        else:
            await interaction.response.send_message(text,ephemeral=True)

    def require_reviewer(self, interaction, ident):
        """최초 집행자·대상자·직접 이해관계자의 최종 심사를 차단한다."""
        require_admin(interaction,self.bot.public_config,self.bot.target_guild.id)
        row = db.execute('SELECT * FROM legal_assessments WHERE id=?',(ident,)).fetchone()
        if not row or not row['appealed_at'] or row['review_outcome']:
            raise ValueError('독립 심사 대기 사건이 아닙니다.')
        if int(time.time())>=row['appealed_at']+604800*(2 if row['extended_at'] else 1):
            raise ValueError('심사 결정 기한이 지났습니다. 취소·복구 절차를 처리합니다.')
        excluded = {row['actor_id'],row['target_id'],*json.loads(row['facts']).get('interested_ids',[])}
        if interaction.user.id in excluded:
            raise ValueError('최초 집행자·대상자·직접 이해관계자는 이 사건을 최종 심사할 수 없습니다.')

    @tasks.loop(seconds=15)
    async def worker(self):
        """누락 통지·이의 정지·7일 확정·심사 기한 취소를 재시작 후에도 처리한다."""
        if not self.bot.is_ready():
            return
        async with self.lock:
            for row in db.execute('SELECT * FROM legal_assessments WHERE action_id IS NOT NULL').fetchall():
                try:
                    await self.process(dict(row))
                except Exception:
                    LOGGER.exception('법률 사건 복구 대기: %s',row['id'])

    async def process(self, row):
        """한 사건의 통지·확정·독립 심사를 기존 원장과 역할 처리기로 정산한다."""
        now = int(time.time())
        action = db.execute('SELECT * FROM moderation_actions WHERE id=?',(row['action_id'],)).fetchone()
        if not action:
            return
        guild = self.bot.get_guild(row['guild_id'])
        if guild is None:
            return
        if action['is_revoked']:
            if row['appealed_at']:
                await self.restore_user(guild,action['user_id'],action['id'])
                await self.resolution_notice(row,guild,'취소',row['review_reason'] or '처벌 취소·복구')
            return
        if row['appealed_at']:
            suspend_legal_action(db,row['id'],now)
            outcome = row['review_outcome']
            if outcome == 'cancel' or (not outcome and now >= row['appealed_at']+604800*(2 if row['extended_at'] else 1)):
                async with self.bot.get_cog('Economy').lock:
                    async with self.bot.get_cog('Punishments').lock:
                        cancel_legal_action(db,row['id'],now)
                await self.restore_user(guild,action['user_id'],action['id'])
                await self.resolution_notice(row,guild,'취소',row['review_reason'] or '독립 심사 결정 기한 경과')
                return
            if outcome == 'uphold':
                resume_legal_action(db,row['id'],now)
                await self.restore_user(guild,action['user_id'],action['id'])
                await self.resolution_notice(row,guild,'유지',row['review_reason'])
            else:
                await self.restore_user(guild,action['user_id'],action['id'])
                await self.publish_review(row,guild)
                if row['extended_at']:
                    await self.resolution_notice(row,guild,'심사 기간 연장',row['extension_reason'])
                return
        if row['acknowledged_at'] and not row['finalized_at'] and (row['review_outcome']=='uphold' or now>=row['acknowledged_at']+7*86400):
            with db:
                db.execute('UPDATE legal_assessments SET finalized_at=? WHERE id=? AND finalized_at IS NULL',(now,row['id']))
        await self.publish_notice(row,guild)

    async def resolution_notice(self, row, guild, label, reason):
        """취소·유지·연장 사유를 당사자에게 중복 없이 안내한다."""
        key=f'legal_resolution:{row["id"]}:{label}'
        if db.execute('SELECT 1 FROM settings WHERE key=?',(key,)).fetchone():
            return
        user=guild.get_member(row['target_id']) or await self.bot.fetch_user(row['target_id'])
        await user.send(embed=create_embed('⚖️ 독립 심사 · '+label,f"처벌 #{row['action_id']:06d}\n\n{reason}"),allowed_mentions=discord.AllowedMentions.none())
        with db:
            db.execute('INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)',(key,str(int(time.time()))))

    async def restore_user(self, guild, user_id, action_id):
        """정지·취소된 감옥과 예약 차단의 실제 역할 복구를 기존 처리기에 맡긴다."""
        action=db.execute('SELECT * FROM moderation_actions WHERE id=?',(action_id,)).fetchone()
        case=db.execute('SELECT * FROM legal_assessments WHERE action_id=?',(action_id,)).fetchone()
        if action and case and action['source']=='spam' and action['punishment_type']=='timeout':
            try:
                member=await guild.fetch_member(user_id)
            except discord.NotFound:
                member=None
            if member:
                current=int(member.timed_out_until.timestamp()) if member.timed_out_until else 0
                owned=action['timeout_applied_until'] or 0
                suspended=action['is_revoked'] or case['review_outcome']!='uphold'
                if suspended and owned and abs(current-owned)<=1:
                    await member.timeout(None,reason='Nexus 독립 심사 · 추가 집행 정지')
                elif not suspended and owned>max(int(time.time()),current):
                    from datetime import timezone
                    await member.timeout(datetime.fromtimestamp(owned,timezone.utc),reason='Nexus 독립 심사 유지 · 기존 남은 기간 재개')
        if db.execute('SELECT 1 FROM prison_states WHERE user_id=?',(user_id,)).fetchone():
            await self.bot.get_cog('Prison').apply_user(guild,user_id)
        scheduled = db.execute('SELECT status FROM scheduled_executions WHERE action_id=?',(action_id,)).fetchone()
        if scheduled and scheduled[0]=='executed' and action['is_revoked']:
            other=db.execute("SELECT 1 FROM moderation_actions WHERE guild_id=? AND user_id=? AND id!=? AND punishment_type='ban' AND is_revoked=0 AND sanction_status='success'",(guild.id,user_id,action_id)).fetchone()
            if not other:
                try:
                    await guild.unban(discord.Object(id=user_id),reason='Nexus 독립 심사 취소')
                except discord.NotFound:
                    pass
            with db:
                db.execute("UPDATE scheduled_executions SET status='cancelled' WHERE action_id=?",(action_id,))
        if scheduled and scheduled[0]=='restoring':
            await self.bot.get_cog('Executions').restore_cancelled(guild,action_id)

    async def publish_notice(self, row, guild):
        """전송 실패 시 재시도하되 DM 성공을 수신 확인으로 간주하지 않는다."""
        key = f'legal_notice:{row["id"]}'
        if db.execute('SELECT 1 FROM settings WHERE key=?',(key,)).fetchone():
            return
        target = guild.get_member(row['target_id']) or await self.bot.fetch_user(row['target_id'])
        decision = json.loads(row['decision'])
        names={'fine':'벌금','prison':'징역','ban':'영구 차단','warn':'경고','finding':'제재 면제 · 위반 판단','confiscate':'재산몰수','timeout':'타임아웃'}
        detail='무기징역' if decision['value']==-1 else f"{decision['value']:,} Nex" if decision['kind']=='fine' else f"{decision['value']:,}초" if decision['kind'] in {'prison','timeout'} else ''
        embed = create_embed('⚖️ 법률 판단 및 이의제기 안내',
            f"처벌 번호: **#{row['action_id']:06d}**\n적용: **{decision['code']} · {decision['label']}**\n"
            f"단계: {decision.get('stage') if decision.get('stage') is not None else '특별'}\n종류: {names.get(decision['kind'],decision['kind'])} {detail}\n"
            f"집행자: <@{row['actor_id']}>\n\n통지 확인 후 7일 동안 이의를 제기할 수 있습니다. 집행 중이거나 통지되지 않은 사건·객관적인 새 자료는 이후에도 접수합니다.")
        evidence = json.loads(row['evidence'])
        embed.add_field(name='인정 사실',value=evidence['finding'][:1000],inline=False)
        facts=json.loads(row['facts'])
        embed.add_field(name='계산 근거',value=f"재범 {decision.get('repeats',0)}건 · 직접 피해자 {facts.get('victims',0)}명 · 확인 피해 {facts.get('loss',0):,} Nex\n"
            f"자진 신고 {'인정' if facts.get('self_report') else '없음'} · 전부 복구 {'인정' if facts.get('restored') else '없음'} · 미수 {'인정' if facts.get('attempt') else '아님'}\n상세 증거는 기존 비공개 민원 경로로 열람 요청할 수 있습니다.",inline=False)
        view=case_view(row['id'])
        action=db.execute('SELECT * FROM moderation_actions WHERE id=?',(row['action_id'],)).fetchone()
        if action and action['source']=='command_channel':
            embed.add_field(name='벌금 납부',value=f"부과 {action['fine_amount']:,} Nex · 납부 {action['fine_paid']:,} Nex · 미납 {action['fine_due']:,} Nex",inline=False)
            fines=self.bot.get_cog('Fines')
            if fines and action['fine_due']:
                payment=fines.payment_view(row['target_id'])
                for item in list(payment.children):
                    payment.remove_item(item)
                    view.add_item(item)
        await target.send(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
        with db:
            db.execute('INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)',(key,str(int(time.time()))))

    async def publish_review(self, row, guild):
        """지정 관리자 로그에 독립 심사 요청을 한 번 게시한다."""
        key = f'legal_review:{row["id"]}'
        if db.execute('SELECT 1 FROM settings WHERE key=?',(key,)).fetchone():
            return
        channel=None
        for setting in ('LEGAL_REVIEW_CHANNEL_ID','COMMAND_LOG_CHANNEL_ID','PUNISHMENT_CHANNEL_ID'):
            candidate=guild.get_channel(int(self.bot.public_config.get(setting) or 0))
            if candidate is None or not isinstance(candidate,discord.TextChannel):
                continue
            if candidate.permissions_for(guild.default_role).view_channel:
                continue
            if any(not member.bot and not is_staff(member,self.bot.public_config) and candidate.permissions_for(member).view_channel for member in guild.members):
                continue
            channel=candidate
            break
        if channel is None:
            if not getattr(self,'review_channel_warning',False):
                LOGGER.warning('독립 심사 게시 보류: 일반 이용자가 볼 수 없는 명령어 로그 또는 제재 로그 채널이 필요합니다.')
                self.review_channel_warning=True
            return
        embed = create_embed('⚖️ 독립 심사 요청',f"사건 #{row['action_id']:06d}\n대상: <@{row['target_id']}>\n최초 집행자: <@{row['actor_id']}>\n결정 기한: <t:{row['appealed_at']+604800}:F>\n\n추가 집행·징수는 정지됩니다. 기한 안에 독립 심사를 마치지 못하면 취소·복구합니다.")
        embed.add_field(name='이의제기',value=row['appeal'][:1000],inline=False)
        await channel.send(embed=embed,view=case_view(row['id'],True),allowed_mentions=discord.AllowedMentions.none())
        with db:
            db.execute('INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)',(key,str(int(time.time()))))


async def setup(bot):
    """공식 명령을 추가하지 않고 법률 판단과 영구 절차 버튼을 등록한다."""
    bot.add_dynamic_items(CaseButton)
    await bot.add_cog(LegalAdjudication(bot))
