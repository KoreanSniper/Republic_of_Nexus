"""코드를 실행하지 않는 사용자 메시지 정의·권한·콘텐츠·게시 저장소."""

import ipaddress
import json
from pathlib import Path
import re
import time
import unicodedata
from urllib.parse import urlparse
import uuid
import emoji

import discord
from util.moderation import find_violations,transaction
from util.spam import emoji_count

ROOT=Path(__file__).resolve().parents[1]
BUTTON_ACTIONS={'guide':'안내 메시지','private':'비공개 안내','link':'외부 링크','approval':'찬반 응답','choice':'선택지 응답','menu':'선택 메뉴 열기'}
STYLES={'Primary':1,'Secondary':2,'Success':3,'Danger':4,'Link':5}


def configuration():
    """제작 빈도·컴포넌트 한도·URL 정책을 공개 설정에서 읽는다."""
    value=json.loads((ROOT/'config/message_builder.json').read_text(encoding='utf-8-sig'))
    for key in ('draft_interval_seconds','publish_interval_seconds','response_interval_seconds','maximum_drafts_per_user','draft_retention_days'):
        if type(value[key]) is not int or not 1<=value[key]<=86400:raise ValueError('메시지 제작 한도 설정을 확인하세요.')
    if not 1<=value['maximum_buttons']<=20 or not 1<=value['maximum_options']<=25 or not 1<=value['maximum_fields']<=25:raise ValueError('메시지 구성 한도를 확인하세요.')
    return value


def default_definition(content=''):
    """기존 메시지 본문을 Embed 기본값으로 삼는 공통 초안을 만든다."""
    return dict(text='',embed=dict(title='',description=content[:4000],color=0x7F77D9,fields=[]),buttons=[],menu=dict(placeholder='선택해주세요',minimum=1,maximum=1,options=[],record=True,description=''))


def valid_url(value,config):
    """안전한 웹 링크 형식만 허용하며 실행·로컬·자격증명 주소를 거부한다."""
    if not value:return ''
    try:
        parsed=urlparse(value)
        if parsed.port is not None and not 1<=parsed.port<=65535:raise ValueError()
    except ValueError:raise ValueError('올바른 웹 주소를 입력해주세요.') from None
    if len(value)>1500 or any(char.isspace() or ord(char)<32 for char in value) or parsed.scheme not in ('http','https') or parsed.scheme not in config['allowed_link_schemes']:
        raise ValueError('링크는 허용된 HTTPS 주소를 입력해주세요.')
    host=parsed.hostname
    if not host or parsed.username or parsed.password or '.' not in host or host.endswith(('.local','.internal')) or host=='localhost':raise ValueError('사용할 수 없는 링크입니다.')
    try:
        if not ipaddress.ip_address(host).is_global:raise ValueError('사용할 수 없는 링크입니다.')
    except ValueError as error:
        if str(error)=='사용할 수 없는 링크입니다.':raise
    host=host.encode('idna').decode('ascii').lower()
    if any(host==blocked or host.endswith('.'+blocked) for blocked in config['blocked_hosts']):raise ValueError('허용되지 않은 링크입니다.')
    return value


def text_values(value):
    """모든 중첩 필드와 응답 문구를 빠짐없이 콘텐츠 검사에 제공한다."""
    if isinstance(value,str):yield value
    elif isinstance(value,dict):
        for item in value.values():yield from text_values(item)
    elif isinstance(value,list):
        for item in value:yield from text_values(item)


