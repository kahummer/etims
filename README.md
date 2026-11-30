# eTIMS Integration Demo (Davis & Shirtliff)

A working demo of an ERP → KRA eTIMS integration: raise an invoice, have it validated and signed
by "KRA" in real time, and print a tax-compliant invoice with the Control Unit details and a QR
code that buyers can scan to verify it.

KRA is **simulated**: `app/kra_mock.py` copies the shape of the eTIMS OSCU API (endpoints,
`tin`/`bhfId`/`cmcKey` headers, `resultCd` envelope, validation rules). The app reaches it over
real HTTP, so moving to the KRA sandbox means changing one URL (see below).

## Setup

### Prerequisites

- Python 3.10 or newer (`python3 --version`)
- macOS, Linux, or Windows with WSL / Git Bash (for `run.sh`)
- No KRA account is needed: the app ships with a simulated KRA

### Quick start

```bash
git clone https://github.com/kahummer/etims.git && cd etims
./run.sh                # creates .venv, installs requirements, starts http://127.0.0.1:8000
```

Open <http://127.0.0.1:8000>. On the dashboard, click **Do steps 1 and 2 for me** to initialise
the branch devices and register the items, then raise an invoice.

### Manual setup (without run.sh)

```bash
python3 -m venv .venv
source .venv/bin/activate              # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

### Useful commands

| Command | What it does |
|---|---|
| `./run.sh` | Start on port 8000 (first run creates `.venv`) |
| `PORT=9000 ./run.sh` | Start on another port |
| `./run.sh --reset` | Delete `data/` (both SQLite databases) and start fresh |
| `.venv/bin/python -m pytest` | Run the test suite (tax maths + end-to-end flow against the mock) |

### Configuration

All settings are environment variables (see `app/config.py`):

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8000` | HTTP port |
| `KRA_BASE_URL` | `http://127.0.0.1:$PORT/kra/etims-api` | OSCU API base URL; point at the KRA sandbox to leave the mock |
| `KRA_VERIFY_URL` | `http://127.0.0.1:$PORT/kra/verify` | Base URL encoded in invoice QR codes |
| `COMPANY_TIN` | `P051100000D` (fictitious) | Seller PIN sent in the `tin` header |
| `RETRY_INTERVAL_SECONDS` | `20` | How often queued invoices are resent |
| `ETIMS_DATA_DIR` | `./data` | Where `erp.db` and `kra_mock.db` are stored |

### Troubleshooting

- **`Address already in use`**: another process has the port. Use `PORT=8001 ./run.sh`.
- **Dependency errors after changing Python version**: `rm -rf .venv && ./run.sh`.
- **Strange data or a half-finished demo**: `./run.sh --reset`.
- **QR code opens a page that won't load on your phone**: the default verify URL is `127.0.0.1`,
  which only works on the same machine. Set `KRA_VERIFY_URL` to your machine's LAN address.

## Documentation in the app

| Page | What's there |
|---|---|
| `/docs/architecture` | System context, module, sequence, lifecycle, data-model and production diagrams; OSCU API reference; failure handling; tax maths; configuration; glossary |
| `/docs/interview` | Interview prep for the Tax Systems Integration Developer role: requirement map, demo pitch, likely questions with answer pointers |
| `/kra/docs` | Swagger UI for the mock KRA OSCU API |
| `/api-docs` | Swagger UI for the app's own routes |

## Demo script (about 5 minutes)

1. **Branches & devices** → *Initialize device* for Nairobi HQ (and one more branch). KRA issues a
   `cmcKey`, CU serial number and MRC number. Click *Initialize* again: KRA refuses, because a
   device can only be installed once.
2. **Items** → *Register all with KRA*. Unregistered items can't be invoiced.
3. **Customers** → add PIN `P051555777R` and click *Look up* to see KRA return the registered name.
   Invalid PINs are refused.
4. **New invoice** → pick *Lakeview Hotel*, add a borehole pump (16% VAT), a solar panel (exempt)
   and installation. Totals and the per-category tax breakdown update live. Click
   *Validate with KRA & issue*.
5. The invoice page shows the compliant document: seller and buyer PINs, tax breakdown A–E, CU
   invoice number, internal data, receipt signature and QR code. *Print / Save PDF* gives the A4
   output. Click the QR code (or scan it) to open the KRA verification page.
6. *Issue credit note* → credit one unit as *Damaged*. It's validated as `rcptTyCd = R` and
   references the original invoice. Try crediting more than was sold: refused.
7. **Dashboard** → *Simulate KRA outage*, then raise another invoice. It's **queued** with a
   watermark ("not a valid tax invoice"). Restore the connection; within 20 seconds the background
   worker resends it with the same invoice number and it becomes valid.
8. **KRA API log** → every request and response, as a JSON audit trail.

## Layout

| File | What it does |
|---|---|
| `app/tax.py` | VAT-inclusive tax maths per line, A–E category totals, code tables |
| `app/etims_client.py` | HTTP client: headers, `resultCd` handling, retryable vs rejected errors, audit logging |
| `app/services.py` | Device init, item registration, PIN lookup, invoices, credit notes, retry queue, payload builder |
| `app/kra_mock.py` | The simulated KRA: OSCU endpoints, validation, receipt signing, QR verification page |
| `app/main.py` | FastAPI web UI and background retry worker |
| `app/templates/`, `app/static/` | Pages and styling (the invoice prints on A4); `docs_*.html` are the documentation pages |
| `tests/` | `test_tax.py` (VAT maths), `test_flow.py` (end-to-end through the web routes and mock KRA) |

Mock endpoints: `selectInitOsdcInfo`, `selectCodeList`, `selectCustomer`, `saveItem`,
`selectItemList`, `saveTrnsSalesOsdc`. Interactive docs are at `/kra/docs`.

## Moving to the real KRA sandbox

```bash
export KRA_BASE_URL=https://etims-api-sbx.kra.go.ke/etims-api
export KRA_VERIFY_URL=https://etims.kra.go.ke/common/link/etims/receipt/indexEtimsReceiptData
export COMPANY_TIN=<your sandbox PIN>
./run.sh --reset
```

Before relying on it, check these against the current KRA OSCU specification:

- **Field names and codes.** Non-`000` result codes in the mock are illustrative. Item
  classification codes, packaging/quantity unit codes and the tax types assigned to products are
  demo values. Pull the real ones from `selectCodeList` / `selectItemClsList`.
- **`taxblAmt` convention.** This demo follows the spec samples, where `taxblAmt` is the
  tax-inclusive amount and `taxAmt` is the tax inside it. Confirm this during sandbox testing.
- **Not implemented:** purchases (`selectTrnsPurchaseSalesList` / `insertTrnsPurchase`), imports,
  stock (`insertStockIO` / `saveStockMaster`), and branch users and insurance. Production needs
  these for full compliance.
- **Not production-grade:** single-process SQLite, no login, and `cmcKey` stored in plain text.
  In production, keep the key in a secrets store and run the retry worker as its own service.
