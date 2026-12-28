-- =====================================================================
-- AUDIT SCHEMA: the durable, queryable business record.
-- Written by the agent; read by streamlit-ui and the text-to-SQL route.
--
-- Spec 6.2 rules enforced here:
--   * line items are rows in their own table
--   * a human correction is an INSERT into human_feedback, never an UPDATE
--   * money is NUMERIC, dates are DATE / TIMESTAMPTZ
--   * the complete raw extracted text is kept
-- The original file is NOT stored here, only its path + checksum.
-- =====================================================================

CREATE TABLE audit.invoice_audit (
    invoice_id              UUID          PRIMARY KEY,
    file_name               TEXT          NOT NULL,
    file_path               TEXT          NOT NULL,          -- current location on the volume
    file_checksum           CHAR(64)      NOT NULL,          -- blake3 of the content
    file_size_bytes         BIGINT,
    file_type               VARCHAR(8)    NOT NULL CHECK (file_type IN ('pdf', 'docx', 'png', 'txt')),
    status                  VARCHAR(32)   NOT NULL CHECK (status IN (
                                'extracted', 'awaiting_review', 'approved', 'rejected',
                                'auto_rejected', 'validation_error', 'failed')),
    graph_thread_id         TEXT,

    -- e-mail metadata (from the <name>.json that accompanies an invoice)
    email_sender            TEXT,
    email_subject           TEXT,
    email_received_at       TIMESTAMPTZ,
    email_language          VARCHAR(8),

    -- extraction
    extraction_method       VARCHAR(32),
    ocr_confidence          NUMERIC(5,2),
    page_count              INTEGER,
    raw_text                TEXT,

    -- language / translation
    source_language         VARCHAR(8),
    language_confidence     NUMERIC(5,4),
    translated_text         TEXT,
    translation_confidence  NUMERIC(5,4),
    translation_model       TEXT,

    -- structured header (AS EXTRACTED; corrections live in human_feedback)
    invoice_no              VARCHAR(64),
    invoice_date            DATE,
    due_date                DATE,
    po_number               VARCHAR(64),
    vendor_id               VARCHAR(32),
    vendor_name             TEXT,
    currency                CHAR(3),
    subtotal                NUMERIC(14,2),
    tax_amount              NUMERIC(14,2),
    total_amount            NUMERIC(14,2),
    extras                  JSONB         NOT NULL DEFAULT '{}'::jsonb,

    -- outcome
    system_recommendation   VARCHAR(16)   CHECK (system_recommendation IN ('approve', 'manual_review', 'reject')),
    final_decision          VARCHAR(16)   CHECK (final_decision IN ('approved', 'rejected', 'auto_rejected')),
    final_decision_reason   TEXT,
    review_cycle            INTEGER       NOT NULL DEFAULT 0,

    -- RAG index bookkeeping (Qdrant is derived from this table)
    index_status            VARCHAR(16)   NOT NULL DEFAULT 'pending'
                            CHECK (index_status IN ('pending', 'indexed', 'index_failed')),
    indexed_at              TIMESTAMPTZ,

    error_step              VARCHAR(64),
    error_message           TEXT,

    detected_at             TIMESTAMPTZ   NOT NULL DEFAULT now(),
    extracted_at            TIMESTAMPTZ,
    validated_at            TIMESTAMPTZ,
    decided_at              TIMESTAMPTZ,
    updated_at              TIMESTAMPTZ   NOT NULL DEFAULT now()
);

-- Duplicate guard: a checksum may exist many times as 'failed' (retries are
-- allowed) but only once in any other status. Also protects against races.
CREATE UNIQUE INDEX ux_invoice_checksum_active
    ON audit.invoice_audit (file_checksum) WHERE status <> 'failed';
CREATE INDEX ix_invoice_status      ON audit.invoice_audit (status);
CREATE INDEX ix_invoice_vendor_id   ON audit.invoice_audit (vendor_id);
CREATE INDEX ix_invoice_vendor_name ON audit.invoice_audit (vendor_name);
CREATE INDEX ix_invoice_date        ON audit.invoice_audit (invoice_date);
CREATE INDEX ix_invoice_no          ON audit.invoice_audit (invoice_no);

