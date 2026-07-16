"""Tests for Brazilian service-invoice withholding (retenção na fonte).

ADR-BR-001. When a company has BR-* withholding configured, submitting an
eligible service purchase_invoice (NFS-e tomada) nets the retentions: each
retention CREDITs a "… a Recolher" liability account and REDUCES the Trade
Payables credit to the net owed to the supplier. Gated so companies without BR
config keep their previous GL behaviour exactly.
"""
import json
import uuid
import pytest
from decimal import Decimal
from buying_helpers import call_action, ns, is_ok, is_error, load_db_query

mod = load_db_query()


# ── helpers ──

def _service_item(conn, name="Consultoria"):
    """Seed a non-stock service item (so submit posts no SLE)."""
    iid = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO item (id, item_name, item_code, stock_uom, is_stock_item) "
        "VALUES (?, ?, ?, 'Hour', 0)",
        (iid, name, f"SVC-{iid[:6]}"))
    conn.commit()
    return iid


def _setup_br(conn, env, **kwargs):
    return call_action(mod.setup_br_retentions_action, conn,
                       ns(company_id=env["company_id"], codes=None, rates=None, **kwargs))


def _create_service_pi(conn, env, item_id, rate, qty="1"):
    return call_action(mod.create_purchase_invoice, conn, ns(
        purchase_order_id=None, purchase_receipt_id=None,
        supplier_id=env["supplier"], company_id=env["company_id"],
        posting_date="2026-06-20", due_date="2026-07-20",
        items=json.dumps([{"item_id": item_id, "qty": qty, "rate": rate}]),
        tax_template_id=None, cwip_asset_id=None))


def _submit(conn, pi_id):
    return call_action(mod.submit_purchase_invoice, conn, ns(purchase_invoice_id=pi_id))


def _net(conn, account_id, voucher_id):
    """DR - CR for an account on a voucher (non-cancelled)."""
    row = conn.execute(
        "SELECT COALESCE(SUM(CAST(debit AS REAL)),0) - COALESCE(SUM(CAST(credit AS REAL)),0) "
        "FROM gl_entry WHERE account_id = ? AND voucher_id = ? AND is_cancelled = 0",
        (account_id, voucher_id)).fetchone()
    return Decimal(str(row[0]))


def _acct_by_code(conn, company_id, code):
    """Return the retention account id for a BR-* category code."""
    row = conn.execute(
        "SELECT g.account_id FROM tax_withholding_category c "
        "JOIN tax_withholding_group g ON g.category_id = c.id "
        "WHERE c.company_id = ? AND c.category_code = ?",
        (company_id, code)).fetchone()
    return row["account_id"] if row else None


def _gl_balanced(conn, voucher_id):
    row = conn.execute(
        "SELECT COALESCE(SUM(CAST(debit AS REAL)),0), COALESCE(SUM(CAST(credit AS REAL)),0) "
        "FROM gl_entry WHERE voucher_id = ? AND is_cancelled = 0", (voucher_id,)).fetchone()
    return Decimal(str(row[0])), Decimal(str(row[1]))


def _set_regime(conn, supplier_id, regime):
    conn.execute(
        "INSERT OR REPLACE INTO custom_field_value (table_name, doc_id, field_name, value) "
        "VALUES ('supplier', ?, 'regime_tributario', ?)", (supplier_id, regime))
    conn.commit()


# ── tests ──

