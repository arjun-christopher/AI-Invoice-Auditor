-- ERP master data (mirrors the provided JSON files in data/ERP_mockdata/).
-- Owned by mock-erp. The agent role has NO grant here: all ERP data must come
-- through the mock-erp HTTP API (spec 3.4). The database enforces that.

CREATE TABLE erp.vendors (
    vendor_id    VARCHAR(32)  PRIMARY KEY,
    vendor_name  TEXT         NOT NULL,
    country      TEXT,
    currency     CHAR(3)      NOT NULL
);

CREATE TABLE erp.skus (
    item_code  VARCHAR(64)   PRIMARY KEY,
    category   TEXT,
    uom        VARCHAR(32),
    gst_rate   NUMERIC(6,2)  NOT NULL DEFAULT 0     -- percent, 10 = 10 %
);

CREATE TABLE erp.purchase_orders (
    po_number  VARCHAR(64)  PRIMARY KEY,
    vendor_id  VARCHAR(32)  NOT NULL REFERENCES erp.vendors (vendor_id)
);

CREATE TABLE erp.po_line_items (
    po_number    VARCHAR(64)    NOT NULL REFERENCES erp.purchase_orders (po_number),
    line_no      INTEGER        NOT NULL,
    item_code    VARCHAR(64)    NOT NULL,
    description  TEXT,
    qty          NUMERIC(12,3)  NOT NULL CHECK (qty >= 0),
    unit_price   NUMERIC(14,4)  NOT NULL CHECK (unit_price >= 0),
    currency     CHAR(3)        NOT NULL,
    PRIMARY KEY (po_number, line_no)
);

CREATE INDEX ix_po_vendor ON erp.purchase_orders (vendor_id);
