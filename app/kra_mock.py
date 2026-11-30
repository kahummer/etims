"""A mock of KRA's eTIMS OSCU API, for demos without sandbox credentials.

It copies the shape of the real API: JSON POSTs to /etims-api/<endpoint>, the
tin / bhfId / cmcKey headers, and the {resultCd, resultMsg, resultDt, data}
envelope with resultCd "000" for success. Non-"000" result codes here are
illustrative; check the official OSCU spec for the real list.

It keeps its own database, standing in for KRA's records, so the verification
page behind the invoice QR code can look invoices up independently of the ERP.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
from datetime import datetime
from decimal import Decimal
from html import escape
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import tax
from .db import connect

KRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS taxpayers (pin TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS devices (
    tin TEXT NOT NULL, bhf_id TEXT NOT NULL, dvc_srl_no TEXT NOT NULL,
    cmc_key TEXT NOT NULL, sdc_id TEXT NOT NULL, mrc_no TEXT NOT NULL, installed_at TEXT NOT NULL,
    rcpt_counter INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tin, bhf_id)
);
CREATE TABLE IF NOT EXISTS items (
    tin TEXT NOT NULL, item_cd TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (tin, item_cd)
);
CREATE TABLE IF NOT EXISTS sales (
    tin TEXT NOT NULL, bhf_id TEXT NOT NULL, invc_no INTEGER NOT NULL,
    payload_hash TEXT NOT NULL, payload TEXT NOT NULL, receipt TEXT NOT NULL, rcpt_sign TEXT NOT NULL,
    PRIMARY KEY (tin, bhf_id, invc_no)
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

TAXPAYERS = [
    ("P051100000D", "DAVIS & SHIRTLIFF LTD", "ACTIVE"),
    ("P051234567X", "ACACIA FARMS LTD", "ACTIVE"),
    ("P051987654Q", "LAKEVIEW HOTEL & RESORT LTD", "ACTIVE"),
    ("P052468013M", "COASTLINE CONSTRUCTION CO. LTD", "ACTIVE"),
    ("P051357924K", "HIGHLANDS COUNTY WATER SERVICES", "ACTIVE"),
    ("P051555777R", "RIFT VALLEY IRRIGATION SUPPLIES LTD", "ACTIVE"),
    ("A001234567Z", "JOHN DOE KAMAU", "ACTIVE"),
]

SALE_REQUIRED = [
    "invcNo", "orgInvcNo", "salesTyCd", "rcptTyCd", "pmtTyCd", "salesSttsCd", "cfmDt", "salesDt",
    "totItemCnt", "totTaxblAmt", "totTaxAmt", "totAmt", "itemList",
]
LINE_REQUIRED = ["itemSeq", "itemCd", "itemClsCd", "itemNm", "qty", "prc", "splyAmt",
                 "dcRt", "dcAmt", "taxTyCd", "taxblAmt", "taxAmt", "totAmt"]


def _now() -> str:
    return datetime.now().strftime("%Y%m%d%H%M%S")


def _envelope(code: str, msg: str, data=None, status: int = 200) -> JSONResponse:
    return JSONResponse(
        {"resultCd": code, "resultMsg": msg, "resultDt": _now(), "data": data}, status_code=status
    )


class Reject(Exception):
    def __init__(self, code: str, msg: str):
        self.code, self.msg = code, msg


def create_kra_app(db_path: Path, latency_seconds: float = 0.25) -> FastAPI:
    conn = connect(db_path)
    conn.executescript(KRA_SCHEMA)
    conn.executemany("INSERT OR IGNORE INTO taxpayers VALUES (?, ?, ?)", TAXPAYERS)
    conn.commit()

    app = FastAPI(title="Mock KRA eTIMS (OSCU)", docs_url="/docs")
    app.state.conn = conn

    def outage() -> bool:
        row = conn.execute("SELECT value FROM state WHERE key = 'outage'").fetchone()
        return bool(row and row["value"] == "1")

    def authenticate(request: Request) -> sqlite3.Row:
        tin = request.headers.get("tin", "")
        bhf = request.headers.get("bhfId", "")
        key = request.headers.get("cmcKey", "")
        dev = conn.execute("SELECT * FROM devices WHERE tin = ? AND bhf_id = ?", (tin, bhf)).fetchone()
        if dev is None or not hmac.compare_digest(dev["cmc_key"], key):
            raise Reject("901", "It is not valid device. Check tin, bhfId and cmcKey headers.")
        return dev

    # ---- admin hooks used by the demo UI (not part of the real API) ----

    @app.get("/_admin/state")
    def admin_state():
        return {"outage": outage()}

    @app.post("/_admin/outage")
    async def admin_outage(request: Request):
        body = await request.json()
        conn.execute("INSERT OR REPLACE INTO state VALUES ('outage', ?)", ("1" if body.get("on") else "0",))
        conn.commit()
        return {"outage": outage()}

    # ---- the OSCU API ----

    @app.post("/etims-api/{endpoint}")
    async def api(endpoint: str, request: Request):
        await asyncio.sleep(latency_seconds)  # feel like a real network hop
        if outage():
            return JSONResponse({"error": "Service Unavailable"}, status_code=503)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return _envelope("910", "Request body is not valid JSON.")
        handler = HANDLERS.get(endpoint)
        if handler is None:
            return _envelope("999", f"Unknown endpoint {endpoint}", status=404)
        try:
            return handler(request, body)
        except Reject as r:
            return _envelope(r.code, r.msg)

    def init_device(request: Request, body: dict):
        tin, bhf, srl = body.get("tin"), body.get("bhfId"), body.get("dvcSrlNo")
        if not (tin and bhf and srl):
            raise Reject("910", "tin, bhfId and dvcSrlNo are required.")
        tp = conn.execute("SELECT * FROM taxpayers WHERE pin = ?", (tin,)).fetchone()
        if tp is None:
            raise Reject("901", "Taxpayer PIN is not registered for eTIMS.")
        if conn.execute("SELECT 1 FROM devices WHERE tin = ? AND bhf_id = ?", (tin, bhf)).fetchone():
            raise Reject("902", "This device is installed.")
        n = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] + 1
        sdc_id = f"KRACU0{100000000 + n:09d}"
        mrc_no = f"KRAMW{datetime.now():%Y%m%d}{n:04d}"
        cmc_key = secrets.token_hex(16).upper()
        conn.execute(
            "INSERT INTO devices (tin, bhf_id, dvc_srl_no, cmc_key, sdc_id, mrc_no, installed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tin, bhf, srl, cmc_key, sdc_id, mrc_no, _now()),
        )
        conn.commit()
        return _envelope("000", "It is succeeded", {"info": {
            "tin": tin, "taxprNm": tp["name"], "bhfId": bhf, "dvcId": srl,
            "sdcId": sdc_id, "mrcNo": mrc_no, "cmcKey": cmc_key, "lastSaleInvcNo": 0,
        }})

    def code_list(request: Request, body: dict):
        authenticate(request)
        return _envelope("000", "It is succeeded", {"clsList": [
            {"cdCls": "04", "cdClsNm": "Taxation Type",
             "dtlList": [{"cd": k, "cdNm": v[0], "userDfnCd1": str(v[1])} for k, v in tax.TAX_TYPES.items()]},
            {"cdCls": "07", "cdClsNm": "Payment Type",
             "dtlList": [{"cd": k, "cdNm": v} for k, v in tax.PAYMENT_TYPES.items()]},
            {"cdCls": "32", "cdClsNm": "Refund Reason",
             "dtlList": [{"cd": k, "cdNm": v} for k, v in tax.REFUND_REASONS.items()]},
        ]})

    def select_customer(request: Request, body: dict):
        authenticate(request)
        pin = (body.get("custmTin") or "").upper()
        tp = conn.execute("SELECT * FROM taxpayers WHERE pin = ?", (pin,)).fetchone()
        if tp is None:
            raise Reject("001", "There is no search result.")
        return _envelope("000", "It is succeeded", {"custList": [
            {"tin": tp["pin"], "taxprNm": tp["name"], "taxprSttsCd": tp["status"]}
        ]})

    def save_item(request: Request, body: dict):
        dev = authenticate(request)
        item_cd = body.get("itemCd", "")
        if len(item_cd) != 13 or not item_cd.startswith("KE") or not item_cd[-7:].isdigit():
            raise Reject("910", f"itemCd {item_cd!r} does not follow the KE + type + units + sequence format.")
        if body.get("taxTyCd") not in tax.TAX_TYPES:
            raise Reject("910", f"Unknown taxTyCd {body.get('taxTyCd')!r}.")
        for f in ("itemClsCd", "itemNm", "pkgUnitCd", "qtyUnitCd"):
            if not body.get(f):
                raise Reject("910", f"{f} is required.")
        conn.execute("INSERT OR REPLACE INTO items VALUES (?, ?, ?)", (dev["tin"], item_cd, json.dumps(body)))
        conn.commit()
        return _envelope("000", "It is succeeded")

    def select_items(request: Request, body: dict):
        dev = authenticate(request)
        rows = conn.execute("SELECT data FROM items WHERE tin = ?", (dev["tin"],)).fetchall()
        if not rows:
            raise Reject("001", "There is no search result.")
        return _envelope("000", "It is succeeded", {"itemList": [json.loads(r["data"]) for r in rows]})

    def save_sale(request: Request, body: dict):
        dev = authenticate(request)
        tin, bhf = dev["tin"], dev["bhf_id"]

        missing = [f for f in SALE_REQUIRED if f not in body]
        if missing:
            raise Reject("910", f"Missing required fields: {', '.join(missing)}")
        lines = body["itemList"]
        if not lines:
            raise Reject("910", "itemList is empty.")
        if body["totItemCnt"] != len(lines):
            raise Reject("910", "totItemCnt does not match the number of items.")
        if body["rcptTyCd"] not in ("S", "R"):
            raise Reject("910", "rcptTyCd must be S (sale) or R (credit note).")
        if body["pmtTyCd"] not in tax.PAYMENT_TYPES:
            raise Reject("910", f"Unknown pmtTyCd {body['pmtTyCd']!r}.")

        cust_tin = body.get("custTin")
        if cust_tin and not conn.execute("SELECT 1 FROM taxpayers WHERE pin = ?", (cust_tin,)).fetchone():
            raise Reject("910", f"Customer PIN {cust_tin} is not a valid KRA PIN.")

        payload_hash = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        existing = conn.execute(
            "SELECT * FROM sales WHERE tin = ? AND bhf_id = ? AND invc_no = ?", (tin, bhf, body["invcNo"])
        ).fetchone()
        if existing:
            # A resend of the exact same invoice (e.g. after a timeout) gets the original receipt back.
            if existing["payload_hash"] == payload_hash:
                return _envelope("000", "It is succeeded", json.loads(existing["receipt"]))
            raise Reject("924", f"Invoice number {body['invcNo']} already exists for branch {bhf}.")

        # Every line must be a registered item with correctly computed amounts.
        for line in lines:
            lm = [f for f in LINE_REQUIRED if f not in line]
            if lm:
                raise Reject("910", f"Item {line.get('itemSeq')}: missing {', '.join(lm)}")
            if not conn.execute("SELECT 1 FROM items WHERE tin = ? AND item_cd = ?", (tin, line["itemCd"])).fetchone():
                raise Reject("910", f"Item {line['itemCd']} is not registered. Call saveItem first.")
            expected = tax.compute_line(line["qty"], line["prc"], line["taxTyCd"], line["dcRt"])
            for f in ("splyAmt", "dcAmt", "taxblAmt", "taxAmt", "totAmt"):
                if tax.money(line[f]) != expected[f]:
                    raise Reject("910", f"Item {line['itemSeq']}: {f} {line[f]} should be {expected[f]}.")

        summary = tax.summarize(lines)
        for f, v in summary.items():
            if f.startswith("taxRt"):
                continue
            if f in body and tax.money(body[f]) != tax.money(v):
                raise Reject("910", f"{f} {body[f]} does not equal the sum of the items ({v}).")

        if body["rcptTyCd"] == "R":
            org = conn.execute(
                "SELECT payload FROM sales WHERE tin = ? AND bhf_id = ? AND invc_no = ?",
                (tin, bhf, body["orgInvcNo"]),
            ).fetchone()
            if org is None:
                raise Reject("910", f"Original invoice {body['orgInvcNo']} not found for a credit note.")
            if body.get("rfdRsnCd") not in tax.REFUND_REASONS:
                raise Reject("910", "Credit notes need a valid rfdRsnCd.")
            org_total = Decimal(str(json.loads(org["payload"])["totAmt"]))
            credited = sum(
                (Decimal(str(json.loads(r["payload"])["totAmt"])) for r in conn.execute(
                    "SELECT payload FROM sales WHERE tin = ? AND bhf_id = ?", (tin, bhf)
                ) if json.loads(r["payload"]).get("rcptTyCd") == "R"
                and json.loads(r["payload"]).get("orgInvcNo") == body["orgInvcNo"]),
                Decimal("0"),
            )
            if credited + Decimal(str(body["totAmt"])) > org_total:
                raise Reject("910", "Credit notes would exceed the original invoice total.")

        # Accept: issue receipt numbers and sign.
        counter = dev["rcpt_counter"] + 1
        conn.execute("UPDATE devices SET rcpt_counter = ? WHERE tin = ? AND bhf_id = ?", (counter, tin, bhf))
        digest = hmac.new(dev["cmc_key"].encode(), payload_hash.encode(), hashlib.sha256).digest()
        rcpt_sign = base64.b32encode(digest).decode()[:16]
        intrl_data = base64.b32encode(hashlib.sha256(digest + b"intrl").digest()).decode()[:26]
        receipt = {
            "rcptNo": counter, "intrlData": intrl_data, "rcptSign": rcpt_sign,
            "totRcptNo": counter, "vsdcRcptPbctDate": _now(),
            "sdcId": dev["sdc_id"], "mrcNo": dev["mrc_no"],
        }
        conn.execute(
            "INSERT INTO sales VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tin, bhf, body["invcNo"], payload_hash, json.dumps(body), json.dumps(receipt), rcpt_sign),
        )
        conn.commit()
        return _envelope("000", "It is succeeded", receipt)

    HANDLERS = {
        "selectInitOsdcInfo": init_device,
        "selectCodeList": code_list,
        "selectCustomer": select_customer,
        "saveItem": save_item,
        "selectItemList": select_items,
        "saveTrnsSalesOsdc": save_sale,
    }

    # ---- public verification page (what the invoice QR code opens) ----

    @app.get("/verify", response_class=HTMLResponse)
    def verify(Data: str = ""):
        tin, bhf, sign = Data[:11], Data[11:13], Data[13:]
        row = conn.execute(
            "SELECT s.*, t.name AS taxpayer FROM sales s JOIN taxpayers t ON t.pin = s.tin "
            "WHERE s.tin = ? AND s.bhf_id = ? AND s.rcpt_sign = ?", (tin, bhf, sign)
        ).fetchone()
        return HTMLResponse(_verify_page(row))

    return app


def _verify_page(row) -> str:
    if row is None:
        body = """<div class="bad">✕ No eTIMS invoice matches this code.</div>
                  <p>The invoice may be forged or altered. Do not claim input VAT on it.</p>"""
    else:
        p, r = json.loads(row["payload"]), json.loads(row["receipt"])
        kind = "Credit note" if p["rcptTyCd"] == "R" else "Tax invoice"
        dt = datetime.strptime(r["vsdcRcptPbctDate"], "%Y%m%d%H%M%S").strftime("%d %b %Y %H:%M:%S")
        fields = [
            ("Document", kind), ("Seller", row["taxpayer"]), ("Seller PIN", row["tin"]),
            ("Branch", row["bhf_id"]), ("Buyer PIN", p.get("custTin") or "—"),
            ("Buyer", p.get("custNm") or "—"), ("CU invoice no.", f"{r['sdcId']}/{r['rcptNo']}"),
            ("Date", dt), ("Taxable amount", f"KES {Decimal(str(p['totTaxblAmt'])):,.2f}"),
            ("Tax", f"KES {Decimal(str(p['totTaxAmt'])):,.2f}"), ("Total", f"KES {Decimal(str(p['totAmt'])):,.2f}"),
        ]
        rows = "".join(f"<tr><th>{escape(k)}</th><td>{escape(str(v))}</td></tr>" for k, v in fields)
        body = f'<div class="ok">✓ Valid eTIMS {kind.lower()}</div><table>{rows}</table>'
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>eTIMS Invoice Check (mock)</title>
<style>body{{font-family:system-ui,sans-serif;background:#f3f5f7;margin:0;padding:24px;color:#1b2430}}
.card{{max-width:520px;margin:auto;background:#fff;border-radius:12px;padding:24px;box-shadow:0 2px 10px #0001}}
h1{{font-size:18px;margin:0 0 4px}} .sub{{color:#6b7684;font-size:13px;margin-bottom:18px}}
.ok,.bad{{padding:12px 14px;border-radius:8px;font-weight:600;margin-bottom:16px}}
.ok{{background:#e6f6ec;color:#16723c}} .bad{{background:#fdeaea;color:#a12020}}
table{{width:100%;border-collapse:collapse;font-size:14px}} th{{text-align:left;color:#6b7684;font-weight:500;padding:6px 0;width:45%}}
td{{padding:6px 0}} tr+tr{{border-top:1px solid #eef0f3}}</style></head>
<body><div class="card"><h1>Invoice verification</h1>
<div class="sub">Mock of the KRA eTIMS invoice checker (demo only)</div>{body}</div></body></html>"""
