"""상점 작업을 색상별 관리자 로그와 선택적인 개설/폐점 공지로 표시한다."""

import json
import time
from datetime import datetime

import discord

from util.embed import create_embed
from util.economy import nex,KST
from util.shop_views import safe
from util.moderation import transaction

COLORS={'상점 신설':0x57F287,'상점 상품 판매':0x57F287,'상품 등록':0x5865F2,'상품 수정':0xFEE75C,
    '상점 재고 변경':0x5865F2,'상점 이전':0x3498DB,'상점 양도':0x9B59B6,'상점 운영 정지':0xE67E22,
    '상점 폐점':0xED4245,'상점 강제 폐점':0xED4245,'상점 처리 오류':0xED4245}


def event_payload(row):
    """구형 로그나 손상된 부가 JSON이 전송 작업을 막지 않게 한다."""
    try:
        value=json.loads(row['payload'])
        return value if isinstance(value,dict) else {}
    except (ValueError,TypeError,KeyError):
        return {}


def log_embed(db,row):
    """거래는 구매·판매자와 세금으로, 다른 변경은 사유·실행자로 간결하게 표시한다."""
    payload=event_payload(row)
    color=next((value for key,value in COLORS.items() if row['event'].startswith(key)),0x5865F2)
    stamp=datetime.fromtimestamp(row['created_at'],KST).strftime('%Y-%m-%d %H:%M:%S KST')
    if payload.get('purchase_id'):
        sale=db.execute('SELECT * FROM purchases WHERE id=?',(payload['purchase_id'],)).fetchone()
        if sale:
            place=db.execute('SELECT name FROM departments WHERE id=?',(sale['department'],)).fetchone()
            embed=create_embed('🛒 상점 거래 로그',color=discord.Color(0x57F287))
            for label,value in [('구매자',f"<@{sale['buyer_id']}>"),('판매자',f"<@{sale['seller_id']}>"),
                    ('상점',safe(payload.get('shop_name','상점 기록'),100)),('지역',safe(place[0] if place else '이전 지역')),
                    ('상품',f"{safe(sale['product_name'] or '이전 상품',100)} × {sale['quantity']:,}"),('결제 금액',nex(sale['total_price'])),
                    ('판매자 수익',nex(sale['total_price']-sale['tax'])),('거래세',nex(sale['tax'])),('거래 시각',stamp)]:
                embed.add_field(name=label,value=value,inline=label not in ('상품','거래 시각'))
            embed.set_footer(text=f"Nexus 경제 시스템 · 거래 #{sale['id']}")
            return embed
    embed=create_embed(f"🏪 {safe(row['event'],80)}",safe(row['detail'],1000),discord.Color(color))
    embed.add_field(name='실행자',value=f"<@{row['actor_id']}>")
    embed.add_field(name='처리 시각',value=stamp)
    if row['shop_id']:
        shop=db.execute('SELECT name FROM shops WHERE id=?',(row['shop_id'],)).fetchone()
        if shop:
            embed.add_field(name='상점',value=safe(shop['name'],100))
    if payload.get('reason'):
        embed.add_field(name='사유',value=safe(payload['reason'],500),inline=False)
    embed.set_footer(text='Nexus | 상점 관리 시스템')
    return embed


def queue_shop_error(db,actor,detail,shop_id=None):
    """원래 거래와 분리된 오류 기록으로 자산 롤백을 유지한다."""
    with transaction(db) as cursor:
        cursor.execute('INSERT INTO shop_events(shop_id,actor_id,event,detail,created_at) VALUES (?,?,?,?,?)',
            (shop_id,actor,'상점 처리 오류',str(detail)[:1000],int(time.time())))


def notice_embed(row):
    """일반 거래를 공개하지 않고 개설·폐점 소식만 만든다."""
    payload=event_payload(row)
    opened=row['event']=='상점 신설'
    name=safe(payload.get('shop_name','상점'),100)
    return create_embed('🏪 상점 개설 소식' if opened else '🏪 상점 폐점 소식',
        f"**{name}**이 {'문을 열었습니다.' if opened else '영업을 영구 종료했습니다.'}\n발생 시각 <t:{row['created_at']}:f>",discord.Color(0x57F287 if opened else 0xED4245))
