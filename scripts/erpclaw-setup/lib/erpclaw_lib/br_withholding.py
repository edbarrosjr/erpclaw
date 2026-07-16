"""Brazilian withholding tax (retenção na fonte) for AP service invoices.

A NFS-e received from a service provider is, accounting-wise, a purchase_invoice
(AP). The *tomador* (payer) must withhold and remit certain taxes at the source —
ISS retido, IRRF, PIS/COFINS/CSLL (CSRF) and INSS retido. Unlike an input tax
(a DEBIT you pay on top), a retention is a CREDIT to a "… a Recolher" liability
account that REDUCES the net paid to the supplier.

This module computes those retentions and returns balanced GL credit legs. The
submit hook in erpclaw-buying:
  1. credits each "… a Recolher" account (one leg per retention),
  2. reduces the Trade Payables credit to the net,
  3. records a tax_withholding_entry per retention (fiscal trail / guias).

Design: see docs/adr/ADR-BR-001-nfse-retencoes.md ("Modelo A"). A BR retention
reuses the existing tax_withholding_category / _group scaffolding — a category
whose category_code starts with 'BR-', with a current group carrying the rate and
the retention account. Nothing here commits; the caller owns the transaction.

NEVER commit inside these functions — the caller owns the transaction.
"""
import uuid
from decimal import Decimal

from erpclaw_lib.decimal_utils import to_decimal, round_currency


# category_code -> (label, default_rate_pct, default_account_name, default_threshold)
# Thresholds are base-value floors below which the retention is skipped (dispensa).
# IRRF/CSRF dispensa is legally framed as "retention <= R$ 10,00"; expressed here as
# the equivalent base value. All values are configurable per company at setup.
BR_RETENTIONS = {
    "BR-ISS": ("ISS Retido (ISSQN)", "5", "ISS a Recolher", "0"),
    "BR-IRRF": ("IRRF sobre Serviços", "1.5", "IRRF a Recolher", "666.67"),
    "BR-CSRF": ("PIS/COFINS/CSLL (CSRF)", "4.65", "PIS/COFINS/CSLL a Recolher", "215.06"),
    "BR-INSS": ("INSS Retido", "11", "INSS a Recolher", "0"),
}

# Federal retentions waived when the provider is a Simples Nacional optant.
_FEDERAL_CODES = {"BR-IRRF", "BR-CSRF", "BR-INSS"}

# Default set created by setup_br_retentions (INSS is opt-in: cessão de mão de obra
# only, so it is not created unless explicitly requested).
DEFAULT_SETUP_CODES = ("BR-ISS", "BR-IRRF", "BR-CSRF")


def is_br_withholding_configured(conn, company_id):
    """True if the company has at least one BR-* withholding category.

    This is the gate: when False, the submit hook is a complete no-op, so callers
    with no BR config keep their exact previous GL behaviour.
    """
    row = conn.execute(
        "SELECT 1 FROM tax_withholding_category "
        "WHERE company_id = ? AND category_code LIKE 'BR-%' LIMIT 1",
        (company_id,),
    ).fetchone()
    return row is not None


def _supplier_is_simples(conn, supplier_id):
    """Read the supplier's regime_tributario custom field; True if Simples Nacional.

    Tolerant of a DB where the custom_field_value table was never created — that
    just means "no regime recorded" → not Simples (apply all retentions).
    """
    try:
        row = conn.execute(
            "SELECT value FROM custom_field_value "
            "WHERE table_name = 'supplier' AND doc_id = ? AND field_name = 'regime_tributario'",
            (supplier_id,),
        ).fetchone()
    except Exception:
        return False
    if not row:
        return False
    val = (row["value"] if hasattr(row, "keys") else row[0]) or ""
    return str(val).strip().lower() in ("simples", "simples_nacional")


def _current_group(conn, category_id, posting_date):
    """Return the rate/account of the group in effect on posting_date, or None."""
    return conn.execute(
        "SELECT rate, account_id FROM tax_withholding_group "
        "WHERE category_id = ? AND effective_from <= ? "
        "AND (effective_to IS NULL OR effective_to >= ?) "
        "ORDER BY effective_from DESC LIMIT 1",
        (category_id, posting_date, posting_date),
    ).fetchone()


def compute_br_retentions(conn, company_id, supplier_id, base_amount, posting_date,
                          iss_retido=None):
    """Compute the BR retentions applicable to a service invoice.

    Args:
        base_amount: the service value the retentions apply on (pre-"add" taxes),
            as Decimal or str. Negative values are treated by absolute value.
        iss_retido: per-nota ISS-withheld flag. ISS retido is a MUNICIPAL, per-invoice
            decision, not a company-wide setting — so BR-ISS is only applied when this
            is not explicitly False. None (unknown, e.g. a hand-built bill) keeps the
            configured behaviour; False (an NFS-e marked não-retido) skips BR-ISS.

    Returns:
        list of dicts, one per applicable retention:
        {category_id, code, name, account_id, rate, amount}
        Empty if nothing applies. `amount` is always positive and rounded.
    """
    base = abs(to_decimal(base_amount))
    if base <= 0:
        return []

    is_simples = _supplier_is_simples(conn, supplier_id)

    cats = conn.execute(
        "SELECT id, name, category_code, single_threshold FROM tax_withholding_category "
        "WHERE company_id = ? AND category_code LIKE 'BR-%' "
        "ORDER BY category_code",
        (company_id,),
    ).fetchall()

    retentions = []
    for cat in cats:
        code = cat["category_code"]
        # Simples Nacional: federal retentions are waived.
        if is_simples and code in _FEDERAL_CODES:
            continue
        # ISS retido is a per-nota municipal decision: skip BR-ISS when the invoice
        # is explicitly marked não-retido (iss_retido is False).
        if code == "BR-ISS" and iss_retido is False:
            continue

        grp = _current_group(conn, cat["id"], posting_date)
        if not grp:
            continue  # category configured but no rate/account in effect

        threshold = to_decimal(cat["single_threshold"] or "0")
        if base < threshold:
            continue  # dispensa (below the retention floor)

        rate = to_decimal(grp["rate"])
        amount = round_currency(base * rate / Decimal("100"))
        if amount <= 0:
            continue

        retentions.append({
            "category_id": cat["id"],
            "code": code,
            "name": cat["name"],
            "account_id": grp["account_id"],
            "rate": str(rate),
            "amount": amount,  # Decimal
        })

    return retentions


