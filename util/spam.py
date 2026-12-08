"""서버 전체 사용자별 도배 감지와 24시간 단계·메시지 묶음 중복 방지를 제공한다."""

import hashlib
import json
import re
import unicodedata
from difflib import SequenceMatcher

import emoji

from util.db_utils import add_column, insert_data
from util.local_news import resolve_department
from util.moderation import transaction

EXEMPT_CHANNEL_ID = 1578622657790877786
CUSTOM_EMOJI = re.compile(r"<a?:[A-Za-z0-9_]+:[0-9]+>")


def migrate_spam(db):
    """기존 제재 원장에 도배 메타데이터와 짧은 감지 창만 추가한다."""
    with transaction(db) as cursor:
        add_column(cursor, "moderation_actions", "spam_reasons", "TEXT")
        add_column(cursor, "moderation_actions", "spam_count", "INTEGER")
        cursor.execute("""CREATE TABLE IF NOT EXISTS spam_messages (
            message_id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,sent_at REAL NOT NULL,activity_at REAL NOT NULL,
            normalized TEXT NOT NULL,mentions INTEGER NOT NULL,attachments INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,consumed INTEGER NOT NULL DEFAULT 0)""")
        cursor.execute("CREATE INDEX IF NOT EXISTS spam_user_window ON spam_messages(guild_id,user_id,activity_at)")
        cursor.execute("""CREATE TABLE IF NOT EXISTS spam_incidents (
            action_id INTEGER PRIMARY KEY REFERENCES moderation_actions(id), evidence TEXT NOT NULL)""")
        cursor.execute("""CREATE TABLE IF NOT EXISTS message_cleanup_requests (
            request_id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,
            actor_id INTEGER NOT NULL,requested INTEGER NOT NULL,status TEXT NOT NULL,
            deleted INTEGER,created_at INTEGER NOT NULL)""")


def normalized_message(content):
    """공백과 대소문자·호환 문자의 차이를 제거해 메시지를 비교한다."""
    return "".join(unicodedata.normalize("NFKC", content).casefold().split())


def emoji_count(content):
    """커스텀 이모지와 국기·가족·피부색을 포함한 유니코드 이모지 묶음을 센다."""
    return len(CUSTOM_EMOJI.findall(content)) + len(emoji.emoji_list(CUSTOM_EMOJI.sub("", content)))


def observe_message(db, message, stamp, delete_only_channel_id=None):
    """같은 메시지 수정은 한 행만 갱신하고 중복 이벤트는 다시 집계하지 않는다."""
    content = message.content or ""
    attachments = len(message.attachments)
    fingerprint = hashlib.sha256(json.dumps([content, [item.id for item in message.attachments]], ensure_ascii=False).encode()).hexdigest()
    with transaction(db) as cursor:
        cursor.execute("DELETE FROM spam_messages WHERE activity_at<?", (stamp-20,))
        previous = cursor.execute("SELECT * FROM spam_messages WHERE message_id=?", (message.id,)).fetchone()
        if previous and previous["fingerprint"] == fingerprint:
            return None
        cursor.execute("""INSERT INTO spam_messages(message_id,guild_id,user_id,channel_id,sent_at,activity_at,normalized,mentions,attachments,fingerprint)
            VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(message_id) DO UPDATE SET
            activity_at=excluded.activity_at,normalized=excluded.normalized,mentions=excluded.mentions,
            attachments=excluded.attachments,fingerprint=excluded.fingerprint""",
            (message.id,message.guild.id,message.author.id,message.channel.id,stamp,stamp,
             normalized_message(content),len(re.findall(r"<@!?[0-9]+>",content)),attachments,fingerprint))
        scope, parameters = "", [message.guild.id,message.author.id,stamp-20]
        if delete_only_channel_id is not None:
            scope = " AND channel_id=?" if message.channel.id == delete_only_channel_id else " AND channel_id!=?"
            parameters.append(delete_only_channel_id)
        rows = cursor.execute("SELECT * FROM spam_messages WHERE guild_id=? AND user_id=? AND consumed=0 AND activity_at>=?" + scope + " ORDER BY sent_at,message_id",
                              parameters).fetchall()
    return [dict(row) for row in rows]


