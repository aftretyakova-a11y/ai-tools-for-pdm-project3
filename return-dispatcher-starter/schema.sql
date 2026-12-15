CREATE TABLE IF NOT EXISTS orders (
    order_number TEXT NOT NULL PRIMARY KEY,
    source_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS return_history (
    record_id TEXT NOT NULL PRIMARY KEY,
    order_number TEXT NOT NULL,
    source_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS return_history_order
    ON return_history (order_number);

CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT NOT NULL PRIMARY KEY,
    order_number TEXT,
    opened_at TEXT NOT NULL,
    source_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN (
        'OPEN', 'AWAITING_MANAGER', 'AWAITING_INFORMATION',
        'AWAITING_MANUAL_REVIEW', 'DECIDED'
    )),
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0)
);

CREATE TABLE IF NOT EXISTS analyses (
    case_id TEXT NOT NULL REFERENCES cases (case_id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version > 0),
    route TEXT NOT NULL CHECK (route IN (
        'RECOMMEND_APPROVE', 'RECOMMEND_DENY', 'NEED_MORE_INFORMATION',
        'MANUAL_REVIEW', 'DUPLICATE_OR_PROCESSED'
    )),
    evidence_json TEXT NOT NULL,
    client_draft TEXT NOT NULL,
    manager_draft TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (case_id, version)
);

CREATE TABLE IF NOT EXISTS replies (
    reply_id INTEGER PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases (case_id) ON DELETE CASCADE,
    author_role TEXT NOT NULL CHECK (author_role IN ('client', 'manager')),
    text TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS decisions (
    case_id TEXT NOT NULL PRIMARY KEY,
    analysis_version INTEGER NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('APPROVE', 'DENY', 'LINK')),
    manager_id TEXT NOT NULL,
    note TEXT,
    authorization_reference TEXT UNIQUE,
    policy_version TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK ((outcome = 'APPROVE') = (authorization_reference IS NOT NULL)),
    FOREIGN KEY (case_id, analysis_version) REFERENCES analyses (case_id, version) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS decision_items (
    case_id TEXT NOT NULL REFERENCES decisions (case_id) ON DELETE CASCADE,
    order_number TEXT NOT NULL,
    line_id TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    authorized INTEGER NOT NULL CHECK (authorized IN (0, 1)),
    PRIMARY KEY (case_id, line_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS unique_authorized_return
    ON decision_items (order_number, line_id, reason_code)
    WHERE authorized = 1;

CREATE TABLE IF NOT EXISTS audit_events (
    event_id INTEGER PRIMARY KEY,
    event TEXT NOT NULL CHECK (event IN (
        'IMPORT', 'RESET', 'MANUAL_REVIEW_STARTED', 'ANALYSIS_SAVED', 'REPLY_ADDED', 'DECISION_CONFIRMED'
    )),
    case_id TEXT,
    version INTEGER,
    from_status TEXT,
    to_status TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
