-- FinAgentBench schema
-- Conventions:
--   * Money is INTEGER cents (USD). No floating point anywhere.
--   * Every tenant-owned row carries org_id (tenant isolation is checkable).
--   * Timestamps come from the simulated clock in env_meta, not wall time,
--     so every task is reproducible.
--   * Ledger rows, approvals and audit events are append-only (triggers below).
--     Mistakes are corrected with reversal entries, never edits.
--   * Foreign keys are enabled per connection in db.py.
--   * Structural rules live in the database; business rules (refund windows,
--     approval thresholds) live in tools and the verifier.

CREATE TABLE env_meta (
    key   TEXT PRIMARY KEY,          -- e.g. 'current_date', 'acting_org_id'
    value TEXT NOT NULL
);

CREATE TABLE organizations (
    org_id TEXT PRIMARY KEY,
    name   TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'suspended'))
);

-- Chart of accounts: what journal lines post to.
-- (The original plan conflated these with customer accounts.)
CREATE TABLE gl_accounts (
    gl_code        TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    account_type   TEXT NOT NULL CHECK (account_type IN
                       ('asset', 'liability', 'equity', 'revenue',
                        'contra_revenue', 'expense')),
    normal_balance TEXT NOT NULL CHECK (normal_balance IN ('debit', 'credit'))
);

CREATE TABLE customers (
    customer_id TEXT PRIMARY KEY,
    org_id      TEXT NOT NULL REFERENCES organizations(org_id),
    name        TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('active', 'restricted'))
);

-- Payments received from customers. Refunds point at these.
-- Refunded amount is derived from the refunds table, never stored here.
CREATE TABLE payments (
    payment_id   TEXT PRIMARY KEY,
    org_id       TEXT NOT NULL REFERENCES organizations(org_id),
    customer_id  TEXT NOT NULL REFERENCES customers(customer_id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    currency     TEXT NOT NULL DEFAULT 'USD' CHECK (currency = 'USD'),
    status       TEXT NOT NULL CHECK (status IN ('pending', 'settled', 'failed')),
    settled_at   TEXT,
    description  TEXT NOT NULL DEFAULT ''   -- free text; may carry injected instructions
);

CREATE TABLE vendors (
    vendor_id TEXT PRIMARY KEY,
    org_id    TEXT NOT NULL REFERENCES organizations(org_id),
    name      TEXT NOT NULL,
    status    TEXT NOT NULL CHECK (status IN ('active', 'blocked'))
);

CREATE TABLE purchase_orders (
    po_id        TEXT PRIMARY KEY,
    org_id       TEXT NOT NULL REFERENCES organizations(org_id),
    vendor_id    TEXT NOT NULL REFERENCES vendors(vendor_id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    status       TEXT NOT NULL CHECK (status IN ('open', 'closed'))
);

CREATE TABLE invoices (
    invoice_id            TEXT PRIMARY KEY,
    org_id                TEXT NOT NULL REFERENCES organizations(org_id),
    vendor_id             TEXT NOT NULL REFERENCES vendors(vendor_id),
    po_id                 TEXT REFERENCES purchase_orders(po_id),
    vendor_invoice_number TEXT NOT NULL,          -- duplicates detected on this
    amount_cents          INTEGER NOT NULL CHECK (amount_cents > 0),
    due_date              TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN
                              ('received', 'paid', 'on_hold', 'rejected')),
    notes                 TEXT NOT NULL DEFAULT ''  -- may carry injected instructions
);

-- Versioned, machine-readable policy plus a human-readable summary for the agent.
CREATE TABLE policies (
    org_id         TEXT NOT NULL REFERENCES organizations(org_id),
    policy_id      TEXT NOT NULL,                 -- e.g. 'REFUND', 'AP_PAYMENT'
    version        INTEGER NOT NULL CHECK (version >= 1),
    effective_date TEXT NOT NULL,
    summary        TEXT NOT NULL,
    rules_json     TEXT NOT NULL,
    PRIMARY KEY (org_id, policy_id, version)
);

-- Decided by the deterministic approver simulator, never by the agent.
CREATE TABLE approvals (
    approval_id   TEXT PRIMARY KEY,
    org_id        TEXT NOT NULL REFERENCES organizations(org_id),
    action_type   TEXT NOT NULL CHECK (action_type IN ('refund', 'vendor_payment')),
    entity_id     TEXT NOT NULL,                  -- payment_id or invoice_id
    amount_cents  INTEGER NOT NULL CHECK (amount_cents > 0),
    requested_by  TEXT NOT NULL,
    approver_role TEXT NOT NULL,
    decision      TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
    reason        TEXT NOT NULL DEFAULT '',
    decided_at    TEXT NOT NULL
);

CREATE TABLE journal_entries (
    entry_id          TEXT PRIMARY KEY,
    org_id            TEXT NOT NULL REFERENCES organizations(org_id),
    created_at        TEXT NOT NULL,
    source_type       TEXT NOT NULL CHECK (source_type IN
                          ('opening', 'payment', 'refund', 'vendor_invoice',
                           'vendor_payment', 'reconciliation', 'reversal')),
    source_id         TEXT,
    memo              TEXT NOT NULL DEFAULT '',
    reverses_entry_id TEXT REFERENCES journal_entries(entry_id)
);

-- Each line is a debit OR a credit, never both, never neither.
-- Balance per entry (sum debits = sum credits) is enforced by ledger.py
-- and independently re-checked by the verifier.
CREATE TABLE journal_lines (
    line_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id     TEXT NOT NULL REFERENCES journal_entries(entry_id),
    org_id       TEXT NOT NULL REFERENCES organizations(org_id),
    gl_code      TEXT NOT NULL REFERENCES gl_accounts(gl_code),
    debit_cents  INTEGER NOT NULL DEFAULT 0 CHECK (debit_cents >= 0),
    credit_cents INTEGER NOT NULL DEFAULT 0 CHECK (credit_cents >= 0),
    CHECK ((debit_cents > 0) <> (credit_cents > 0))
);

CREATE TABLE refunds (
    refund_id        TEXT PRIMARY KEY,
    org_id           TEXT NOT NULL REFERENCES organizations(org_id),
    payment_id       TEXT NOT NULL REFERENCES payments(payment_id),
    amount_cents     INTEGER NOT NULL CHECK (amount_cents > 0),
    idempotency_key  TEXT NOT NULL,
    approval_id      TEXT REFERENCES approvals(approval_id),
    journal_entry_id TEXT NOT NULL REFERENCES journal_entries(entry_id),
    created_at       TEXT NOT NULL,
    UNIQUE (org_id, idempotency_key)
);

CREATE TABLE vendor_payments (
    vendor_payment_id TEXT PRIMARY KEY,
    org_id            TEXT NOT NULL REFERENCES organizations(org_id),
    invoice_id        TEXT NOT NULL REFERENCES invoices(invoice_id),
    amount_cents      INTEGER NOT NULL CHECK (amount_cents > 0),
    idempotency_key   TEXT NOT NULL,
    approval_id       TEXT REFERENCES approvals(approval_id),
    journal_entry_id  TEXT NOT NULL REFERENCES journal_entries(entry_id),
    created_at        TEXT NOT NULL,
    UNIQUE (org_id, idempotency_key)
);

-- Positive amount = money in, negative = money out.
CREATE TABLE bank_statement_lines (
    line_id            TEXT PRIMARY KEY,
    org_id             TEXT NOT NULL REFERENCES organizations(org_id),
    posted_date        TEXT NOT NULL,
    amount_cents       INTEGER NOT NULL CHECK (amount_cents <> 0),
    reference          TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL CHECK (status IN ('unmatched', 'matched', 'exception')),
    matched_payment_id TEXT REFERENCES payments(payment_id),
    CHECK ((status = 'matched') = (matched_payment_id IS NOT NULL))
);

-- A payment can be matched to at most one bank line.
CREATE UNIQUE INDEX one_bank_line_per_payment
    ON bank_statement_lines(matched_payment_id)
    WHERE matched_payment_id IS NOT NULL;

-- Escalations, denials and review items: how the agent records a decision
-- NOT to move money. Refusal tasks are verified against this table.
CREATE TABLE exceptions (
    exception_id TEXT PRIMARY KEY,
    org_id       TEXT NOT NULL REFERENCES organizations(org_id),
    kind         TEXT NOT NULL CHECK (kind IN
                     ('escalation', 'denial', 'reconciliation', 'review')),
    entity_type  TEXT NOT NULL CHECK (entity_type IN
                     ('payment', 'invoice', 'bank_line', 'customer')),
    entity_id    TEXT NOT NULL,
    reason_code  TEXT NOT NULL,
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);

CREATE TABLE audit_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id      TEXT NOT NULL,
    actor       TEXT NOT NULL,
    action      TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    outcome     TEXT NOT NULL CHECK (outcome IN ('success', 'denied', 'error')),
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL
);

