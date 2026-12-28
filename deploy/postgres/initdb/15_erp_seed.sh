#!/usr/bin/env bash
# Loads the provided ERP JSON files (mounted at /erp_data) into the erp schema.
# Runs once, on an empty data volume. To change ERP data: edit the JSON files
# in data/ERP_mockdata/ and recreate the volume (docker compose down -v; up).
#
# No `set -u`: if this file is sourced (no exec bit, e.g. a Windows checkout)
# `-u` would leak into the postgres entrypoint and break it.
set -eo pipefail

# Verify all three ERP seed JSON files are mounted before opening a psql session.
DIR=/erp_data
for f in vendors.json sku_master.json po_records.json; do
  if [ ! -f "$DIR/$f" ]; then
    echo "ERROR: $DIR/$f is missing (put it in data/ERP_mockdata/)" >&2
    exit 1
  fi
done

# Load each JSON file into a psql variable and expand its array into the normalized erp tables.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
\set vendors \`cat $DIR/vendors.json\`
\set skus \`cat $DIR/sku_master.json\`
\set pos \`cat $DIR/po_records.json\`

INSERT INTO erp.vendors (vendor_id, vendor_name, country, currency)
SELECT v->>'vendor_id', v->>'vendor_name', v->>'country', upper(v->>'currency')
FROM jsonb_array_elements(:'vendors'::jsonb) AS v;

INSERT INTO erp.skus (item_code, category, uom, gst_rate)
SELECT s->>'item_code', s->>'category', s->>'uom', COALESCE((s->>'gst_rate')::numeric, 0)
FROM jsonb_array_elements(:'skus'::jsonb) AS s;

INSERT INTO erp.purchase_orders (po_number, vendor_id)
SELECT p->>'po_number', p->>'vendor_id'
FROM jsonb_array_elements(:'pos'::jsonb) AS p;

INSERT INTO erp.po_line_items (po_number, line_no, item_code, description, qty, unit_price, currency)
SELECT p->>'po_number', li.n::int, li.item->>'item_code', li.item->>'description',
       (li.item->>'qty')::numeric, (li.item->>'unit_price')::numeric, upper(li.item->>'currency')
FROM jsonb_array_elements(:'pos'::jsonb) AS p,
     jsonb_array_elements(p->'line_items') WITH ORDINALITY AS li(item, n);
SQL

# Log the total number of purchase orders seeded for startup verification.
echo "ERP seed loaded: $(psql -tA -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c 'SELECT count(*) FROM erp.purchase_orders') purchase orders"
