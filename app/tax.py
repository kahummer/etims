"""VAT maths for eTIMS.

Prices are VAT-inclusive (normal for Kenyan B2B/B2C price lists). Following the
OSCU spec samples, ``taxblAmt`` is the tax-inclusive taxable amount and
``taxAmt`` is the tax portion contained in it:  tax = taxbl * rate / (100 + rate).
Tax is computed and rounded per line, and header totals are the exact sum of
the lines; KRA rejects invoices whose header does not match the lines.
"""
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")

# code -> (label, rate %)
TAX_TYPES = {
    "A": ("Exempt", 0),
    "B": ("VAT 16%", 16),
    "C": ("Zero-rated 0%", 0),
    "D": ("Non-VAT", 0),
    "E": ("VAT 8%", 8),
}

PAYMENT_TYPES = {
    "01": "Cash",
    "02": "Credit",
    "03": "Cash/Credit",
    "04": "Bank cheque",
    "05": "Debit & credit card",
    "06": "Mobile money",
    "07": "Other",
}

REFUND_REASONS = {
    "01": "Missing quantity",
    "02": "Missing data",
    "03": "Damaged",
    "04": "Wasted",
    "05": "Raw material shortage",
    "06": "Refund",
    "07": "Wrong customer PIN",
    "08": "Wrong customer name",
    "09": "Wrong amount/price",
    "10": "Wrong quantity",
    "11": "Wrong item(s)",
    "12": "Wrong tax type",
    "13": "Other reason",
}


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, ROUND_HALF_UP)


def tax_rate(tax_ty_cd: str) -> Decimal:
    if tax_ty_cd not in TAX_TYPES:
        raise ValueError(f"Unknown tax type {tax_ty_cd!r}")
    return Decimal(TAX_TYPES[tax_ty_cd][1])


def compute_line(qty, prc, tax_ty_cd: str, dc_rt=0) -> dict:
    """Return the eTIMS amount fields for one invoice line."""
    qty = Decimal(str(qty))
    prc = Decimal(str(prc))
    dc_rt = Decimal(str(dc_rt or 0))
    if qty <= 0:
        raise ValueError("Quantity must be positive")
    if prc < 0:
        raise ValueError("Price cannot be negative")
    if not (0 <= dc_rt <= 100):
        raise ValueError("Discount must be between 0 and 100%")

    rate = tax_rate(tax_ty_cd)
    sply_amt = money(qty * prc)
    dc_amt = money(sply_amt * dc_rt / 100)
    taxbl_amt = sply_amt - dc_amt
    tax_amt = money(taxbl_amt * rate / (100 + rate))
    return {
        "qty": qty,
        "prc": money(prc),
        "splyAmt": sply_amt,
        "dcRt": dc_rt,
        "dcAmt": dc_amt,
        "taxTyCd": tax_ty_cd,
        "taxblAmt": taxbl_amt,
        "taxAmt": tax_amt,
        "totAmt": taxbl_amt,
    }


def summarize(lines: list[dict]) -> dict:
    """Header totals per tax category (taxblAmtA..E, taxAmtA..E, taxRtA..E) and grand totals."""
    out: dict = {}
    for code in TAX_TYPES:
        out[f"taxblAmt{code}"] = Decimal("0.00")
        out[f"taxAmt{code}"] = Decimal("0.00")
        out[f"taxRt{code}"] = tax_rate(code)
    for line in lines:
        code = line["taxTyCd"]
        out[f"taxblAmt{code}"] += Decimal(str(line["taxblAmt"]))
        out[f"taxAmt{code}"] += Decimal(str(line["taxAmt"]))
    out["totTaxblAmt"] = sum((out[f"taxblAmt{c}"] for c in TAX_TYPES), Decimal("0.00"))
    out["totTaxAmt"] = sum((out[f"taxAmt{c}"] for c in TAX_TYPES), Decimal("0.00"))
    out["totAmt"] = out["totTaxblAmt"]
    return out
