"""상점과 시민 상품을 기존 판매·구매 원장에 보존형으로 연결한다."""

from util.db_utils import add_column


def migrate_shops(cursor):
    """상점 전용 현금계좌 없이 운영 주체와 기존 상품 원장을 확장한다."""
    from pathlib import Path
    import json
    from util.shop_catalog import register_goods
    tables={r['name'] for r in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'company_goods' in tables and 'goods_catalog' not in tables:
        cursor.execute('ALTER TABLE company_goods RENAME TO goods_catalog')
    cursor.execute('CREATE TABLE IF NOT EXISTS goods_catalog(id TEXT PRIMARY KEY,name TEXT NOT NULL UNIQUE,category TEXT NOT NULL)')
    config=json.loads((Path(__file__).resolve().parents[1]/'config/shops.json').read_text(encoding='utf-8'))
    register_goods(cursor,config.get('goods',[]))
    cursor.execute("CREATE TABLE IF NOT EXISTS mailbox_messages(id INTEGER PRIMARY KEY AUTOINCREMENT,recipient_id INTEGER NOT NULL,kind TEXT NOT NULL,payload TEXT NOT NULL DEFAULT '{}',offer_id INTEGER,created_at INTEGER NOT NULL,dm_message_id INTEGER,dm_attempt_at INTEGER,dm_error TEXT)")
    cursor.execute('''CREATE TABLE IF NOT EXISTS products(
        id INTEGER PRIMARY KEY AUTOINCREMENT,seller_id INTEGER NOT NULL REFERENCES citizens(user_id),
        company_id INTEGER REFERENCES companies(id),department INTEGER NOT NULL REFERENCES departments(id),
        name TEXT NOT NULL,description TEXT,price INTEGER NOT NULL CHECK(price>0),
        quantity INTEGER NOT NULL DEFAULT 1 CHECK(quantity>=0),created_at INTEGER NOT NULL,is_active INTEGER NOT NULL DEFAULT 1)''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS purchases(
        id INTEGER PRIMARY KEY AUTOINCREMENT,product_id INTEGER NOT NULL REFERENCES products(id),
        buyer_id INTEGER NOT NULL REFERENCES citizens(user_id),seller_id INTEGER NOT NULL REFERENCES citizens(user_id),
        quantity INTEGER NOT NULL CHECK(quantity>0),unit_price INTEGER NOT NULL,total_price INTEGER NOT NULL,
        tax INTEGER NOT NULL DEFAULT 0,purchased_at INTEGER NOT NULL)''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS shops(
        id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,name_key TEXT NOT NULL UNIQUE,
        owner_id INTEGER NOT NULL REFERENCES citizens(user_id),company_id INTEGER REFERENCES companies(id),
        department INTEGER NOT NULL REFERENCES departments(id),description TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','closed')),
        created_at INTEGER NOT NULL,closed_at INTEGER,request_key TEXT NOT NULL UNIQUE)''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS citizen_inventory(
        user_id INTEGER NOT NULL REFERENCES citizens(user_id),product_id TEXT NOT NULL REFERENCES goods_catalog(id),
        department INTEGER NOT NULL REFERENCES departments(id),quantity INTEGER NOT NULL CHECK(quantity>=0),
        PRIMARY KEY(user_id,product_id,department))''')
    add_column(cursor, 'products', 'shop_id', 'INTEGER REFERENCES shops(id)')
    add_column(cursor, 'products', 'goods_id', 'TEXT REFERENCES goods_catalog(id)')
    add_column(cursor, 'purchases', 'shop_id', 'INTEGER REFERENCES shops(id)')
    add_column(cursor, 'purchases', 'seller_company', 'INTEGER REFERENCES companies(id)')
    add_column(cursor, 'purchases', 'request_key', 'TEXT')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS shop_purchase_once ON purchases(request_key) WHERE request_key IS NOT NULL')
    cursor.execute('''CREATE TABLE IF NOT EXISTS shop_offers(
        id INTEGER PRIMARY KEY AUTOINCREMENT,shop_id INTEGER NOT NULL REFERENCES shops(id),
        sender_id INTEGER NOT NULL,recipient_id INTEGER NOT NULL,expected_owner INTEGER NOT NULL,
        expected_company INTEGER,status TEXT NOT NULL DEFAULT 'pending',created_at INTEGER NOT NULL,
        resolved_at INTEGER,request_key TEXT NOT NULL UNIQUE)''')
    add_column(cursor, 'mailbox_messages', 'shop_offer_id', 'INTEGER REFERENCES shop_offers(id)')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS shop_mail_once ON mailbox_messages(shop_offer_id) WHERE shop_offer_id IS NOT NULL')
    cursor.execute('CREATE INDEX IF NOT EXISTS shop_products_lookup ON products(shop_id,is_active,id)')
    cursor.execute('''CREATE TABLE IF NOT EXISTS goods_consumption(
        id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL REFERENCES citizens(user_id),
        product_id TEXT NOT NULL REFERENCES goods_catalog(id),department INTEGER NOT NULL REFERENCES departments(id),
        quantity INTEGER NOT NULL CHECK(quantity>0),created_at INTEGER NOT NULL,request_key TEXT NOT NULL UNIQUE)''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS shop_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT,shop_id INTEGER REFERENCES shops(id),actor_id INTEGER NOT NULL,
        event TEXT NOT NULL,detail TEXT NOT NULL,created_at INTEGER NOT NULL,delivered_at INTEGER,error TEXT,
        next_attempt INTEGER NOT NULL DEFAULT 0,legacy_event_id INTEGER UNIQUE)''')
    if 'company_events' in tables:
        cursor.execute("""INSERT OR IGNORE INTO shop_events(shop_id,actor_id,event,detail,created_at,delivered_at,error,next_attempt,legacy_event_id)
            SELECT NULL,actor_id,event,detail,created_at,delivered_at,error,next_attempt,id FROM company_events WHERE event LIKE '상점%'""")
    from util.shop_schema_v2 import evolve_shops
    evolve_shops(cursor)
    from util.shop_catalog import sync_catalog_metadata
    sync_catalog_metadata(cursor,config.get('goods',[]))
