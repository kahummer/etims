"""SQLite storage for the ERP / middleware side of the demo."""
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS branches (
    bhf_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    address TEXT NOT NULL,
    device_serial TEXT NOT NULL,
    cmc_key TEXT,
    sdc_id TEXT,
    mrc_no TEXT,
    initialized_at TEXT,
    next_invc_no INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_cd TEXT NOT NULL UNIQUE,
    item_cls_cd TEXT NOT NULL,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    pkg_unit_cd TEXT NOT NULL,
    qty_unit_cd TEXT NOT NULL,
    unit_price REAL NOT NULL,
    tax_ty_cd TEXT NOT NULL,
    kra_registered INTEGER NOT NULL DEFAULT 0,
    registered_at TEXT
);

CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pin TEXT UNIQUE,
    name TEXT NOT NULL,
    phone TEXT,
    email TEXT,
    address TEXT,
    kra_verified INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bhf_id TEXT NOT NULL REFERENCES branches(bhf_id),
    invc_no INTEGER NOT NULL,
    trd_invc_no TEXT NOT NULL,
    doc_type TEXT NOT NULL DEFAULT 'INVOICE',      -- INVOICE | CREDIT_NOTE
    org_invoice_id INTEGER REFERENCES invoices(id),
    refund_reason TEXT,
    customer_id INTEGER REFERENCES customers(id),
    cust_pin TEXT,
    cust_name TEXT NOT NULL,
    pmt_ty_cd TEXT NOT NULL,
    status TEXT NOT NULL,                          -- PENDING | VALIDATED | QUEUED | REJECTED
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    cfm_dt TEXT NOT NULL,                          -- yyyyMMddHHmmss
    tot_taxbl_amt REAL NOT NULL,
    tot_tax_amt REAL NOT NULL,
    tot_amt REAL NOT NULL,
    payload_json TEXT,
    rcpt_no INTEGER,
    tot_rcpt_no INTEGER,
    intrl_data TEXT,
    rcpt_sign TEXT,
    sdc_id TEXT,
    mrc_no TEXT,
    kra_dt TEXT,
    UNIQUE (bhf_id, invc_no)
);

CREATE TABLE IF NOT EXISTS invoice_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id),
    seq INTEGER NOT NULL,
    item_cd TEXT NOT NULL,
    item_cls_cd TEXT NOT NULL,
    name TEXT NOT NULL,
    pkg_unit_cd TEXT NOT NULL,
    qty_unit_cd TEXT NOT NULL,
    qty REAL NOT NULL,
    prc REAL NOT NULL,
    sply_amt REAL NOT NULL,
    dc_rt REAL NOT NULL,
    dc_amt REAL NOT NULL,
    tax_ty_cd TEXT NOT NULL,
    taxbl_amt REAL NOT NULL,
    tax_amt REAL NOT NULL,
    tot_amt REAL NOT NULL,
    org_seq INTEGER                                -- credit notes: the original invoice line
);

CREATE TABLE IF NOT EXISTS api_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    bhf_id TEXT,
    http_status INTEGER,
    result_cd TEXT,
    result_msg TEXT,
    duration_ms INTEGER,
    request_json TEXT,
    response_json TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

BRANCHES = [
    ("00", "Nairobi HQ", "Industrial Area, Nairobi", "DS-NRB-0001"),
    ("01", "Mombasa", "Moi Avenue, Mombasa", "DS-MSA-0001"),
    ("02", "Kisumu", "Obote Road, Kisumu", "DS-KSM-0001"),
    ("03", "Eldoret", "Uganda Road, Eldoret", "DS-ELD-0001"),
]

# (item_cd, item_cls_cd, name, category, pkg, qty_unit, price incl. VAT, tax type)
# Item codes follow the KRA pattern: KE + product type + packaging unit + quantity unit + sequence.
# Classification codes and tax types are illustrative demo values.
ITEMS = [
    ("KE2NTU0000001", "40151500", "Submersible Borehole Pump 1.5HP", "Pumps", "NT", "U", 98500, "B"),
    ("KE2NTU0000002", "40151500", "Centrifugal Surface Pump 1HP", "Pumps", "NT", "U", 42300, "B"),
    ("KE2NTU0000003", "40151500", "Booster Pump Set with Pressure Tank", "Pumps", "NT", "U", 67800, "B"),
    ("KE2NTU0000004", "26111600", "Solar Panel 330W Monocrystalline", "Solar", "NT", "U", 18900, "A"),
    ("KE2NTU0000005", "40151500", "Solar Water Pump Kit 750W", "Solar", "NT", "U", 145000, "A"),
    ("KE2NTU0000006", "24111800", "Water Storage Tank 5,000L", "Water storage", "NT", "U", 52400, "B"),
    ("KE2NTU0000007", "40161500", "Reverse Osmosis Unit 250 L/hr", "Water treatment", "NT", "U", 386000, "B"),
    ("KE2BXU0000008", "40161500", "Sediment Filter Cartridge 10in (box of 10)", "Water treatment", "BX", "U", 6200, "B"),
    ("KE2NTU0000009", "40141700", "Pressure Switch & Gauge Kit", "Accessories", "NT", "U", 3450, "B"),
    ("KE3NTU0000010", "72151500", "Pump Installation & Commissioning", "Services", "NT", "U", 25000, "B"),
    ("KE3NTU0000011", "72151500", "Borehole Site Survey", "Services", "NT", "U", 40000, "B"),
    ("KE2NTU0000012", "40151500", "Swimming Pool Pump 1.5HP (Export)", "Pumps", "NT", "U", 61000, "C"),
]

# Fictitious customers; their PINs exist in the mock KRA taxpayer registry.
CUSTOMERS = [
    ("P051234567X", "Acacia Farms Ltd", "+254 711 000111", "accounts@acaciafarms.example", "Naivasha"),
    ("P051987654Q", "Lakeview Hotel & Resort", "+254 722 000222", "finance@lakeview.example", "Kisumu"),
    ("P052468013M", "Coastline Construction Co.", "+254 733 000333", "ap@coastline.example", "Mombasa"),
    ("P051357924K", "Highlands County Water Services", "+254 744 000444", "procurement@hcws.example", "Eldoret"),
]


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    if conn.execute("SELECT COUNT(*) FROM branches").fetchone()[0] == 0:
        conn.executemany(
            "INSERT INTO branches (bhf_id, name, address, device_serial) VALUES (?, ?, ?, ?)", BRANCHES
        )
        conn.executemany(
            """INSERT INTO items (item_cd, item_cls_cd, name, category, pkg_unit_cd, qty_unit_cd,
                                  unit_price, tax_ty_cd) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            ITEMS,
        )
        conn.executemany(
            "INSERT INTO customers (pin, name, phone, email, address) VALUES (?, ?, ?, ?, ?)",
            CUSTOMERS,
        )
    conn.commit()
