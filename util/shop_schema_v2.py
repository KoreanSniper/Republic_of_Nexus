"""간소화 상점의 상태·상품·정산 스냅샷을 보존형으로 확장한다."""

from util.db_utils import add_column


def evolve_shops(cursor):
    """기존 식별자와 금액을 유지하며 새 화면·정책에 필요한 열만 더한다."""
    for name,kind in {'image_url':'TEXT','business_state':"TEXT NOT NULL DEFAULT 'open'",
            'updated_at':'INTEGER','legacy_company_id':'INTEGER','suspension_reason':'TEXT','prior_business_state':'TEXT'}.items():
        add_column(cursor,'shops',name,kind)
    cursor.execute('UPDATE shops SET updated_at=created_at WHERE updated_at IS NULL')
    for name,kind in {'emoji':"TEXT NOT NULL DEFAULT '📦'",'deleted_at':'INTEGER','version':'INTEGER NOT NULL DEFAULT 1',
            'admin_restricted':'INTEGER NOT NULL DEFAULT 0','restriction_reason':'TEXT','prior_is_active':'INTEGER'}.items():
        add_column(cursor,'products',name,kind)
    for name,kind in {'supply_price':'INTEGER CHECK(supply_price>=0)','consumable':'INTEGER NOT NULL DEFAULT 0',
            'is_active':'INTEGER NOT NULL DEFAULT 1','emoji':"TEXT NOT NULL DEFAULT '📦'",'managed_in_db':'INTEGER NOT NULL DEFAULT 0'}.items():
        add_column(cursor,'goods_catalog',name,kind)
    for name,kind in {'product_name':'TEXT','department':'INTEGER','net_income':'INTEGER','seller_account':'TEXT'}.items():
        add_column(cursor,'purchases',name,kind)
    cursor.execute('''UPDATE purchases SET product_name=(SELECT name FROM products WHERE id=purchases.product_id),
        department=(SELECT department FROM products WHERE id=purchases.product_id),net_income=total_price-tax
        WHERE product_name IS NULL''')
    for name,kind in {'expires_at':'INTEGER','cancelled_at':'INTEGER'}.items():
        add_column(cursor,'shop_offers',name,kind)
    cursor.execute('UPDATE shop_offers SET expires_at=created_at+600 WHERE expires_at IS NULL')
    cursor.execute('''CREATE TABLE IF NOT EXISTS shop_stock_movements(
        id INTEGER PRIMARY KEY AUTOINCREMENT,shop_id INTEGER NOT NULL REFERENCES shops(id),product_id INTEGER REFERENCES products(id),
        catalog_id TEXT NOT NULL REFERENCES goods_catalog(id),quantity INTEGER NOT NULL,cost INTEGER NOT NULL DEFAULT 0,
        kind TEXT NOT NULL,actor_id INTEGER NOT NULL,department INTEGER NOT NULL,created_at INTEGER NOT NULL,
        request_key TEXT NOT NULL UNIQUE)''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS shop_inventory_transfers(
        id INTEGER PRIMARY KEY AUTOINCREMENT,sender_id INTEGER NOT NULL,recipient_id INTEGER NOT NULL,
        catalog_id TEXT NOT NULL REFERENCES goods_catalog(id),quantity INTEGER NOT NULL CHECK(quantity>0),
        department INTEGER NOT NULL,created_at INTEGER NOT NULL,request_key TEXT NOT NULL UNIQUE)''')
    cursor.execute('CREATE INDEX IF NOT EXISTS shop_owner_active ON shops(owner_id,status,business_state)')
    cursor.execute('CREATE INDEX IF NOT EXISTS shop_sales_period ON purchases(shop_id,purchased_at)')
    cursor.execute('''CREATE TABLE IF NOT EXISTS shop_expenses(
        id INTEGER PRIMARY KEY AUTOINCREMENT,shop_id INTEGER NOT NULL REFERENCES shops(id),actor_id INTEGER NOT NULL,
        kind TEXT NOT NULL,amount INTEGER NOT NULL CHECK(amount>=0),created_at INTEGER NOT NULL,request_key TEXT NOT NULL UNIQUE)''')
    cursor.execute('''INSERT OR IGNORE INTO shop_expenses(shop_id,actor_id,kind,amount,created_at,request_key)
        SELECT s.id,s.owner_id,'registration',t.amount,t.created_at,t.request_key FROM shops s JOIN transactions t ON t.request_key=s.request_key
        WHERE t.transaction_type='shop_registration' ''')
    for name,kind in {'payload':"TEXT NOT NULL DEFAULT '{}'",'notice_sent_at':'INTEGER','notice_error':'TEXT',
            'notice_next_attempt':'INTEGER NOT NULL DEFAULT 0','notice_eligible':'INTEGER NOT NULL DEFAULT 0'}.items():
        add_column(cursor,'shop_events',name,kind)
    old=cursor.execute("SELECT type FROM sqlite_master WHERE name='shop_products'").fetchone()
    if old and old[0]=='index':
        cursor.execute('DROP INDEX shop_products')
    cursor.execute('''CREATE VIEW IF NOT EXISTS shop_products AS SELECT id product_id,shop_id,goods_id catalog_id,
        name,description,emoji,price,quantity stock,is_active,created_at,deleted_at FROM products WHERE shop_id IS NOT NULL''')
    cursor.execute('''CREATE VIEW IF NOT EXISTS product_catalog AS SELECT id catalog_id,name,category,supply_price,consumable,is_active FROM goods_catalog''')
    cursor.execute('''CREATE VIEW IF NOT EXISTS shop_transactions AS SELECT id transaction_id,shop_id,product_id,
        product_name,buyer_id,seller_id,department region_id,quantity,unit_price,total_price,tax,net_income,purchased_at created_at
        FROM purchases WHERE shop_id IS NOT NULL''')
    cursor.execute('DROP VIEW IF EXISTS shop_activity_logs')
    cursor.execute('''CREATE VIEW shop_activity_logs AS SELECT id log_id,shop_id,actor_id,event action,
        json_object('description',detail,'payload',CASE WHEN json_valid(payload) THEN json(payload) ELSE json_object('raw',payload) END) details,created_at FROM shop_events''')