def validate(db,value,config,allowed_roles=(),partial=False):
    """길이·권한·콘텐츠·URL을 확인하고 실행 가능한 표현식을 해석하지 않는다."""
    if len(value.get('text',''))>1700:raise ValueError('일반 본문은 1,700자까지 작성할 수 있습니다.')
    combined='\n'.join(text_values(value))
    if emoji_count(combined)>=30 or len(re.findall(r'<@!?[0-9]+>',combined))>=8:raise ValueError('이모지나 멘션이 너무 많이 포함되어 있습니다.')
    for text in text_values(value):
        if re.search(r'(.)\1{49}',text) or re.search(r'\n{20}',text) or emoji_count(text)>=30:raise ValueError('도배로 판단되는 내용은 게시할 수 없습니다.')
        for url in re.findall(r'(?:https?://|javascript:|data:|file:|discord:)\S+',text,re.I):valid_url(url.rstrip(')]}>.,;'),config)
        if re.search(r'@(?:everyone|here)\b',text,re.I):raise ValueError('전체 알림 멘션은 사용할 수 없습니다.')
        if any(int(role) not in allowed_roles for role in re.findall(r'<@&(\d+)>',text)):raise ValueError('멘션할 수 없는 역할이 포함되어 있습니다.')
        if find_violations(db.cursor(),text):raise ValueError('사용할 수 없는 표현이 포함되어 있습니다.')
    source=value.get('embed')
    if source:
        if len(source.get('title',''))>256 or len(source.get('description',''))>4096:raise ValueError('제목은 256자, Embed 본문은 4,096자까지 작성할 수 있습니다.')
        if type(source.get('color')) is not int or not 0<=source['color']<=0xFFFFFF:raise ValueError('강조 색상을 확인해주세요.')
        fields=source.get('fields',[])
        if len(fields)>config['maximum_fields']:raise ValueError('추가 필드는 최대 25개입니다.')
        for field in fields:
            if not 1<=len(field['name'])<=256 or not 1<=len(field['value'])<=1024:raise ValueError('필드 이름·내용의 길이를 확인해주세요.')
        for key in ('image','thumbnail','author_icon','footer_icon'):valid_url(source.get(key,''),config)
        for key,maximum in [('author',180),('footer',1800)]:
            if len(source.get(key,''))>maximum:raise ValueError('작성자 또는 푸터가 너무 깁니다.')
        alias=unicodedata.normalize('NFKC',source.get('author','')).casefold()
        if any(unicodedata.normalize('NFKC',word).casefold() in alias for word in config['reserved_identity_words']):raise ValueError('공식 운영자를 사칭하는 작성자 이름은 사용할 수 없습니다.')
    buttons=value.get('buttons',[]);menu=value.get('menu',{});options=menu.get('options',[])
    if len(buttons)>config['maximum_buttons']:raise ValueError('버튼은 최대 20개입니다.')
    for button in buttons:
        if not 1<=len(button['label'])<=80 or button['action'] not in BUTTON_ACTIONS or button['style'] not in STYLES:raise ValueError('버튼 이름·기능·스타일을 확인해주세요.')
        if len(button.get('response',''))>1500:raise ValueError('안내 문구는 1,500자까지 작성할 수 있습니다.')
        if button['action']=='link':valid_url(button.get('url',''),config)
        if not partial:
            if button['action']=='link' and not button.get('url'):raise ValueError('링크 버튼의 주소를 입력해주세요.')
            if button['action']=='link' and button['style']!='Link':raise ValueError('외부 링크 기능에는 Link 스타일을 선택해주세요.')
            if button['style']=='Link' and button['action']!='link':raise ValueError('Link 스타일은 외부 링크 기능에서만 사용할 수 있습니다.')
            if button['action'] in ('choice','menu') and not options:raise ValueError('이 버튼에서 열 선택 메뉴의 선택지를 먼저 추가해주세요.')
        if button.get('emoji'):discord.PartialEmoji.from_str(button['emoji'])
    if len(options)>config['maximum_options']:raise ValueError('선택지는 최대 25개입니다.')
    if options and (not 0<=menu.get('minimum',1)<=menu.get('maximum',1)<=len(options) or menu.get('maximum',1)<1):raise ValueError('최소·최대 선택 개수를 확인해주세요.')
    if len(menu.get('placeholder',''))>150 or len(menu.get('description',''))>1500:raise ValueError('메뉴 안내가 너무 깁니다.')
    ids=[]
    for option in options:
        if not 1<=len(option['label'])<=100 or len(option.get('description',''))>100 or len(option.get('response',''))>1500:raise ValueError('선택지 이름·설명·응답 길이를 확인해주세요.')
        ids.append(option['id'])
    for component in [*buttons,*options]:
        value_emoji=component.get('emoji','')
        if value_emoji and not re.fullmatch(r'<a?:[A-Za-z0-9_]{2,32}:[0-9]{15,22}>',value_emoji) and not emoji.is_emoji(value_emoji):raise ValueError('이모지 한 개 또는 올바른 사용자 이모지를 입력해주세요.')
    if len(ids)!=len(set(ids)):raise ValueError('중복된 선택지를 사용할 수 없습니다.')
    # 제작자 표기까지 실제 최종 Embed 길이의 여유를 검사한다.
    if source and len(make_embed(value,0,'제작자'))>5800:raise ValueError('Embed 전체 글자 수를 줄여주세요. 필드를 포함해 5,800자까지 작성할 수 있습니다.')
    if not value.get('text') and not source and not buttons and not options:raise ValueError('게시할 내용을 먼저 작성해주세요.')


def make_embed(value,owner,name):
    """실제 제작자 표기를 덮어쓸 수 없는 사용자 전용 Embed를 만든다."""
    source=value.get('embed')
    if not source:return None
    embed=discord.Embed(title=source.get('title') or None,description=source.get('description') or None,color=source.get('color',0x7F77D9))
    for field in source.get('fields',[]):embed.add_field(name=field['name'],value=field['value'],inline=bool(field.get('inline')))
    embed.set_author(name=(source.get('author',name))[:256],**({'icon_url':source['author_icon']} if source.get('author_icon') else {}))
    for key in ('thumbnail','image'):
        if source.get(key):getattr(embed,'set_'+key)(url=source[key])
    embed.set_footer(text=((source.get('footer','')+' · ') if source.get('footer') else ''),
        **({'icon_url':source['footer_icon']} if source.get('footer_icon') else {}))
    if source.get('timestamp'):embed.timestamp=discord.utils.utcnow()
    return embed


