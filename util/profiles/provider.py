"""기존 시스템을 읽고 공개 허용 정보만 이미지 입력으로 구성한다."""

from datetime import datetime
import json
import time
from zoneinfo import ZoneInfo

from util.economy import personal_summary,midnight,DAY
from util.profiles.configuration import ProfileError,ROOT
from util.server_information import role_groups,settings as information_settings



def table_exists(db,name):
    """아직 시작하지 않은 기능의 자료를 생성하지 않고 존재 여부만 확인한다."""
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None


def role_ids(value):
    """기존 상점 설정에서 역할 상품 식별자만 읽는다."""
    result=set()
    if isinstance(value,dict):
        raw=str(value.get('role_id') or '')
        if raw.isdecimal():result.add(int(raw))
        for item in value.values():result.update(role_ids(item))
    elif isinstance(value,list):
        for item in value:result.update(role_ids(item))
    return result


class ProfileDataProvider:
    """역할 기반 전시를 기본 제공하고 미래 소유 항목 제공자를 등록할 수 있다."""

    def __init__(self,db,public):
        """프로필 전용 복제 데이터 없이 기존 연결과 공개 설정만 보관한다."""
        self.db,self.public=db,public
        self.extensions={}

    def register_source(self,name,reader):
        """가상 칭호·배지 등의 읽기 전용 제공자를 추가하며 새 시스템을 생성하지 않는다."""
        if not name.isidentifier() or name=='role' or name in self.extensions:raise ProfileError('프로필 전시 제공자 이름을 확인하세요.')
        self.extensions[name]=reader

    def inventory(self,member):
        """실제 보유한 계급·한정판과 등록 제공자의 항목만 전시 후보로 반환한다."""
        groups=role_groups(member.guild,self.public,information_settings(self.public))
        classified={row['id']:group['name'] for group in groups for row in group['roles']}
        from util.config_values import read_config
        catalog=read_config(ROOT/'config/state_shops.json')
        ranks=role_ids(catalog.get('fixed_products',[]));limited=role_ids(catalog.get('monthly_products',{}))
        items=[];entitlements={f'role:{role.id}' for role in member.roles}
        for role in sorted(member.roles,reverse=True):
            category=classified.get(role.id)
            if role.is_default() or not (role.id in ranks or role.id in limited or category in ('계급','한정판')):continue
            category='계급' if role.id in ranks or category=='계급' else '한정판'
            items.append(dict(id=f'role:{role.id}',name=role.name[:150],color=f'#{role.color.value or 0x91A0BD:06X}',category=category,kind='role'))
        for name,reader in self.extensions.items():
            for raw in reader(member,self.db):
                ident=f'{name}:{raw["id"]}'
                if len(ident)>100:continue
                item=dict(id=ident,name=str(raw['name'])[:150],color=str(raw.get('color','#91A0BD')),category=str(raw.get('category','수집품'))[:30],kind=name)
                item['title_eligible']=bool(raw.get('title_eligible',True))
                if raw.get('image'):item['image']=str(raw['image'])
                items.append(item);entitlements.add(ident)
        interests=[role.name for role in member.roles if classified.get(role.id)=='관심분야']
        return items,entitlements,interests

    def read(self,member,prefs,inventory,interests):
        """공개 설정을 적용한 필드만 반환하고 숨긴 경제·급여 정보는 조회하지 않는다."""
        user=member.id;now=int(time.time());visible=set(prefs['visible_fields'])
        citizen=self.db.execute('''SELECT c.user_id,c.is_active,c.joined_at,d.name residence
            FROM citizens c LEFT JOIN departments d ON d.id=COALESCE(c.registered_department,c.department)
            WHERE user_id=?''',(user,)).fetchone()
        if not citizen or not citizen['is_active']:raise ProfileError('시민권을 가진 사용자만 프로필을 사용할 수 있습니다.')
        nation=str(self.public.get('NATION_NAME') or 'Nexus')
        republic=str(self.public.get('REPUBLIC_NUMBER') or '1')
        result=dict(nickname=member.display_name,sections=[],collectibles=[],brand=f'{nation} 제{republic}공화국')
        section_map={}
        def add(section,label,value):
            """승인된 정보가 있을 때만 카드 영역을 만든다."""
            if value is None or value=='':return
            if section not in section_map:
                item=dict(title=section,entries=[]);section_map[section]=item;result['sections'].append(item)
            section_map[section]['entries'].append(dict(label=label,value=str(value)))
        owned={item['id']:item for item in inventory}
        if 'xp' in visible:
            from util.xp import read_growth
            growth=read_growth(self.db.cursor(),user)
            result.update(experience=growth,experience_kind='citizen')
            add('성장','레벨',f'Lv. {growth["level"]}')
            add('성장','누적 경험치',f'{growth["total"]:,} XP')
        if 'bio' in visible and prefs.get('bio'):result['bio']=prefs['bio']
        if 'featured_title' in visible and prefs.get('featured_title_id') in owned and owned[prefs['featured_title_id']].get('title_eligible',True):result['title']=dict(owned[prefs['featured_title_id']])
        if 'residence' in visible:add('시민 정보','거주지',citizen['residence'])
        if 'citizenship' in visible:
            result['citizenship']=datetime.fromtimestamp(citizen['joined_at'],ZoneInfo('Asia/Seoul')).strftime('%Y.%m.%d')
        if 'interests' in visible and interests:add('시민 정보','관심분야',' · '.join(interests))
        financial=visible&{'balance','stock_value','assets','wealth_rank'}
        if financial:
            summary=personal_summary(self.db.cursor(),user,now)
            for field,label in [('balance','보유 Nex'),('stock_value','주식 평가금액'),('assets','총자산')]:
                if field in visible:add('자산',label,f'{summary[field]:,} Nex')
            if 'wealth_rank' in visible:
                rank=None
                if summary.get('wealth_public'):
                    rank=self.db.execute('''SELECT count(*)+1 FROM citizens WHERE is_active=1 AND wealth_public=1
                        AND (balance>? OR (balance=? AND citizen_id<?))''',(summary['balance'],summary['balance'],summary['citizen_id'])).fetchone()[0]
                add('자산','공개 재산 순위',f'{rank:,}위' if rank else '순위 미참여')
        if visible&{'work','salary'} and table_exists(self.db,'simple_work_sessions'):
            row=self.db.execute("SELECT count(*) FROM simple_work_sessions WHERE user_id=? AND status='COMPLETED'",(user,)).fetchone()
            if 'work' in visible:add('활동','완료한 일하기',f'{row[0]:,}회')
            if 'salary' in visible:add('활동','일하기 누적 보상',f'{row[0]*100:,} Nex')
        if visible&{'attendance_streak','attendance_total'} and table_exists(self.db,'attendance_records'):
            total=self.db.execute('SELECT count(*) FROM attendance_records WHERE user_id=?',(user,)).fetchone()[0]
            latest=self.db.execute('SELECT day,streak FROM attendance_records WHERE user_id=? ORDER BY day DESC LIMIT 1',(user,)).fetchone()
            streak=latest['streak'] if latest and latest['day']>=midnight(now)-DAY else 0
            if 'attendance_streak' in visible:add('활동','연속 출석',f'{streak:,}일')
            if 'attendance_total' in visible:add('활동','누적 출석',f'{total:,}일')
        if 'rank_roles' in visible:
            add('소장 정보','보유 계급',' · '.join(item['name'] for item in inventory if item['category']=='계급'))
        if 'limited_titles' in visible:
            add('소장 정보','한정판 칭호',' · '.join(item['name'] for item in inventory if item['category']=='한정판'))
        if 'collectible_count' in visible:add('소장 정보','보유 수집품',f'{len(inventory):,}개')
        if 'featured_collectibles' in visible:
            result['collection_slots']=True
            result['collectibles']=[dict(owned[ident]) for ident in prefs['featured_collectible_ids'][:5] if ident in owned]
        return result
