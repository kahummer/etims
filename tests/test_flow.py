"""End-to-end: UI routes -> middleware -> mock KRA, in-process."""
import json

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path, in_process_kra=True, run_retry_worker=False)


@pytest.fixture
def client(app):
    with TestClient(app, follow_redirects=False) as c:
        yield c


def setup_branch_and_items(client):
    r = client.post("/branches/00/init")
    assert "initialized" in r.headers["location"]
    r = client.post("/items/register-all")
    assert "kind=error" not in r.headers["location"]


def raise_invoice(client, item_ids=(1,), qty=1, customer_id="1", bhf="00"):
    data = {"bhf_id": bhf, "customer_id": customer_id, "walk_in_name": "", "pmt_ty_cd": "02",
            "item_id": [str(i) for i in item_ids], "qty": [str(qty)] * len(item_ids),
            "prc": [""] * len(item_ids), "dc_rt": ["0"] * len(item_ids)}
    # fill prices from the catalogue
    conn = client.app.state.conn
    data["prc"] = [str(conn.execute("SELECT unit_price FROM items WHERE id = ?", (i,)).fetchone()[0]) for i in item_ids]
    r = client.post("/invoices", data=data)
    assert r.status_code == 303
    return int(r.headers["location"].split("/invoices/")[1].split("?")[0]), r.headers["location"]


def test_device_can_only_be_initialized_once(client):
    client.post("/branches/00/init")
    r = client.post("/branches/00/init")
    assert "kind=error" in r.headers["location"]
    assert "installed" in r.headers["location"]


def test_invoice_requires_initialized_branch(client):
    r = client.post("/invoices", data={"bhf_id": "00", "pmt_ty_cd": "01", "item_id": "1", "qty": "1", "prc": "10", "dc_rt": "0"})
    assert "kind=error" in r.headers["location"]


def test_full_invoice_is_validated_and_printable(client):
    setup_branch_and_items(client)
    inv_id, loc = raise_invoice(client, item_ids=(1, 4, 9), qty=2)
    assert "validated" in loc

    inv = client.app.state.conn.execute("SELECT * FROM invoices WHERE id = ?", (inv_id,)).fetchone()
    assert inv["status"] == "VALIDATED"
    assert inv["rcpt_no"] == 1 and inv["sdc_id"].startswith("KRACU") and len(inv["rcpt_sign"]) == 16
    payload = json.loads(inv["payload_json"])
    assert payload["rcptTyCd"] == "S" and payload["custTin"] == "P051234567X"
    assert payload["totAmt"] == pytest.approx(2 * (98500 + 18900 + 3450))

    page = client.get(f"/invoices/{inv_id}").text
    for must in ("TAX INVOICE", "P051100000D", "P051234567X", "CU invoice no.", inv["intrl_data"], inv["rcpt_sign"], "<svg"):
        assert must in page

    verify = client.get(f"/kra/verify?Data=P051100000D00{inv['rcpt_sign']}").text
    assert "Valid eTIMS tax invoice" in verify
    assert "No eTIMS invoice" in client.get("/kra/verify?Data=P051100000D00FORGEDSIGNATURE0").text


def test_unregistered_item_cannot_be_invoiced(client):
    client.post("/branches/00/init")
    loc = client.post("/invoices", data={
        "bhf_id": "00", "pmt_ty_cd": "01", "item_id": "1", "qty": "1", "prc": "98500", "dc_rt": "0"}).headers["location"]
    assert "not+registered" in loc


def test_outage_queues_then_retry_validates_with_same_number(client):
    setup_branch_and_items(client)
    client.post("/demo/outage", data={"on": "1"})
    inv_id, loc = raise_invoice(client)
    assert "queued" in loc
    conn = client.app.state.conn
    assert conn.execute("SELECT status FROM invoices WHERE id = ?", (inv_id,)).fetchone()[0] == "QUEUED"

    client.post("/demo/outage", data={"on": "0"})
    r = client.post("/queue/retry")
    assert "Queue+cleared" in r.headers["location"]
    row = conn.execute("SELECT status, invc_no, attempts FROM invoices WHERE id = ?", (inv_id,)).fetchone()
    assert (row["status"], row["invc_no"], row["attempts"]) == ("VALIDATED", 1, 2)


