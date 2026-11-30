"""Web UI + eTIMS middleware. The mock KRA API is mounted at /kra."""
import asyncio
import contextlib
import json
from datetime import date, datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode

import httpx
import qrcode
import qrcode.image.svg
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from . import config, services, tax
from .db import connect, init_db
from .etims_client import EtimsClient
from .kra_mock import create_kra_app
from .services import ServiceError

HERE = Path(__file__).resolve().parent


def create_app(data_dir: Optional[Path] = None, in_process_kra: bool = False,
               kra_base_url: Optional[str] = None, run_retry_worker: bool = True) -> FastAPI:
    """in_process_kra=True calls the mock KRA through an ASGI transport instead of the network (used by tests)."""
    data_dir = Path(data_dir) if data_dir else config.DATA_DIR
    conn = connect(data_dir / config.APP_DB.name)
    init_db(conn)
    kra_app = create_kra_app(data_dir / config.KRA_DB.name, latency_seconds=0 if in_process_kra else 0.25)
    kra_transport = None
    if in_process_kra:
        kra_transport = httpx.ASGITransport(app=kra_app)
        kra_base_url = "http://kra-mock/etims-api"

    def client() -> EtimsClient:
        return EtimsClient(kra_base_url or config.KRA_BASE_URL, config.COMPANY["tin"],
                           transport=kra_transport, logger=services.make_logger(conn))

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        if run_retry_worker:
            async def worker():
                while True:
                    await asyncio.sleep(config.RETRY_INTERVAL_SECONDS)
                    if conn.execute("SELECT 1 FROM invoices WHERE status = 'QUEUED' LIMIT 1").fetchone():
                        with contextlib.suppress(Exception):
                            await services.retry_queue(conn, client())
            task = asyncio.create_task(worker())
        yield
        if task:
            task.cancel()

    # FastAPI's own Swagger UI is moved to /api-docs so /docs can hold the project documentation.
    app = FastAPI(title="eTIMS Integration Demo", lifespan=lifespan, docs_url="/api-docs", redoc_url=None)
    app.state.conn = conn
    app.mount("/kra", kra_app)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    templates = Jinja2Templates(directory=HERE / "templates")
    env = templates.env
    env.filters["money"] = lambda v: f"{float(v or 0):,.2f}"
    env.filters["qty"] = lambda v: f"{float(v):g}"
    env.filters["kradt"] = lambda s: datetime.strptime(s, "%Y%m%d%H%M%S").strftime("%d %b %Y %H:%M:%S") if s else ""
    env.filters["isodt"] = lambda s: datetime.fromisoformat(s).strftime("%d %b %Y %H:%M") if s else ""
    env.globals.update(company=config.COMPANY, TAX_TYPES=tax.TAX_TYPES, PAYMENT_TYPES=tax.PAYMENT_TYPES,
                       REFUND_REASONS=tax.REFUND_REASONS, kra_base_url=kra_base_url or config.KRA_BASE_URL)

    def outage_on() -> bool:
        row = kra_app.state.conn.execute("SELECT value FROM state WHERE key = 'outage'").fetchone()
        return bool(row and row["value"] == "1")

    def render(request: Request, name: str, **ctx):
        queued = conn.execute("SELECT COUNT(*) FROM invoices WHERE status = 'QUEUED'").fetchone()[0]
        return templates.TemplateResponse(request, name, {
            "msg": request.query_params.get("msg"), "kind": request.query_params.get("kind", "ok"),
            "nav_queued": queued, "outage": outage_on(), **ctx,
        })

    def back(url: str, msg: str = "", kind: str = "ok") -> RedirectResponse:
        if msg:
            url += ("&" if "?" in url else "?") + urlencode({"msg": msg, "kind": kind})
        return RedirectResponse(url, status_code=303)

    def branches():
        return conn.execute("SELECT * FROM branches ORDER BY bhf_id").fetchall()

    def first_ready_branch() -> str:
        row = conn.execute("SELECT bhf_id FROM branches WHERE cmc_key IS NOT NULL ORDER BY bhf_id").fetchone()
        return row["bhf_id"] if row else "00"

    # ------------------------------------------------------------ dashboard

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        today = date.today().isoformat()
        stats = conn.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN doc_type='INVOICE' THEN tot_amt ELSE -tot_amt END), 0) AS sales,
                 COALESCE(SUM(CASE WHEN doc_type='INVOICE' THEN tot_tax_amt ELSE -tot_tax_amt END), 0) AS vat,
                 COUNT(*) AS docs
               FROM invoices WHERE status = 'VALIDATED' AND created_at LIKE ?""", (today + "%",)
        ).fetchone()
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM invoices GROUP BY status").fetchall())
        setup = {
            "branches": conn.execute("SELECT COUNT(*) FROM branches WHERE cmc_key IS NOT NULL").fetchone()[0],
            "branches_total": conn.execute("SELECT COUNT(*) FROM branches").fetchone()[0],
            "items": conn.execute("SELECT COUNT(*) FROM items WHERE kra_registered = 1").fetchone()[0],
            "items_total": conn.execute("SELECT COUNT(*) FROM items").fetchone()[0],
        }
        recent = conn.execute("SELECT * FROM invoices ORDER BY id DESC LIMIT 8").fetchall()
        return render(request, "dashboard.html", stats=stats, counts=counts, setup=setup, recent=recent)

    @app.post("/demo/outage")
    def toggle_outage(on: str = Form("0")):
        kra_app.state.conn.execute("INSERT OR REPLACE INTO state VALUES ('outage', ?)", ("1" if on == "1" else "0",))
        kra_app.state.conn.commit()
        return back("/", "KRA outage simulation ON: new invoices will queue." if on == "1"
                    else "KRA is back online. Queued invoices will be retried.", "warn" if on == "1" else "ok")

    @app.post("/queue/retry")
    async def retry_now():
        sent, still = await services.retry_queue(conn, client())
        if still:
            return back("/invoices?status=QUEUED", f"Sent {sent}; {still} still queued. KRA is unreachable.", "warn")
        return back("/invoices", f"Queue cleared: {sent} invoice(s) validated by KRA.")

    # ------------------------------------------------------------ branches

    @app.get("/branches", response_class=HTMLResponse)
    def branches_page(request: Request):
        return render(request, "branches.html", branches=branches())

    @app.post("/branches/{bhf_id}/init")
    async def branch_init(bhf_id: str):
        try:
            await services.init_device(conn, client(), bhf_id)
        except ServiceError as e:
            return back("/branches", str(e), "error")
        return back("/branches", f"Branch {bhf_id} initialized. KRA issued a communication key (cmcKey).")

    @app.post("/setup/quick")
    async def quick_setup(next: str = Form("/")):
        """Demo shortcut: initialize every branch device and register every item with KRA."""
        target = next if next.startswith("/") and not next.startswith("//") else "/"
        try:
            for b in conn.execute("SELECT bhf_id FROM branches WHERE cmc_key IS NULL").fetchall():
                await services.init_device(conn, client(), b["bhf_id"])
            for i in conn.execute("SELECT id FROM items WHERE kra_registered = 0").fetchall():
                await services.register_item(conn, client(), i["id"], first_ready_branch())
        except ServiceError as e:
            return back(target, str(e), "error")
        return back(target, "All branches are connected to KRA and all items are registered. Ready to invoice.")

    # ------------------------------------------------------------ items

    @app.get("/items", response_class=HTMLResponse)
    def items_page(request: Request):
        items = conn.execute("SELECT * FROM items ORDER BY category, name").fetchall()
        return render(request, "items.html", items=items)

    @app.post("/items/{item_id}/register")
    async def item_register(item_id: int):
        try:
            await services.register_item(conn, client(), item_id, first_ready_branch())
        except ServiceError as e:
            return back("/items", str(e), "error")
        return back("/items", "Item registered with KRA.")

    @app.post("/items/register-all")
    async def items_register_all():
        ids = [r["id"] for r in conn.execute("SELECT id FROM items WHERE kra_registered = 0")]
        try:
            for i in ids:
                await services.register_item(conn, client(), i, first_ready_branch())
        except ServiceError as e:
            return back("/items", str(e), "error")
        return back("/items", f"Registered {len(ids)} item(s) with KRA.")

    @app.post("/items")
    def item_create(name: str = Form(...), category: str = Form(...), item_type: str = Form("2"),
                    pkg_unit_cd: str = Form("NT"), item_cls_cd: str = Form(...),
                    unit_price: float = Form(...), tax_ty_cd: str = Form("B")):
        if tax_ty_cd not in tax.TAX_TYPES or item_type not in ("1", "2", "3"):
            return back("/items", "Invalid tax type or item type.", "error")
        n = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] + 1
        item_cd = f"KE{item_type}{pkg_unit_cd.upper()[:2]}U{n:07d}"
        conn.execute(
            """INSERT INTO items (item_cd, item_cls_cd, name, category, pkg_unit_cd, qty_unit_cd, unit_price, tax_ty_cd)
               VALUES (?, ?, ?, ?, ?, 'U', ?, ?)""",
            (item_cd, item_cls_cd.strip(), name.strip(), category.strip(), pkg_unit_cd.upper()[:2], unit_price, tax_ty_cd),
        )
        conn.commit()
        return back("/items", f"Created {item_cd}. Register it with KRA before selling it.")

    # ------------------------------------------------------------ customers

    @app.get("/customers", response_class=HTMLResponse)
    def customers_page(request: Request):
        rows = conn.execute("SELECT * FROM customers ORDER BY name").fetchall()
        return render(request, "customers.html", customers=rows)

    @app.post("/customers/lookup")
    async def customer_lookup(pin: str = Form(...)):
        try:
            name = await services.lookup_pin(conn, client(), pin, first_ready_branch())
        except ServiceError as e:
            return JSONResponse({"ok": False, "error": str(e)})
        if name is None:
            return JSONResponse({"ok": False, "error": "KRA has no taxpayer with this PIN."})
        return JSONResponse({"ok": True, "name": name})

    @app.post("/customers")
    async def customer_create(pin: str = Form(""), name: str = Form(...), phone: str = Form(""),
                              email: str = Form(""), address: str = Form("")):
        pin = pin.strip().upper() or None
        verified = 0
        if pin:
            try:
                kra_name = await services.lookup_pin(conn, client(), pin, first_ready_branch())
            except ServiceError as e:
                return back("/customers", str(e), "error")
            if kra_name is None:
                return back("/customers", f"{pin} is not a valid KRA PIN. Customer not saved.", "error")
            verified = 1
        try:
            conn.execute("INSERT INTO customers (pin, name, phone, email, address, kra_verified) VALUES (?, ?, ?, ?, ?, ?)",
                         (pin, name.strip(), phone, email, address, verified))
            conn.commit()
        except Exception:
            return back("/customers", "A customer with that PIN already exists.", "error")
        return back("/customers", f"Saved {name}." + (" PIN verified with KRA." if verified else ""))

    @app.post("/customers/{cid}/verify")
    async def customer_verify(cid: int):
        c = conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone()
        try:
            kra_name = await services.lookup_pin(conn, client(), c["pin"], first_ready_branch())
        except ServiceError as e:
            return back("/customers", str(e), "error")
        if kra_name is None:
            return back("/customers", f"KRA has no taxpayer with PIN {c['pin']}.", "error")
        conn.execute("UPDATE customers SET kra_verified = 1 WHERE id = ?", (cid,))
        conn.commit()
        return back("/customers", f"{c['pin']} is registered to {kra_name}.")

    # ------------------------------------------------------------ invoices

    @app.get("/invoices", response_class=HTMLResponse)
    def invoices_page(request: Request, status: str = ""):
        q, args = "SELECT * FROM invoices", ()
        if status:
            q, args = q + " WHERE status = ?", (status,)
        rows = conn.execute(q + " ORDER BY id DESC LIMIT 200", args).fetchall()
        return render(request, "invoices.html", invoices=rows, status=status)

    @app.get("/invoices/new", response_class=HTMLResponse)
    def invoice_new(request: Request):
        items = conn.execute("SELECT * FROM items ORDER BY category, name").fetchall()
        customers = conn.execute("SELECT * FROM customers ORDER BY name").fetchall()
        items_json = json.dumps({i["id"]: {"name": i["name"], "price": i["unit_price"], "tax": i["tax_ty_cd"],
                                           "registered": bool(i["kra_registered"])} for i in items})
        all_branches = branches()
        return render(request, "invoice_new.html", items=items, customers=customers, branches=all_branches,
                      items_json=Markup(items_json),
                      ready_branches=sum(1 for b in all_branches if b["cmc_key"]),
                      registered_items=sum(1 for i in items if i["kra_registered"]))

    @app.post("/invoices")
    async def invoice_create(request: Request):
        form = await request.form()
        lines = []
        for item_id, qty, prc, dc in zip(form.getlist("item_id"), form.getlist("qty"),
                                          form.getlist("prc"), form.getlist("dc_rt")):
            if not item_id:
                continue
            try:
                lines.append({"item_id": int(item_id), "qty": float(qty), "prc": float(prc), "dc_rt": float(dc or 0)})
            except ValueError:
                return back("/invoices/new", "Quantities and prices must be numbers.", "error")
        try:
            invoice_id = services.create_invoice(
                conn, bhf_id=form.get("bhf_id", "00"),
                customer_id=int(form["customer_id"]) if form.get("customer_id") else None,
                walk_in_name=form.get("walk_in_name", ""), pmt_ty_cd=form.get("pmt_ty_cd", ""), items=lines)
        except ServiceError as e:
            return back("/invoices/new", str(e), "error")
        inv = await services.submit_invoice(conn, client(), invoice_id)
        return back(f"/invoices/{invoice_id}", *_status_msg(inv))

    @app.get("/invoices/{invoice_id}", response_class=HTMLResponse)
    def invoice_view(request: Request, invoice_id: int):
        try:
            inv = services.get_invoice(conn, invoice_id)
        except ServiceError:
            return back("/invoices", "Invoice not found.", "error")
        lines = services.get_lines(conn, invoice_id)
        breakdown = tax.summarize([{"taxTyCd": l["tax_ty_cd"], "taxblAmt": l["taxbl_amt"], "taxAmt": l["tax_amt"]}
                                   for l in lines])
        qr_svg, vurl = None, None
        if inv["status"] == "VALIDATED":
            vurl = services.verify_url(inv)
            img = qrcode.make(vurl, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=1)
            qr_svg = Markup(img.to_string(encoding="unicode"))
        org = services.get_invoice(conn, inv["org_invoice_id"]) if inv["org_invoice_id"] else None
        credit_notes = conn.execute("SELECT * FROM invoices WHERE org_invoice_id = ? ORDER BY id", (invoice_id,)).fetchall()
        customer = conn.execute("SELECT * FROM customers WHERE id = ?", (inv["customer_id"],)).fetchone() \
            if inv["customer_id"] else None
        return render(request, "invoice_view.html", inv=inv, lines=lines, breakdown=breakdown, qr_svg=qr_svg,
                      verify_url=vurl, branch=services.get_branch(conn, inv["bhf_id"]), org=org,
                      credit_notes=credit_notes, customer=customer,
                      payload=json.dumps(json.loads(inv["payload_json"]), indent=2) if inv["payload_json"] else None)

    @app.post("/invoices/{invoice_id}/submit")
    async def invoice_submit(invoice_id: int):
        inv = await services.submit_invoice(conn, client(), invoice_id)
        return back(f"/invoices/{invoice_id}", *_status_msg(inv))

    @app.get("/invoices/{invoice_id}/credit-note", response_class=HTMLResponse)
    def credit_note_form(request: Request, invoice_id: int):
        inv = services.get_invoice(conn, invoice_id)
        return render(request, "credit_note.html", inv=inv, lines=services.get_lines(conn, invoice_id),
                      credited=services.credited_quantities(conn, invoice_id))

    @app.post("/invoices/{invoice_id}/credit-note")
    async def credit_note_create(request: Request, invoice_id: int):
        form = await request.form()
        quantities = {}
        for key, val in form.items():
            if key.startswith("qty_") and val:
                try:
                    quantities[int(key[4:])] = float(val)
                except ValueError:
                    return back(f"/invoices/{invoice_id}/credit-note", "Quantities must be numbers.", "error")
        try:
            cn_id = services.create_credit_note(conn, invoice_id, quantities, form.get("reason", ""))
        except ServiceError as e:
            return back(f"/invoices/{invoice_id}/credit-note", str(e), "error")
        inv = await services.submit_invoice(conn, client(), cn_id)
        return back(f"/invoices/{cn_id}", *_status_msg(inv))

    # ------------------------------------------------------------ documentation

    @app.get("/docs", include_in_schema=False)
    def docs_index():
        return RedirectResponse("/docs/architecture", status_code=307)

    @app.get("/docs/architecture", response_class=HTMLResponse)
    def docs_architecture(request: Request):
        return render(request, "docs_architecture.html", retry_seconds=config.RETRY_INTERVAL_SECONDS,
                      verify_url=config.KRA_VERIFY_URL)

    @app.get("/docs/interview", response_class=HTMLResponse)
    def docs_interview(request: Request):
        return render(request, "docs_interview.html")

    # ------------------------------------------------------------ API log

    @app.get("/api-log", response_class=HTMLResponse)
    def api_log(request: Request, id: Optional[int] = None):
        rows = conn.execute("SELECT id, ts, endpoint, bhf_id, http_status, result_cd, result_msg, duration_ms "
                            "FROM api_log ORDER BY id DESC LIMIT 100").fetchall()
        selected = None
        if id or rows:
            selected = conn.execute("SELECT * FROM api_log WHERE id = ?", (id or rows[0]["id"],)).fetchone()
        return render(request, "api_log.html", rows=rows, selected=selected)

    return app


def _status_msg(inv) -> tuple[str, str]:
    doc = "Credit note" if inv["doc_type"] == "CREDIT_NOTE" else "Invoice"
    if inv["status"] == "VALIDATED":
        return f"{doc} validated by KRA. CU invoice no. {inv['sdc_id']}/{inv['rcpt_no']}.", "ok"
    if inv["status"] == "QUEUED":
        return f"KRA is unreachable. {doc} queued and will be sent automatically.", "warn"
    return f"KRA rejected the {doc.lower()}: {inv['error']}", "error"


app = create_app()
