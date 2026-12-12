"""확정된 기존 활동과 같은 거래 안에서 수집 콘텐츠 이벤트를 기록한다."""

import json

# 사용자 설정 SQL을 받지 않는 고정 어댑터다. 투표 선택은 절대 수집하지 않는다.
SOURCES=(
    ('citizens','citizenship','NEW.user_id',"'citizen:'||NEW.user_id",'NEW.joined_at',"'{}'",'NEW.is_active=1'),
    ('travel_history','travel','NEW.user_id',"'travel:'||NEW.id",'NEW.completed_at',"json_object('region',NEW.destination,'origin',NEW.departure,'origin_at',NEW.started_at)","NEW.status='completed' AND NEW.departure<>NEW.destination"),
    ('attendance_records','attendance','NEW.user_id',"'attendance:'||NEW.user_id||':'||NEW.day",'NEW.day',"'{}'",'1'),
    ('market_trades','stock.buy','NEW.user_id',"'stock:'||NEW.id",'NEW.created_at',"json_object('symbol',NEW.symbol)","NEW.side='buy'"),
    ('state_shop_orders','shop','NEW.user_id',"'shop:'||NEW.id",'NEW.settled_at',"json_object('region',json_extract(NEW.snapshot,'$.region'),'role',NEW.role_id)","NEW.status='delivered'"),
    ('nexus_president_votes','vote','NEW.voter_id',"'vote:'||NEW.election_id||':'||NEW.voter_id",'NEW.confirmed_at',"'{}'",'1'),
    ('nexus_game_revolution_members','revolution','NEW.user_id',"'revolution:'||NEW.revolution_id||':'||NEW.user_id",'NEW.joined_at',"'{}'",'1'),
    ('transactions','economy.in','NEW.receiver_id',"'economy-in:'||NEW.id",'COALESCE(NEW.effective_at,NEW.created_at)',"json_object('amount',NEW.amount,'kind',NEW.transaction_type)",'NEW.receiver_id IS NOT NULL AND NEW.amount>0'),
    ('transactions','economy.out','NEW.sender_id',"'economy-out:'||NEW.id",'COALESCE(NEW.effective_at,NEW.created_at)',"json_object('amount',NEW.amount,'kind',NEW.transaction_type)",'NEW.sender_id IS NOT NULL AND NEW.amount>0'),
)


def install_sources(db):
    """존재하는 원본 표에만 커밋·롤백이 연동되는 확정 활동 트리거를 설치한다."""
    with db:
        for table,action,user,key,stamp,details,condition in SOURCES:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():continue
            for event in ('INSERT','UPDATE'):
                name='content_'+table+'_'+action.replace('.','_')+'_'+event.lower()
                db.execute(f'''CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON {table} WHEN {condition}
                    BEGIN INSERT OR IGNORE INTO content_events(event_key,user_id,action,occurred_at,details)
                    VALUES ({key},{user},'{action}',COALESCE({stamp},CAST(strftime('%s','now') AS INTEGER)),{details}); END''')


def backfill_batch(cursor,limit):
    """과거 원본 행을 제한된 묶음으로 읽으며 확인 불가능한 이력은 만들지 않는다."""
    for table,action,user,key,stamp,details,condition in SOURCES:
        if not cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():continue
        source=table+':'+action
        cursor.execute('INSERT OR IGNORE INTO content_backfill(source) VALUES (?)',(source,))
        state=cursor.execute('SELECT * FROM content_backfill WHERE source=?',(source,)).fetchone()
        if state['done']:continue
        rows=cursor.execute(f'SELECT rowid FROM {table} WHERE rowid>? ORDER BY rowid LIMIT ?',(state['last_row'],limit)).fetchall()
        for row in rows:
            sql=f'''INSERT OR IGNORE INTO content_events(event_key,user_id,action,occurred_at,details,historical)
                SELECT {key},{user},'{action}',COALESCE({stamp},0),{details},1 FROM {table} NEW
                WHERE NEW.rowid=? AND ({condition})'''
            cursor.execute(sql,(row[0],))
        cursor.execute('UPDATE content_backfill SET last_row=?,done=? WHERE source=?',
            (rows[-1][0] if rows else state['last_row'],int(len(rows)<limit),source))
        return


def emit(cursor,key,user,action,stamp,details=None):
    """새 연동 기능이 사용할 멱등 활동 이벤트를 호출자 거래에 추가한다."""
    cursor.execute('INSERT OR IGNORE INTO content_events(event_key,user_id,action,occurred_at,details) VALUES (?,?,?,?,?)',
        (key,user,action,stamp,json.dumps(details or {},ensure_ascii=False)))