def test_credit_note_references_original_and_cannot_exceed_it(client):
    setup_branch_and_items(client)
    inv_id, _ = raise_invoice(client, item_ids=(1,), qty=3)

    r = client.post(f"/invoices/{inv_id}/credit-note", data={"qty_1": "2", "reason": "03"})
    cn_id = int(r.headers["location"].split("/invoices/")[1].split("?")[0])
    conn = client.app.state.conn
    cn = conn.execute("SELECT * FROM invoices WHERE id = ?", (cn_id,)).fetchone()
    assert cn["status"] == "VALIDATED" and cn["doc_type"] == "CREDIT_NOTE"
    payload = json.loads(cn["payload_json"])
    assert payload["rcptTyCd"] == "R" and payload["orgInvcNo"] == 1 and payload["rfdRsnCd"] == "03"
    assert payload["totAmt"] == pytest.approx(2 * 98500)

    r = client.post(f"/invoices/{inv_id}/credit-note", data={"qty_1": "2", "reason": "03"})
    assert "kind=error" in r.headers["location"] and "only+1" in r.headers["location"]


def test_kra_rejects_tampered_totals(app, client):
    """Simulate a buggy ERP: header totals that don't match the lines are rejected by KRA."""
    setup_branch_and_items(client)
    conn = app.state.conn
    from app import services
    inv_id = services.create_invoice(conn, bhf_id="00", customer_id=None, walk_in_name="", pmt_ty_cd="01",
                                     items=[{"item_id": 2, "qty": 1, "prc": 42300}])
    payload = services.build_sale_payload(conn, inv_id)
    payload["totTaxAmt"] += 1
    conn.execute("UPDATE invoices SET payload_json = ? WHERE id = ?", (json.dumps(payload), inv_id))
    conn.commit()
    r = client.post(f"/invoices/{inv_id}/submit")
    assert "kind=error" in r.headers["location"]
    status, error = conn.execute("SELECT status, error FROM invoices WHERE id = ?", (inv_id,)).fetchone()
    assert status == "REJECTED" and "totTaxAmt" in error


def test_customer_pin_lookup(client):
    client.post("/branches/00/init")
    assert client.post("/customers/lookup", data={"pin": "P051555777R"}).json()["name"] == "RIFT VALLEY IRRIGATION SUPPLIES LTD"
    assert client.post("/customers/lookup", data={"pin": "P000000000X"}).json()["ok"] is False


def test_every_page_renders(client):
    setup_branch_and_items(client)
    raise_invoice(client)
    for path in ("/", "/invoices", "/invoices/new", "/items", "/customers", "/branches", "/api-log", "/invoices/1/credit-note"):
        assert client.get(path).status_code == 200, path


def test_quick_setup_enables_invoicing(client):
    assert "Connect to KRA before invoicing" in client.get("/invoices/new").text
    r = client.post("/setup/quick", data={"next": "/invoices/new"})
    assert r.headers["location"].startswith("/invoices/new?") and "kind=ok" in r.headers["location"]
    conn = client.app.state.conn
    assert conn.execute("SELECT COUNT(*) FROM branches WHERE cmc_key IS NULL").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM items WHERE kra_registered = 0").fetchone()[0] == 0
    page = client.get("/invoices/new").text
    assert "Connect to KRA before invoicing" not in page and "not initialized" not in page and "(not registered)" not in page
    _, loc = raise_invoice(client, bhf="03")
    assert "validated" in loc


def test_quick_setup_rejects_offsite_redirect(client):
    assert client.post("/setup/quick", data={"next": "//evil.example"}).headers["location"].startswith("/?")


def test_documentation_pages_render(client):
    r = client.get("/docs/architecture")
    assert r.status_code == 200
    assert r.text.count("<svg class=\"dg\"") == 6
    assert "saveTrnsSalesOsdc" in r.text
    r = client.get("/docs/interview")
    assert r.status_code == 200
    assert "OSCU and VSCU" in r.text
    assert client.get("/docs").headers["location"] == "/docs/architecture"
    assert client.get("/api-docs").status_code == 200