class TestBrWithholding:

    def test_setup_creates_categories_accounts_groups(self, conn, env):
        res = _setup_br(conn, env)
        assert is_ok(res), res
        codes = {r["code"] for r in res["retentions"]}
        assert codes == {"BR-ISS", "BR-IRRF", "BR-CSRF"}
        assert res["created"] == 3
        # Idempotent: second run creates nothing new.
        res2 = _setup_br(conn, env)
        assert res2["created"] == 0

    def test_service_invoice_nets_three_retentions(self, conn, env):
        """R$ 10.000 service bill → ISS 500 + IRRF 150 + CSRF 465; net AP 8.885."""
        _setup_br(conn, env)
        item = _service_item(conn)
        create = _create_service_pi(conn, env, item, "10000")
        assert is_ok(create), create
        pi_id = create["purchase_invoice_id"]

        sub = _submit(conn, pi_id)
        assert is_ok(sub), sub
        assert sub["total_retention"] == "1115.00"
        assert sub["net_payable"] == "8885.00"
        got = {r["code"]: r["amount"] for r in sub["br_retentions"]}
        assert got == {"BR-ISS": "500.00", "BR-IRRF": "150.00", "BR-CSRF": "465.00"}

        # GL must still balance through the 13-step validation.
        dr, cr = _gl_balanced(conn, pi_id)
        assert dr == cr == Decimal("10000")

        # Expense fully debited; Payables credited only the net.
        assert _net(conn, env["expense"], pi_id) == Decimal("10000")
        assert _net(conn, env["ap"], pi_id) == Decimal("-8885")
        # Each "… a Recolher" account credited its retention.
        assert _net(conn, _acct_by_code(conn, env["company_id"], "BR-ISS"), pi_id) == Decimal("-500")
        assert _net(conn, _acct_by_code(conn, env["company_id"], "BR-IRRF"), pi_id) == Decimal("-150")
        assert _net(conn, _acct_by_code(conn, env["company_id"], "BR-CSRF"), pi_id) == Decimal("-465")

        # Invoice outstanding netted to what the supplier is actually owed.
        outstanding = conn.execute(
            "SELECT outstanding_amount FROM purchase_invoice WHERE id = ?", (pi_id,)).fetchone()[0]
        assert Decimal(outstanding) == Decimal("8885.00")

        # Fiscal trail: one withholding entry per retention.
        n = conn.execute(
            "SELECT COUNT(*) FROM tax_withholding_entry WHERE taxable_voucher_id = ?",
            (pi_id,)).fetchone()[0]
        assert n == 3

    def test_backward_compat_without_setup(self, conn, env):
        """No BR config → payable credited the full grand_total, no retention."""
        item = _service_item(conn)
        create = _create_service_pi(conn, env, item, "10000")
        pi_id = create["purchase_invoice_id"]
        sub = _submit(conn, pi_id)
        assert is_ok(sub)
        assert "br_retentions" not in sub
        assert _net(conn, env["ap"], pi_id) == Decimal("-10000")

    def test_simples_nacional_waives_federal_keeps_iss(self, conn, env):
        """Simples optant → only ISS retido applies (IRRF/CSRF waived). Net 9.500."""
        _setup_br(conn, env)
        _set_regime(conn, env["supplier"], "simples_nacional")
        item = _service_item(conn)
        pi_id = _create_service_pi(conn, env, item, "10000")["purchase_invoice_id"]
        sub = _submit(conn, pi_id)
        assert is_ok(sub), sub
        got = {r["code"] for r in sub["br_retentions"]}
        assert got == {"BR-ISS"}
        assert sub["net_payable"] == "9500.00"
        assert _net(conn, env["ap"], pi_id) == Decimal("-9500")

    def test_dispensa_below_threshold_skips_federal(self, conn, env):
        """Small base (R$ 100): below IRRF/CSRF floors → only ISS (R$ 5)."""
        _setup_br(conn, env)
        item = _service_item(conn)
        pi_id = _create_service_pi(conn, env, item, "100")["purchase_invoice_id"]
        sub = _submit(conn, pi_id)
        assert is_ok(sub), sub
        got = {r["code"]: r["amount"] for r in sub["br_retentions"]}
        assert got == {"BR-ISS": "5.00"}
        assert sub["net_payable"] == "95.00"

    def test_debit_note_return_not_netted(self, conn, env):
        """Returns (debit notes) are excluded from retention netting."""
        _setup_br(conn, env)
        item = _service_item(conn)
        pi_id = _create_service_pi(conn, env, item, "10000")["purchase_invoice_id"]
        assert is_ok(_submit(conn, pi_id))
        dn = call_action(mod.create_debit_note, conn, ns(
            against_invoice_id=pi_id,
            items=json.dumps([{"item_id": item, "qty": "1", "rate": "10000"}]),
            posting_date="2026-06-25", reason="devolução"))
        assert is_ok(dn), dn
        sub = _submit(conn, dn["debit_note_id"])
        assert is_ok(sub), sub
        assert "br_retentions" not in sub
