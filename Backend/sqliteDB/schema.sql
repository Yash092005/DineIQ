PRAGMA foreign_keys = ON;

-- ======================
-- CUSTOMERS
-- ======================
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    name TEXT,
    email TEXT,
    phone TEXT,
    date_of_birth TEXT,
    customer_category TEXT,
    table_number INTEGER,
    created_at TEXT,
    last_login TEXT
);

-- ======================
-- CUSTOMER AUTH (separate for security)
-- ======================
CREATE TABLE IF NOT EXISTS customer_auth (
    customer_id TEXT PRIMARY KEY,
    otp_hash TEXT,
    otp_expires_at TEXT,
    otp_attempts INTEGER DEFAULT 0,
    otp_sent_at INTEGER DEFAULT 0,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

-- ======================
-- MENU
-- ======================
CREATE TABLE IF NOT EXISTS menu (
    item_id TEXT PRIMARY KEY,
    name TEXT,
    category TEXT,
    base_price REAL,
    low_cap_price REAL,
    high_cap_price REAL,
    current_price REAL,
    description TEXT,
    is_active TEXT DEFAULT 'ACTIVE',
    version INTEGER DEFAULT 1
);

-- ======================
-- ORDERS
-- ======================
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    customer_id TEXT,
    order_price REAL,
    created_at TEXT,
    status TEXT,
    table_number INTEGER,
    instructions TEXT,
    payment_method TEXT DEFAULT 'CASH',
    idempotency_key TEXT,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

-- ======================
-- ORDER ITEMS
-- ======================
CREATE TABLE IF NOT EXISTS order_items (
    order_item_id TEXT PRIMARY KEY,
    order_id TEXT,
    item_id TEXT,
    quantity INTEGER,
    price REAL,
    status TEXT DEFAULT 'PENDING',
    special_instructions TEXT,
    FOREIGN KEY (order_id) REFERENCES orders(order_id),
    FOREIGN KEY (item_id) REFERENCES menu(item_id)
);

-- ======================
-- CUSTOMER PREFERENCES
-- ======================
CREATE TABLE IF NOT EXISTS customer_preferences (
    customer_id TEXT PRIMARY KEY,
    dietary_type TEXT,
    preferred_soup TEXT,
    favorite_bun TEXT,
    dessert_preference TEXT,
    updated_at TEXT,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

-- ======================
-- CUSTOMER ACTIVITIES
-- ======================
CREATE TABLE IF NOT EXISTS customer_activities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT,
    activities TEXT,
    insights TEXT,
    created_at TEXT,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

-- ======================
-- CUSTOMER INSIGHTS
-- ======================
CREATE TABLE IF NOT EXISTS customer_insights (
    customer_id TEXT PRIMARY KEY,
    dietary TEXT,
    favorites TEXT,
    aov REAL,
    frequency REAL,
    attitude TEXT,
    customer_score REAL,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

-- ======================
-- REVIEWS
-- ======================
CREATE TABLE IF NOT EXISTS reviews (
    review_id TEXT PRIMARY KEY,
    customer_id TEXT,
    review_datetime TEXT,
    food_quality INTEGER,
    service INTEGER,
    cleanliness INTEGER,
    value_for_money INTEGER,
    overall_experience INTEGER,
    comments TEXT,
    review_type TEXT,
    urgency TEXT,
    assigned_to TEXT,
    actions_needed TEXT,
    internal_comments TEXT,
    status TEXT,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

-- ======================
-- CHATS
-- ======================
CREATE TABLE IF NOT EXISTS chats (
    chat_id TEXT PRIMARY KEY,
    customer_id TEXT,
    chat_datetime TEXT,
    session_text TEXT,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

-- ======================
-- CAMPAIGNS
-- ======================
CREATE TABLE IF NOT EXISTS campaigns (
    campaign_id TEXT PRIMARY KEY,
    text TEXT,
    target_customer_category TEXT,
    start_datetime TEXT,
    end_datetime TEXT,
    message_count INTEGER,
    campaign_type TEXT,
    status TEXT,
    message_template_1 TEXT,
    message_send_timing_1 TEXT,
    message_template_2 TEXT,
    message_send_timing_2 TEXT,
    message_template_3 TEXT,
    message_send_timing_3 TEXT,
    message_template_4 TEXT,
    message_send_timing_4 TEXT,
    message_template_5 TEXT,
    message_send_timing_5 TEXT,
    message_template_6 TEXT,
    message_send_timing_6 TEXT,
    message_template_7 TEXT,
    message_send_timing_7 TEXT,
    message_template_8 TEXT,
    message_send_timing_8 TEXT,
    message_template_9 TEXT,
    message_send_timing_9 TEXT,
    message_template_10 TEXT,
    message_send_timing_10 TEXT
);

-- INDEXES
CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders(customer_id);
CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_idempotency ON orders(idempotency_key);

-- ======================
-- MASTER / ADMIN OVERRIDE USERS
-- ======================
CREATE TABLE IF NOT EXISTS master (
    master_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT UNIQUE,
    phone TEXT UNIQUE,
    role TEXT NOT NULL DEFAULT 'master',
    is_active INTEGER DEFAULT 1,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    last_login TEXT
);

-- ======================
-- MASTER AUTH
-- ======================
CREATE TABLE IF NOT EXISTS master_auth (
    master_id TEXT PRIMARY KEY,
    otp_hash TEXT,
    otp_expires_at TEXT,
    otp_attempts INTEGER DEFAULT 0,
    otp_sent_at INTEGER DEFAULT 0,
    FOREIGN KEY (master_id) REFERENCES master(master_id)
);

-- ======================
-- STAFF / DASHBOARD USERS
-- ======================
CREATE TABLE IF NOT EXISTS staff (
    staff_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT UNIQUE,
    phone TEXT UNIQUE,
    role TEXT NOT NULL DEFAULT 'staff',   -- 'admin', 'manager', 'chef', 'staff'
    is_active INTEGER DEFAULT 1,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    last_login TEXT
);

-- ======================
-- STAFF AUTH
-- ======================
CREATE TABLE IF NOT EXISTS staff_auth (
    staff_id TEXT PRIMARY KEY,
    otp_hash TEXT,
    otp_expires_at TEXT,
    otp_attempts INTEGER DEFAULT 0,
    otp_sent_at INTEGER DEFAULT 0,
    FOREIGN KEY (staff_id) REFERENCES staff(staff_id)
);


-- ✅ TICKETING SYSTEM (Admin Approval Workflow)
-- ------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS menu_tickets (
    ticket_id TEXT PRIMARY KEY,
    ticket_type TEXT NOT NULL, -- 'ADD', 'EDIT', 'DELETE'
    item_id TEXT, -- The ID of the menu item (if EDIT/DELETE)
    
    -- Creator info
    creator_id TEXT,
    creator_name TEXT,
    creator_role TEXT,
    
    -- Staged changes
    proposed_data TEXT, -- JSON string of the new item state
    
    -- Workflow status
    ticket_status TEXT DEFAULT 'PENDING', -- 'PENDING', 'APPROVED', 'REJECTED', 'NEEDS_REWORK', 'CLOSED'
    acknowledged_by_creator INTEGER DEFAULT 0, -- 0=No, 1=Yes
    
    -- Admin info
    admin_id TEXT,
    admin_name TEXT,
    admin_role TEXT,
    admin_action TEXT, -- 'APPROVE', 'REJECT', 'REWORK'
    admin_notes TEXT,
    
    -- Scheduling
    publish_schedule TEXT DEFAULT 'IMMEDIATE', -- 'IMMEDIATE', 'MIDNIGHT'
    
    -- Timestamps
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    actioned_at TEXT
);

-- ======================
-- PERSISTENT GOOGLE SHEETS SYNC OUTBOX
-- ======================
CREATE TABLE IF NOT EXISTS sync_outbox (
    outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name TEXT NOT NULL,
    sheet_name TEXT NOT NULL,
    action TEXT NOT NULL,
    record_id TEXT DEFAULT '',
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at INTEGER NOT NULL DEFAULT 0,
    worker_id TEXT DEFAULT '',
    lease_expires_at INTEGER NOT NULL DEFAULT 0,
    ambiguous_outcome INTEGER NOT NULL DEFAULT 0,
    last_error TEXT DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sync_outbox_claim
    ON sync_outbox(status, next_retry_at, sheet_name, outbox_id);

CREATE INDEX IF NOT EXISTS idx_sync_outbox_lease
    ON sync_outbox(status, lease_expires_at);