def detect_spam(rows, message_id, content, stamp):
    """아홉 조건의 사유와 관련 메시지 합집합을 반환해 한 번의 집행으로 합친다."""
    current = next((row for row in rows if row["message_id"] == message_id), None)
    if current is None:
        return None
    reasons, evidence = [], {}
    def matched(reason, matches):
        """동시에 충족한 조건을 모으되 같은 메시지는 한 번만 정리한다."""
        reasons.append(reason)
        evidence.update({row["message_id"]: row for row in matches})
    consecutive = [row for row in rows if row["sent_at"] >= stamp-5]
    if len(consecutive) >= 7:
        matched("연속 메시지 · 5초 이내 7개 이상", consecutive)
    recent = [row for row in rows if row["activity_at"] >= stamp-15]
    normalized = current["normalized"]
    repeated = [row for row in recent if normalized and row["normalized"] == normalized]
    if len(repeated) >= 4:
        matched("반복 메시지 · 15초 이내 동일 메시지 4회 이상", repeated)
    similar = []
    if normalized:
        for row in recent:
            other = row["normalized"]
            matcher = SequenceMatcher(None, normalized, other, autojunk=False)
            if normalized == other or (matcher.real_quick_ratio() >= 0.85 and matcher.quick_ratio() >= 0.85 and matcher.ratio() >= 0.85):
                similar.append(row)
    if len(similar) >= 5:
        matched("유사 메시지 · 15초 이내 유사도 85% 이상 5회", similar)
    if re.search(r"(.)\1{49,}", unicodedata.normalize("NFKC", content).casefold(), re.DOTALL):
        matched("문자 도배 · 동일 문자 50개 이상 연속", [current])
    if emoji_count(content) >= 30:
        matched("이모지 도배 · 한 메시지에 30개 이상", [current])
    recent_ten = [row for row in rows if row["activity_at"] >= stamp-10]
    if sum(row["mentions"] for row in recent_ten) >= 8:
        matched("멘션 도배 · 10초 이내 사용자 멘션 8회 이상", [row for row in recent_ten if row["mentions"]])
    roaming = [row for row in rows if normalized and row["normalized"] == normalized]
    if len({row["channel_id"] for row in roaming}) >= 3:
        matched("채널 순회 도배 · 20초 이내 3개 이상 채널에 동일 메시지", roaming)
    if sum(row["attachments"] for row in recent_ten) >= 8:
        matched("첨부파일 도배 · 10초 이내 첨부파일 8개 이상", [row for row in recent_ten if row["attachments"]])
    if re.search(r"\n{20,}", content.replace("\r\n", "\n")):
        matched("줄바꿈 도배 · 연속 줄바꿈 20회 이상", [current])
    return {"reasons": reasons, "evidence": list(evidence.values())} if reasons else None


def claim_spam(db, message, detection, stamp, delete_only=False):
    """관련 메시지를 한 사건으로 소비하고 24시간 단계와 제재 예약을 함께 저장한다."""
    with transaction(db) as cursor:
        if cursor.execute("SELECT 1 FROM moderation_actions WHERE message_id=?", (message.id,)).fetchone():
            return None
        count = 0 if delete_only else cursor.execute("SELECT COUNT(*) FROM moderation_actions WHERE guild_id=? AND user_id=? AND source='spam' AND created_at>? AND is_false_positive=0",
                               (message.guild.id,message.author.id,stamp-86400)).fetchone()[0]+1
        seconds = 0 if delete_only else {1:0,2:60,3:300,4:1800}.get(count,3600)
        kind = "delete_only" if delete_only else "timeout" if seconds else "warn"
        reason = ("도배 감지 · 삭제 전용 채널 · " if delete_only else f"도배 감지 · 24시간 {count}회 · ") + "; ".join(detection["reasons"])
        if count >= 5:
            reason += " · 관리자 검토 필요"
        action_id = insert_data(cursor,"moderation_actions",{
            "message_id":message.id,"guild_id":message.guild.id,"channel_id":message.channel.id,
            "user_id":message.author.id,"source":"spam_delete_only" if delete_only else "spam","rule_ids":"[]","matched_words":"[]",
            "punishment_type":kind,"reason":reason,"timeout_seconds":seconds,
            "spam_reasons":json.dumps(detection["reasons"],ensure_ascii=False),"spam_count":count,"created_at":int(stamp),
            "department_id":resolve_department(cursor,message.author.id,[role.id for role in getattr(message.author,"roles",())])})
        for item in detection["evidence"]:
            cursor.execute("UPDATE spam_messages SET consumed=1 WHERE message_id=?", (item["message_id"],))
            if cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='election_ad_exclusions'").fetchone():
                cursor.execute('INSERT OR IGNORE INTO election_ad_exclusions(message_id) VALUES (?)',(item['message_id'],))
        cursor.execute("INSERT INTO spam_incidents VALUES (?,?)", (action_id,json.dumps(
            [{"message_id":item["message_id"],"channel_id":item["channel_id"]} for item in detection["evidence"]])))
    return action_id, {"kind":kind,"seconds":seconds,"delete":True,"delete_only":delete_only,
        "review_rule_ids":[],"errors":[],"deferred_fine":False,"review_required":count>=5,
        "reason":reason,"delete_targets":detection["evidence"]}