def record_br_withholding_entries(conn, retentions, supplier_id, voucher_type,
                                  voucher_id, fiscal_year, base_amount):
    """Insert one tax_withholding_entry per retention (fiscal trail for guias).

    Unlike erpclaw-tax's record-withholding-entry, this is called from the submit
    transaction AFTER the GL legs are posted, so the entry mirrors real ledger
    movement. Does not commit.
    """
    base = str(round_currency(abs(to_decimal(base_amount))))
    for r in retentions:
        conn.execute(
            "INSERT INTO tax_withholding_entry "
            "(id, party_type, party_id, category_id, fiscal_year, taxable_amount, "
            " withheld_amount, taxable_voucher_type, taxable_voucher_id, "
            " withholding_voucher_type, withholding_voucher_id) "
            "VALUES (?, 'supplier', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), supplier_id, r["category_id"], fiscal_year or "",
             base, str(round_currency(r["amount"])),
             voucher_type, voucher_id, voucher_type, voucher_id),
        )


# ---------------------------------------------------------------------------
# Configuration helper (the "region-br" setup entry point)
# ---------------------------------------------------------------------------

def _ensure_retention_account(conn, company_id, name):
    """Return an existing 'tax' account with this name, or create one. No commit."""
    row = conn.execute(
        "SELECT id FROM account WHERE company_id = ? AND name = ? LIMIT 1",
        (company_id, name),
    ).fetchone()
    if row:
        return row["id"]
    acct_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO account "
        "(id, name, account_number, root_type, account_type, balance_direction, "
        " company_id, depth) "
        "VALUES (?, ?, ?, 'liability', 'tax', 'credit_normal', ?, 0)",
        (acct_id, name, f"BRWHT-{acct_id[:6]}", company_id),
    )
    return acct_id


def setup_br_retentions(conn, company_id, codes=DEFAULT_SETUP_CODES,
                        rates=None, effective_from="2020-01-01"):
    """Idempotently create BR retention categories, accounts and current groups.

    This is the parameterised "region-br" bootstrap: it wires the standard
    Brazilian service retentions for a company. Re-running is safe — existing
    categories (by code) are left untouched.

    Args:
        codes: which BR-* retentions to create (default ISS/IRRF/CSRF).
        rates: optional {code: rate_pct_str} overriding the defaults.

    Returns:
        list of {code, category_id, account_id, rate, created} dicts.
    """
    rates = rates or {}
    results = []
    for code in codes:
        if code not in BR_RETENTIONS:
            raise ValueError(f"Unknown BR retention code: {code}")
        label, default_rate, acct_name, threshold = BR_RETENTIONS[code]
        rate = str(rates.get(code, default_rate))
        # Guard against a mistyped rate that would over-withhold (a 60% "ISS" etc.).
        rate_dec = to_decimal(rate)
        if rate_dec < 0 or rate_dec > 100:
            raise ValueError(
                f"Retention rate for {code} must be between 0 and 100, got {rate}")

        existing = conn.execute(
            "SELECT id FROM tax_withholding_category "
            "WHERE company_id = ? AND category_code = ? LIMIT 1",
            (company_id, code),
        ).fetchone()
        if existing:
            cat_id = existing["id"]
            grp = _current_group(conn, cat_id, effective_from)
            results.append({
                "code": code, "category_id": cat_id,
                "account_id": grp["account_id"] if grp else None,
                "rate": grp["rate"] if grp else rate, "created": False,
            })
            continue

        acct_id = _ensure_retention_account(conn, company_id, acct_name)
        cat_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO tax_withholding_category "
            "(id, name, category_code, single_threshold, cumulative_threshold, "
            " company_id) VALUES (?, ?, ?, ?, '0', ?)",
            (cat_id, f"{label} ({company_id[:6]})", code, threshold, company_id),
        )
        conn.execute(
            "INSERT INTO tax_withholding_group "
            "(id, category_id, group_name, rate, effective_from, account_id) "
            "VALUES (?, ?, 'Default', ?, ?, ?)",
            (str(uuid.uuid4()), cat_id, rate, effective_from, acct_id),
        )
        results.append({
            "code": code, "category_id": cat_id, "account_id": acct_id,
            "rate": rate, "created": True,
        })
    return results
