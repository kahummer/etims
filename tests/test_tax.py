from decimal import Decimal

import pytest

from app import tax


def test_vat_inclusive_line_splits_out_16_percent():
    line = tax.compute_line(1, 100000, "B")
    assert line["taxblAmt"] == Decimal("100000.00")
    assert line["taxAmt"] == Decimal("13793.10")
    assert line["totAmt"] == Decimal("100000.00")


def test_discount_applies_before_tax():
    line = tax.compute_line(2, 1000, "B", dc_rt=10)
    assert line["splyAmt"] == Decimal("2000.00")
    assert line["dcAmt"] == Decimal("200.00")
    assert line["taxblAmt"] == Decimal("1800.00")
    assert line["taxAmt"] == Decimal("248.28")


@pytest.mark.parametrize("code", ["A", "C", "D"])
def test_zero_tax_categories(code):
    assert tax.compute_line(3, 999.99, code)["taxAmt"] == Decimal("0.00")


def test_eight_percent():
    assert tax.compute_line(1, 108, "E")["taxAmt"] == Decimal("8.00")


def test_summary_sums_lines_by_category():
    lines = [tax.compute_line(1, 100000, "B"), tax.compute_line(2, 18900, "A"), tax.compute_line(1, 3450, "B")]
    s = tax.summarize(lines)
    assert s["taxblAmtB"] == Decimal("103450.00")
    assert s["taxAmtB"] == lines[0]["taxAmt"] + lines[2]["taxAmt"]
    assert s["taxblAmtA"] == Decimal("37800.00")
    assert s["totAmt"] == Decimal("141250.00")
    assert s["totTaxAmt"] == s["taxAmtB"]


@pytest.mark.parametrize("args", [(0, 10, "B"), (1, -5, "B"), (1, 10, "Z"), (1, 10, "B", 150)])
def test_invalid_lines_rejected(args):
    with pytest.raises(ValueError):
        tax.compute_line(*args)
