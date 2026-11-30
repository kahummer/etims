"""Business logic: device init, item registration, invoicing, credit notes, retry queue."""
import json
import sqlite3
from datetime import datetime
from typing import Optional

from . import tax
from .config import COMPANY, KRA_VERIFY_URL
from .etims_client import EtimsClient, KRARejected, KRAUnavailable


class ServiceError(Exception):
    pass


def make_logger(conn: sqlite3.Connection):
    def log(**row):
        cols = ", ".join(row)
        conn.execute(f"INSERT INTO api_log ({cols}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
        conn.commit()
    return log


def get_branch(conn, bhf_id: str) -> sqlite3.Row:
    b = conn.execute("SELECT * FROM branches WHERE bhf_id = ?", (bhf_id,)).fetchone()
    if b is None:
        raise ServiceError(f"Unknown branch {bhf_id}")
    return b


def require_initialized(conn, bhf_id: str) -> sqlite3.Row:
    b = get_branch(conn, bhf_id)
    if not b["cmc_key"]:
        raise ServiceError(f"Branch {b['name']} has no eTIMS device yet. Initialize it on the Branches page.")
    return b


# ---------------------------------------------------------------- devices

async def init_device(conn, client: EtimsClient, bhf_id: str) -> None:
    b = get_branch(conn, bhf_id)
    try:
        data = await client.call("selectInitOsdcInfo",
                                 {"tin": client.tin, "bhfId": bhf_id, "dvcSrlNo": b["device_serial"]}, bhf_id)
    except KRARejected as e:
        raise ServiceError(f"KRA refused device initialization: {e.msg}") from e
    except KRAUnavailable as e:
        raise ServiceError(str(e)) from e
    info = data["info"]
    conn.execute(
        "UPDATE branches SET cmc_key = ?, sdc_id = ?, mrc_no = ?, initialized_at = ? WHERE bhf_id = ?",
        (info["cmcKey"], info["sdcId"], info["mrcNo"], datetime.now().isoformat(timespec="seconds"), bhf_id),
    )
    conn.commit()


# ---------------------------------------------------------------- items

def item_payload(item: sqlite3.Row) -> dict:
    return {
        "itemCd": item["item_cd"], "itemClsCd": item["item_cls_cd"],
        "itemTyCd": item["item_cd"][2], "itemNm": item["name"], "itemStdNm": None,
        "orgnNatCd": "KE", "pkgUnitCd": item["pkg_unit_cd"], "qtyUnitCd": item["qty_unit_cd"],
        "taxTyCd": item["tax_ty_cd"], "btchNo": None, "bcd": None,
        "dftPrc": float(item["unit_price"]), "grpPrcL1": None, "addInfo": None,
        "sftyQty": None, "isrcAplcbYn": "N", "useYn": "Y",
        "regrId": "erp", "regrNm": "ERP Integration", "modrId": "erp", "modrNm": "ERP Integration",
    }


async def register_item(conn, client: EtimsClient, item_id: int, bhf_id: str = "00") -> None:
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        raise ServiceError("Item not found")
    b = require_initialized(conn, bhf_id)
    try:
        await client.call("saveItem", item_payload(item), bhf_id, b["cmc_key"])
    except (KRARejected, KRAUnavailable) as e:
        raise ServiceError(f"Could not register {item['name']}: {e}") from e
    conn.execute("UPDATE items SET kra_registered = 1, registered_at = ? WHERE id = ?",
                 (datetime.now().isoformat(timespec="seconds"), item_id))
    conn.commit()


# ---------------------------------------------------------------- customers

async def lookup_pin(conn, client: EtimsClient, pin: str, bhf_id: str = "00") -> Optional[str]:
    """Returns the registered taxpayer name for a PIN, or None if KRA has no such PIN."""
    b = require_initialized(conn, bhf_id)
    try:
        data = await client.call("selectCustomer", {"custmTin": pin.strip().upper()}, bhf_id, b["cmc_key"])
    except KRARejected as e:
        if e.code == "001":
            return None
        raise ServiceError(str(e)) from e
    except KRAUnavailable as e:
        raise ServiceError(str(e)) from e
    return data["custList"][0]["taxprNm"]


# ---------------------------------------------------------------- invoices

def _next_invc_no(conn, bhf_id: str) -> int:
    n = conn.execute("SELECT next_invc_no FROM branches WHERE bhf_id = ?", (bhf_id,)).fetchone()[0]
    conn.execute("UPDATE branches SET next_invc_no = ? WHERE bhf_id = ?", (n + 1, bhf_id))
    return n


def _insert_document(conn, *, bhf_id, doc_type, cust_pin, cust_name, customer_id, pmt_ty_cd,
                     lines: list[dict], org_invoice_id=None, refund_reason=None) -> int:
    if not lines:
        raise ServiceError("Add at least one line.")
    summary = tax.summarize(lines)
    invc_no = _next_invc_no(conn, bhf_id)
    prefix = "CN" if doc_type == "CREDIT_NOTE" else "INV"
    now = datetime.now()
    cur = conn.execute(
        """INSERT INTO invoices (bhf_id, invc_no, trd_invc_no, doc_type, org_invoice_id, refund_reason,
               customer_id, cust_pin, cust_name, pmt_ty_cd, status, created_at, cfm_dt,
               tot_taxbl_amt, tot_tax_amt, tot_amt)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?)""",
        (bhf_id, invc_no, f"{prefix}-{bhf_id}-{invc_no:06d}", doc_type, org_invoice_id, refund_reason,
         customer_id, cust_pin, cust_name, pmt_ty_cd, now.isoformat(timespec="seconds"),
         now.strftime("%Y%m%d%H%M%S"), float(summary["totTaxblAmt"]), float(summary["totTaxAmt"]),
         float(summary["totAmt"])),
    )
    invoice_id = cur.lastrowid
    for seq, l in enumerate(lines, start=1):
        conn.execute(
            """INSERT INTO invoice_lines (invoice_id, seq, item_cd, item_cls_cd, name, pkg_unit_cd, qty_unit_cd,
                   qty, prc, sply_amt, dc_rt, dc_amt, tax_ty_cd, taxbl_amt, tax_amt, tot_amt, org_seq)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (invoice_id, seq, l["itemCd"], l["itemClsCd"], l["itemNm"], l["pkgUnitCd"], l["qtyUnitCd"],
             float(l["qty"]), float(l["prc"]), float(l["splyAmt"]), float(l["dcRt"]), float(l["dcAmt"]),
             l["taxTyCd"], float(l["taxblAmt"]), float(l["taxAmt"]), float(l["totAmt"]), l.get("orgSeq")),
        )
    conn.commit()
    return invoice_id


def create_invoice(conn, *, bhf_id: str, customer_id: Optional[int], walk_in_name: str,
                   pmt_ty_cd: str, items: list[dict]) -> int:
    """items: [{item_id, qty, prc, dc_rt}] -> new PENDING invoice id."""
    require_initialized(conn, bhf_id)
    if pmt_ty_cd not in tax.PAYMENT_TYPES:
        raise ServiceError("Choose a payment type.")
    if customer_id:
        c = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
        if c is None:
            raise ServiceError("Customer not found")
        cust_pin, cust_name = c["pin"], c["name"]
    else:
        cust_pin, cust_name = None, (walk_in_name.strip() or "Walk-in customer")

    lines = []
    for it in items:
        item = conn.execute("SELECT * FROM items WHERE id = ?", (it["item_id"],)).fetchone()
        if item is None:
            raise ServiceError("Unknown item on invoice")
        if not item["kra_registered"]:
            raise ServiceError(f"{item['name']} is not registered with KRA yet (Items page).")
        try:
            amounts = tax.compute_line(it["qty"], it.get("prc", item["unit_price"]), item["tax_ty_cd"], it.get("dc_rt", 0))
        except ValueError as e:
            raise ServiceError(f"{item['name']}: {e}") from e
        lines.append({"itemCd": item["item_cd"], "itemClsCd": item["item_cls_cd"], "itemNm": item["name"],
                      "pkgUnitCd": item["pkg_unit_cd"], "qtyUnitCd": item["qty_unit_cd"], **amounts})
    return _insert_document(conn, bhf_id=bhf_id, doc_type="INVOICE", cust_pin=cust_pin, cust_name=cust_name,
                            customer_id=customer_id, pmt_ty_cd=pmt_ty_cd, lines=lines)


def create_credit_note(conn, invoice_id: int, quantities: dict[int, float], reason: str) -> int:
    """quantities: {line_seq: qty to credit}. Returns new PENDING credit note id."""
    inv = get_invoice(conn, invoice_id)
    if inv["doc_type"] != "INVOICE" or inv["status"] != "VALIDATED":
        raise ServiceError("Only KRA-validated invoices can be credited.")
    if reason not in tax.REFUND_REASONS:
        raise ServiceError("Choose a reason for the credit note.")
    already = credited_quantities(conn, invoice_id)
    lines = []
    for l in get_lines(conn, invoice_id):
        q = float(quantities.get(l["seq"], 0) or 0)
        if q <= 0:
            continue
        if q > l["qty"] - already.get(l["seq"], 0) + 1e-9:
            raise ServiceError(f"Cannot credit {q:g} × {l['name']}: only {l['qty'] - already.get(l['seq'], 0):g} left.")
        amounts = tax.compute_line(q, l["prc"], l["tax_ty_cd"], l["dc_rt"])
        lines.append({"itemCd": l["item_cd"], "itemClsCd": l["item_cls_cd"], "itemNm": l["name"],
                      "pkgUnitCd": l["pkg_unit_cd"], "qtyUnitCd": l["qty_unit_cd"], "orgSeq": l["seq"], **amounts})
    if not lines:
        raise ServiceError("Enter a quantity to credit on at least one line.")
    return _insert_document(conn, bhf_id=inv["bhf_id"], doc_type="CREDIT_NOTE", cust_pin=inv["cust_pin"],
                            cust_name=inv["cust_name"], customer_id=inv["customer_id"], pmt_ty_cd=inv["pmt_ty_cd"],
                            lines=lines, org_invoice_id=invoice_id, refund_reason=reason)


def credited_quantities(conn, invoice_id: int) -> dict[int, float]:
    """Quantity already credited per original line seq (ignores rejected credit notes)."""
    out: dict[int, float] = {}
    for cn in conn.execute("SELECT id FROM invoices WHERE org_invoice_id = ? AND status != 'REJECTED'", (invoice_id,)):
        for l in get_lines(conn, cn["id"]):
            out[l["org_seq"]] = out.get(l["org_seq"], 0) + l["qty"]
    return out


def get_invoice(conn, invoice_id: int) -> sqlite3.Row:
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if inv is None:
        raise ServiceError("Invoice not found")
    return inv


def get_lines(conn, invoice_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY seq", (invoice_id,)).fetchall()


def build_sale_payload(conn, invoice_id: int) -> dict:
    inv = get_invoice(conn, invoice_id)
    lines = get_lines(conn, invoice_id)
    is_cn = inv["doc_type"] == "CREDIT_NOTE"
    org_invc_no = 0
    if is_cn:
        org_invc_no = get_invoice(conn, inv["org_invoice_id"])["invc_no"]

    item_list = [{
        "itemSeq": l["seq"], "itemCd": l["item_cd"], "itemClsCd": l["item_cls_cd"], "itemNm": l["name"],
        "bcd": None, "pkgUnitCd": l["pkg_unit_cd"], "pkg": l["qty"], "qtyUnitCd": l["qty_unit_cd"],
        "qty": l["qty"], "prc": l["prc"], "splyAmt": l["sply_amt"], "dcRt": l["dc_rt"], "dcAmt": l["dc_amt"],
        "isrccCd": None, "isrccNm": None, "isrcRt": None, "isrcAmt": None,
        "taxTyCd": l["tax_ty_cd"], "taxblAmt": l["taxbl_amt"], "taxAmt": l["tax_amt"], "totAmt": l["tot_amt"],
    } for l in lines]
    summary = tax.summarize([{"taxTyCd": l["tax_ty_cd"], "taxblAmt": l["taxbl_amt"], "taxAmt": l["tax_amt"]}
                             for l in lines])
    payload = {
        "invcNo": inv["invc_no"], "orgInvcNo": org_invc_no, "trdInvcNo": inv["trd_invc_no"],
        "custTin": inv["cust_pin"], "custNm": inv["cust_name"],
        "salesTyCd": "N", "rcptTyCd": "R" if is_cn else "S", "pmtTyCd": inv["pmt_ty_cd"], "salesSttsCd": "02",
        "cfmDt": inv["cfm_dt"], "salesDt": inv["cfm_dt"][:8],
        "stockRlsDt": inv["cfm_dt"], "cnclReqDt": None, "cnclDt": None,
        "rfdDt": inv["cfm_dt"] if is_cn else None, "rfdRsnCd": inv["refund_reason"] if is_cn else None,
        "totItemCnt": len(item_list),
        **{k: float(v) for k, v in summary.items()},
        "prchrAcptcYn": "N", "remark": None,
        "regrId": "erp", "regrNm": "ERP Integration", "modrId": "erp", "modrNm": "ERP Integration",
        "receipt": {
            "custTin": inv["cust_pin"], "custMblNo": None, "rptNo": 1, "rcptPbctDt": inv["cfm_dt"],
            "trdeNm": COMPANY["name"], "adrs": get_branch(conn, inv["bhf_id"])["address"],
            "topMsg": COMPANY["name"], "btmMsg": "Thank you for your business", "prchrAcptcYn": "N",
        },
        "itemList": item_list,
    }
    return payload


async def submit_invoice(conn, client: EtimsClient, invoice_id: int) -> sqlite3.Row:
    """Send to KRA. Ends as VALIDATED, QUEUED (KRA unreachable, retried later) or REJECTED."""
    inv = get_invoice(conn, invoice_id)
    if inv["status"] == "VALIDATED":
        return inv
    b = require_initialized(conn, inv["bhf_id"])
    payload = json.loads(inv["payload_json"]) if inv["payload_json"] else build_sale_payload(conn, invoice_id)
    conn.execute("UPDATE invoices SET payload_json = ?, attempts = attempts + 1 WHERE id = ?",
                 (json.dumps(payload), invoice_id))
    conn.commit()
    try:
        r = await client.call("saveTrnsSalesOsdc", payload, inv["bhf_id"], b["cmc_key"])
    except KRAUnavailable as e:
        conn.execute("UPDATE invoices SET status = 'QUEUED', error = ? WHERE id = ?", (str(e), invoice_id))
    except KRARejected as e:
        conn.execute("UPDATE invoices SET status = 'REJECTED', error = ? WHERE id = ?", (str(e), invoice_id))
    else:
        conn.execute(
            """UPDATE invoices SET status = 'VALIDATED', error = NULL, rcpt_no = ?, tot_rcpt_no = ?,
                   intrl_data = ?, rcpt_sign = ?, sdc_id = ?, mrc_no = ?, kra_dt = ? WHERE id = ?""",
            (r["rcptNo"], r["totRcptNo"], r["intrlData"], r["rcptSign"], r["sdcId"], r["mrcNo"],
             r["vsdcRcptPbctDate"], invoice_id),
        )
    conn.commit()
    return get_invoice(conn, invoice_id)


async def retry_queue(conn, client: EtimsClient) -> tuple[int, int]:
    """Resend every QUEUED invoice (same invcNo and payload, so resends are safe). Returns (sent, still_queued)."""
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM invoices WHERE status = 'QUEUED' ORDER BY id")]
    sent = 0
    for i in ids:
        inv = await submit_invoice(conn, client, i)
        if inv["status"] == "QUEUED":
            break  # KRA still down: keep order, try again later
        sent += 1
    still = conn.execute("SELECT COUNT(*) FROM invoices WHERE status = 'QUEUED'").fetchone()[0]
    return sent, still


def verify_url(inv: sqlite3.Row) -> str:
    return f"{KRA_VERIFY_URL}?Data={COMPANY['tin']}{inv['bhf_id']}{inv['rcpt_sign']}"
