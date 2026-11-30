"""Runtime configuration. Everything can be overridden with environment variables."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("ETIMS_DATA_DIR", BASE_DIR.parent / "data"))

APP_DB = DATA_DIR / "erp.db"          # the "ERP / middleware" side
KRA_DB = DATA_DIR / "kra_mock.db"     # the simulated KRA side

PORT = int(os.environ.get("PORT", "8000"))

# Point these at https://etims-api-sbx.kra.go.ke/etims-api once you have sandbox access.
KRA_BASE_URL = os.environ.get("KRA_BASE_URL", f"http://127.0.0.1:{PORT}/kra/etims-api")
# Real KRA QR codes link to https://etims.kra.go.ke/common/link/etims/receipt/indexEtimsReceiptData
KRA_VERIFY_URL = os.environ.get("KRA_VERIFY_URL", f"http://127.0.0.1:{PORT}/kra/verify")

# How often the background worker retries invoices queued while KRA was unreachable.
RETRY_INTERVAL_SECONDS = int(os.environ.get("RETRY_INTERVAL_SECONDS", "20"))

# Demo taxpayer. The PIN is fictitious.
COMPANY = {
    "tin": os.environ.get("COMPANY_TIN", "P051100000D"),
    "name": "Davis & Shirtliff Ltd",
    "address": "Industrial Area, Dundori Road, Nairobi",
    "phone": "+254 20 000 0000",
    "email": "invoices@example.co.ke",
}