class BuilderStore:
    """일반 시민이 직접 시스템 권한이나 임의 보상을 지정할 수 없는 제작 저장소."""

    def __init__(self,db):
        """기존 SQLite와 분리된 메시지 설정 정책을 연결한다."""
        self.db=db;self.config=configuration()

    def rate(self,cursor,user,operation,seconds,now):
        """사용자별 제작·게시·응답 빈도를 영구 기록으로 제한한다."""
        row=cursor.execute('SELECT last_at FROM builder_limits WHERE user_id=? AND operation=?',(user,operation)).fetchone()
        if row and now-row[0]<seconds:raise ValueError(f'{seconds-(now-row[0])}초 후 다시 이용해주세요.')
        cursor.execute('INSERT INTO builder_limits VALUES (?,?,?) ON CONFLICT(user_id,operation) DO UPDATE SET last_at=excluded.last_at',(user,operation,now))

    def row(self,ident):
        """존재하는 작품만 조회한다."""
        row=self.db.execute('SELECT * FROM user_messages WHERE id=?',(ident,)).fetchone()
        if not row:raise ValueError('제작 메시지를 찾을 수 없습니다.')
        return row

    def create(self,user,guild,channel,source,content):
        """원본과 별도의 초안을 저장하고 기존 작품을 임의 덮어쓰지 않는다."""
        now=int(time.time());ident=uuid.uuid4().hex
        with transaction(self.db) as cursor:
            existing=cursor.execute("SELECT * FROM user_messages WHERE owner_id=? AND guild_id=? AND source_message_id=? AND status IN ('DRAFT','PUBLISHED','SENDING','DISABLED')",(user,guild,source)).fetchone()
            if existing:
                if existing['status'] not in ('DRAFT','PUBLISHED'):raise ValueError('게시 처리 중이거나 비활성화된 원본입니다.')
                return existing
            self.rate(cursor,user,'draft',self.config['draft_interval_seconds'],now)
            count=cursor.execute("SELECT count(*) FROM user_messages WHERE owner_id=? AND status='DRAFT'",(user,)).fetchone()[0]
            if count>=self.config['maximum_drafts_per_user']:raise ValueError('진행 중인 제작 화면이 많습니다. 기존 화면을 마치거나 취소해주세요.')
            cursor.execute('''INSERT INTO user_messages(id,owner_id,guild_id,channel_id,source_message_id,definition,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?)''',(ident,user,guild,channel,source,json.dumps(default_definition(content),ensure_ascii=False),now,now))
        return self.row(ident)

    def save(self,ident,user,revision,value):
        """같은 작품을 연 두 화면이 서로의 편집을 덮어쓰지 않게 저장한다."""
        with transaction(self.db) as cursor:
            changed=cursor.execute("UPDATE user_messages SET definition=?,revision=revision+1,updated_at=? WHERE id=? AND owner_id=? AND revision=? AND status IN ('DRAFT','PUBLISHED')",
                (json.dumps(value,ensure_ascii=False),int(time.time()),ident,user,revision)).rowcount
            if not changed:raise ValueError('다른 화면에서 변경되었거나 종료된 제작입니다. 다시 열어주세요.')
        return self.row(ident)

    def answer(self,ident,component,user,value,now):
        """간단한 응답은 공식 선거와 분리된 표에서 시민별 최신 응답만 보관한다."""
        with transaction(self.db) as cursor:
            row=cursor.execute("SELECT * FROM user_messages WHERE id=? AND status='PUBLISHED'",(ident,)).fetchone()
            if not row:raise ValueError('종료되었거나 사용할 수 없는 메시지입니다.')
            self.rate(cursor,user,'response',self.config['response_interval_seconds'],now)
            cursor.execute('INSERT INTO user_message_responses VALUES (?,?,?,?,?) ON CONFLICT(message_key,component,user_id) DO UPDATE SET response=excluded.response,updated_at=excluded.updated_at',
                (ident,component,user,json.dumps(value,ensure_ascii=False),now))

    def disable(self,ident):
        """관리자 제거 요청 이후 기존 컴포넌트가 즉시 동작하지 않게 한다."""
        with transaction(self.db) as cursor:cursor.execute("UPDATE user_messages SET status='DISABLED',revision=revision+1 WHERE id=?",(ident,))

    def forget_deleted(self,message_id):
        """삭제된 게시물의 활성 설정과 응답을 정리하고 최소 소유 이력만 보존한다."""
        with transaction(self.db) as cursor:
            row=cursor.execute('SELECT id FROM user_messages WHERE message_id=?',(message_id,)).fetchone()
            if not row:return
            cursor.execute('DELETE FROM user_message_responses WHERE message_key=?',(row[0],))
            cursor.execute("UPDATE user_messages SET status='DELETED',definition='{}',published=NULL,revision=revision+1 WHERE id=?",(row[0],))