-- Every file the monitor saw (spec 3.1), including duplicates and failures.
CREATE TABLE audit.file_events (
    id             BIGSERIAL    PRIMARY KEY,
    invoice_id     UUID         REFERENCES audit.invoice_audit (invoice_id),
    file_name      TEXT         NOT NULL,
    file_path      TEXT         NOT NULL,
    file_checksum  CHAR(64),
    event          VARCHAR(32)  NOT NULL CHECK (event IN (
                       'detected', 'metadata', 'duplicate', 'unsupported_type',
                       'processed', 'failed', 'archived')),
    detail         TEXT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE INDEX ix_file_events_checksum ON audit.file_events (file_checksum);
CREATE INDEX ix_file_events_invoice  ON audit.file_events (invoice_id);

CREATE TABLE audit.invoice_line_items (
    id           BIGSERIAL      PRIMARY KEY,
    invoice_id   UUID           NOT NULL REFERENCES audit.invoice_audit (invoice_id),
    line_no      INTEGER        NOT NULL CHECK (line_no >= 1),
    item_code    VARCHAR(64),
    description  TEXT,
    qty          NUMERIC(12,3),
    unit_price   NUMERIC(14,4),
    total        NUMERIC(14,2),
    UNIQUE (invoice_id, line_no)
);

-- One report per validation cycle; history kept.
CREATE TABLE audit.reports (
    id                     BIGSERIAL    PRIMARY KEY,
    invoice_id             UUID         NOT NULL REFERENCES audit.invoice_audit (invoice_id),
    version                INTEGER      NOT NULL CHECK (version >= 1),
    review_cycle           INTEGER      NOT NULL,
    system_recommendation  VARCHAR(16)  NOT NULL CHECK (system_recommendation IN ('approve', 'manual_review', 'reject')),
    recommendation_reasons JSONB        NOT NULL DEFAULT '[]'::jsonb,
    summary                TEXT         NOT NULL,
    report_json            JSONB        NOT NULL,
    json_path              TEXT         NOT NULL,
    html_path              TEXT         NOT NULL,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (invoice_id, version)
);

-- One row per mismatched field, per report.
CREATE TABLE audit.discrepancies (
    id             BIGSERIAL     PRIMARY KEY,
    invoice_id     UUID          NOT NULL REFERENCES audit.invoice_audit (invoice_id),
    report_id      BIGINT        NOT NULL REFERENCES audit.reports (id),
    source         VARCHAR(8)    NOT NULL CHECK (source IN ('data', 'erp')),
    check_code     VARCHAR(64)   NOT NULL,
    field_name     VARCHAR(64),
    line_no        INTEGER,
    invoice_value  TEXT,
    erp_value      TEXT,
    deviation_pct  NUMERIC(12,4),
    tolerance_pct  NUMERIC(12,4),
    action         VARCHAR(16)   NOT NULL CHECK (action IN ('reject', 'manual_review', 'flag', 'info')),
    severity       VARCHAR(16)   NOT NULL CHECK (severity IN ('info', 'minor', 'major', 'critical')),
    message        TEXT          NOT NULL,
    detected_at    TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE INDEX ix_discrepancies_invoice ON audit.discrepancies (invoice_id);
CREATE INDEX ix_discrepancies_report  ON audit.discrepancies (report_id);

-- Human feedback: INSERT only. One submission (decision_id) = one action row
-- (field_path NULL) + zero or more correction rows.
CREATE TABLE audit.human_feedback (
    id               BIGSERIAL     PRIMARY KEY,
    decision_id      UUID          NOT NULL,
    invoice_id       UUID          NOT NULL REFERENCES audit.invoice_audit (invoice_id),
    report_id        BIGINT        REFERENCES audit.reports (id),
    review_cycle     INTEGER       NOT NULL,
    action           VARCHAR(16)   NOT NULL CHECK (action IN (
                         'approve', 'reject', 'manual_review', 'auto_reject', 'revalidate')),
    field_path       TEXT,
    original_value   TEXT,
    corrected_value  TEXT,
    reviewer         VARCHAR(128)  NOT NULL,
    comment          TEXT,
    created_at       TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CHECK (field_path IS NOT NULL OR (original_value IS NULL AND corrected_value IS NULL))
);
CREATE INDEX ix_feedback_invoice ON audit.human_feedback (invoice_id, created_at);

-- Append-only guard: history cannot be rewritten, even by mistake.
CREATE FUNCTION audit.forbid_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% on audit.% is not allowed: the audit trail is append-only',
        TG_OP, TG_TABLE_NAME;
END;
$$;

CREATE TRIGGER trg_feedback_append_only BEFORE UPDATE OR DELETE ON audit.human_feedback
    FOR EACH ROW EXECUTE FUNCTION audit.forbid_mutation();
CREATE TRIGGER trg_reports_append_only  BEFORE UPDATE OR DELETE ON audit.reports
    FOR EACH ROW EXECUTE FUNCTION audit.forbid_mutation();
CREATE TRIGGER trg_discrep_append_only  BEFORE UPDATE OR DELETE ON audit.discrepancies
    FOR EACH ROW EXECUTE FUNCTION audit.forbid_mutation();
CREATE TRIGGER trg_events_append_only   BEFORE UPDATE OR DELETE ON audit.file_events
    FOR EACH ROW EXECUTE FUNCTION audit.forbid_mutation();

CREATE FUNCTION audit.touch_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;
CREATE TRIGGER trg_invoice_touch BEFORE UPDATE ON audit.invoice_audit
    FOR EACH ROW EXECUTE FUNCTION audit.touch_updated_at();

-- Durable email ingestion audit & retry tracking (written only by agent_app).
-- No raw email bodies, credentials, or binary attachments are stored here (Spec 6.1).
CREATE TABLE IF NOT EXISTS audit.email_messages (
    id                  BIGSERIAL    PRIMARY KEY,
    provider            VARCHAR(32)  NOT NULL CHECK (provider IN ('imap', 'webhook')),
    account_id          VARCHAR(128) NOT NULL DEFAULT 'default',
    source_id           TEXT         NOT NULL UNIQUE,
    message_id          TEXT,
    uid                 VARCHAR(64),
    folder              VARCHAR(128),
    sender              TEXT,
    subject             TEXT,
    received_at         TIMESTAMPTZ,
    status              VARCHAR(32)  NOT NULL CHECK (status IN (
                            'processing', 'processed', 'duplicate',
                            'discarded', 'transient_error', 'retry_exhausted')),
    discard_reason      TEXT,
    saved_checksums     JSONB        NOT NULL DEFAULT '[]'::jsonb,
    saved_paths         JSONB        NOT NULL DEFAULT '[]'::jsonb,
    duplicate_checksums JSONB        NOT NULL DEFAULT '[]'::jsonb,
    attempt_count       INTEGER      NOT NULL DEFAULT 1,
    last_error_code     VARCHAR(64),
    last_error_message  TEXT,
    next_retry_at       TIMESTAMPTZ,
    acknowledged_at     TIMESTAMPTZ,
    first_seen_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_email_messages_message_id
    ON audit.email_messages (message_id) WHERE message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_email_messages_status_retry
    ON audit.email_messages (status, next_retry_at);
CREATE INDEX IF NOT EXISTS ix_email_messages_account
    ON audit.email_messages (account_id, updated_at DESC);

CREATE TRIGGER trg_email_messages_touch BEFORE UPDATE ON audit.email_messages
    FOR EACH ROW EXECUTE FUNCTION audit.touch_updated_at();

-- Per-account IMAP UID watermark for fast incremental burst fetching (zero secrets stored).
CREATE TABLE IF NOT EXISTS audit.email_watermarks (
    account_id          VARCHAR(128) NOT NULL,
    folder              VARCHAR(128) NOT NULL,
    uidvalidity         VARCHAR(64)  NOT NULL DEFAULT '',
    last_uid            BIGINT       NOT NULL DEFAULT 0,
    total_fetched       BIGINT       NOT NULL DEFAULT 0,
    total_processed     BIGINT       NOT NULL DEFAULT 0,
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (account_id, folder)
);

CREATE TRIGGER trg_email_watermarks_touch BEFORE UPDATE ON audit.email_watermarks
    FOR EACH ROW EXECUTE FUNCTION audit.touch_updated_at();

-- One row per invoice with its latest report: used by the dashboard and SQL route.
CREATE VIEW audit.v_invoice_summary AS
SELECT
    i.invoice_id, i.file_name, i.status, i.invoice_no, i.invoice_date,
    i.po_number, i.vendor_id, i.vendor_name, i.currency, i.subtotal, i.tax_amount,
    i.total_amount, i.source_language, i.translation_confidence,
    i.system_recommendation, i.final_decision, i.final_decision_reason,
    i.review_cycle, i.email_sender, i.detected_at, i.decided_at,
    (SELECT count(*) FROM audit.discrepancies d
      WHERE d.report_id = r.id AND d.action <> 'info')               AS discrepancy_count,
    (SELECT count(*) FROM audit.discrepancies d
      WHERE d.report_id = r.id AND d.action = 'reject')              AS reject_discrepancy_count,
    r.version  AS latest_report_version,
    r.summary  AS latest_report_summary
FROM audit.invoice_audit i
LEFT JOIN LATERAL (
    SELECT * FROM audit.reports r2
     WHERE r2.invoice_id = i.invoice_id
     ORDER BY r2.version DESC LIMIT 1
) r ON TRUE;