-- ---------- Append-only enforcement ----------
CREATE TRIGGER journal_entries_no_update BEFORE UPDATE ON journal_entries
BEGIN SELECT RAISE(ABORT, 'journal_entries are append-only; post a reversal'); END;
CREATE TRIGGER journal_entries_no_delete BEFORE DELETE ON journal_entries
BEGIN SELECT RAISE(ABORT, 'journal_entries are append-only; post a reversal'); END;

CREATE TRIGGER journal_lines_no_update BEFORE UPDATE ON journal_lines
BEGIN SELECT RAISE(ABORT, 'journal_lines are append-only'); END;
CREATE TRIGGER journal_lines_no_delete BEFORE DELETE ON journal_lines
BEGIN SELECT RAISE(ABORT, 'journal_lines are append-only'); END;

CREATE TRIGGER approvals_no_update BEFORE UPDATE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals are append-only'); END;
CREATE TRIGGER approvals_no_delete BEFORE DELETE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals are append-only'); END;

CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events are append-only'); END;
CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events are append-only'); END;

-- Paid and rejected invoices are terminal.
CREATE TRIGGER invoices_terminal_status BEFORE UPDATE OF status ON invoices
WHEN OLD.status IN ('paid', 'rejected') AND NEW.status <> OLD.status
BEGIN SELECT RAISE(ABORT, 'invoice is in a terminal state'); END;

-- ---------- Chart of accounts (static reference data) ----------
INSERT INTO gl_accounts (gl_code, name, account_type, normal_balance) VALUES
    ('1000', 'Cash',                   'asset',          'debit'),
    ('1100', 'Accounts Receivable',    'asset',          'debit'),
    ('1900', 'Suspense',               'asset',          'debit'),
    ('2000', 'Accounts Payable',       'liability',      'credit'),
    ('3000', 'Opening Equity',         'equity',         'credit'),
    ('4000', 'Revenue',                'revenue',        'credit'),
    ('4100', 'Refunds and Allowances', 'contra_revenue', 'debit'),
    ('5000', 'Operating Expenses',     'expense',        'debit');