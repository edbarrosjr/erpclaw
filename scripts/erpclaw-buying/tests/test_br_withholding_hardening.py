"""Hardening guards for BR retentions (ADR-BR-001, post-audit fixes).

Covers the P0/P1 edge cases confirmed by the adversarial audit:
  (a) service-vs-goods eligibility — retentions must not touch stock/goods bills
  (b) per-nota ISS-retido flag is respected (não-retido → BR-ISS skipped)
  (c) cancel removes tax_withholding_entry rows (no phantom guias)
  (d) misconfigured rates cannot invert the AP (setup cap + submit net>=0 guard)
  (e) computed net is reconciled against the NFS-e declared ValorLiquidoNfse
"""
import os
import json
import uuid
import pytest
from decimal import Decimal
from buying_helpers import call_action, ns, is_ok, is_error, load_db_query

mod = load_db_query()


def _service_item(conn, name="Consultoria"):
    iid = str(uuid.uuid4())
    conn.execute("INSERT INTO item (id,item_name,item_code,stock_uom,is_stock_item) "
                 "VALUES (?,?,?,'H',0)", (iid, name, f"SVC-{iid[:6]}"))
    conn.commit()
    return iid


def _setup(conn, env, rates=None):
    return call_action(mod.setup_br_retentions_action, conn,
                       ns(company_id=env["company_id"], codes=None,
                          rates=json.dumps(rates) if rates else None))


def _standalone(conn, env, item_id, rate):
    return call_action(mod.create_purchase_invoice, conn, ns(
        purchase_order_id=None, purchase_receipt_id=None,
        supplier_id=env["supplier"], company_id=env["company_id"],
        posting_date="2026-06-20", due_date=None,
        items=json.dumps([{"item_id": item_id, "qty": "1", "rate": rate}]),
        tax_template_id=None, cwip_asset_id=None))


def _submit(conn, pi_id):
    return call_action(mod.submit_purchase_invoice, conn, ns(purchase_invoice_id=pi_id))


def _net(conn, account_id, voucher_id):
    row = conn.execute(
        "SELECT COALESCE(SUM(CAST(debit AS REAL)),0)-COALESCE(SUM(CAST(credit AS REAL)),0) "
        "FROM gl_entry WHERE account_id=? AND voucher_id=? AND is_cancelled=0",
        (account_id, voucher_id)).fetchone()
    return Decimal(str(row[0]))


def _write_xml(tmp_path, text):
    p = os.path.join(str(tmp_path), "nfse.xml")
    open(p, "w", encoding="utf-8").write(text)
    return p


def _abrasf(valor="10000.00", iss_retido="1", valor_liquido=None):
    vliq = f"<ValorLiquidoNfse>{valor_liquido}</ValorLiquidoNfse>" if valor_liquido else ""
    return f"""<?xml version="1.0"?><CompNfse xmlns="x"><Nfse><InfNfse>
<Numero>1</Numero>
<PrestadorServico><IdentificacaoPrestador><Cnpj>12345678000190</Cnpj></IdentificacaoPrestador></PrestadorServico>
<Servico><Valores><ValorServicos>{valor}</ValorServicos><IssRetido>{iss_retido}</IssRetido>{vliq}</Valores><ItemListaServico>0107</ItemListaServico></Servico>
</InfNfse></Nfse></CompNfse>"""


class TestServiceVsGoods:
    def test_goods_bill_gets_no_retention(self, conn, env):
        """A stock item (goods) bill must NOT be withheld even with BR configured."""
        _setup(conn, env)
        # env["item1"] is a stock item (is_stock_item=1)
        create = _standalone(conn, env, env["item1"], "10000")
        pi_id = create["purchase_invoice_id"]
        sub = _submit(conn, pi_id)
        assert is_ok(sub), sub
        assert "br_retentions" not in sub
        assert _net(conn, env["ap"], pi_id) == Decimal("-10000")

    def test_service_bill_still_withheld(self, conn, env):
        _setup(conn, env)
        pi_id = _standalone(conn, env, _service_item(conn), "10000")["purchase_invoice_id"]
        sub = _submit(conn, pi_id)
        assert sub.get("net_payable") == "8885.00"


class TestIssRetidoFlag:
    def test_nao_retido_skips_iss(self, conn, env, tmp_path):
        """Imported nota with IssRetido=2 → BR-ISS skipped; only IRRF+CSRF apply."""
        conn.execute("UPDATE supplier SET tax_id='12345678000190' WHERE id=?",
                     (env["supplier"],)); conn.commit()
        _setup(conn, env)
        item = _service_item(conn)
        xml = _write_xml(tmp_path, _abrasf(iss_retido="2"))
        imp = call_action(mod.import_nfse_action, conn, ns(
            xml_path=xml, company_id=env["company_id"], item_id=item, supplier_id=None))
        assert is_ok(imp), imp
        sub = _submit(conn, imp["purchase_invoice_id"])
        codes = {r["code"] for r in sub.get("br_retentions", [])}
        assert codes == {"BR-IRRF", "BR-CSRF"}
        assert sub["net_payable"] == "9385.00"  # 10000 - 150 - 465

    def test_retido_applies_iss(self, conn, env, tmp_path):
        conn.execute("UPDATE supplier SET tax_id='12345678000190' WHERE id=?",
                     (env["supplier"],)); conn.commit()
        _setup(conn, env)
        item = _service_item(conn)
        xml = _write_xml(tmp_path, _abrasf(iss_retido="1"))
        imp = call_action(mod.import_nfse_action, conn, ns(
            xml_path=xml, company_id=env["company_id"], item_id=item, supplier_id=None))
        sub = _submit(conn, imp["purchase_invoice_id"])
        assert {r["code"] for r in sub["br_retentions"]} == {"BR-ISS", "BR-IRRF", "BR-CSRF"}


class TestCancelCleansEntries:
    def test_cancel_removes_withholding_entries(self, conn, env):
        _setup(conn, env)
        pi_id = _standalone(conn, env, _service_item(conn), "10000")["purchase_invoice_id"]
        _submit(conn, pi_id)
        assert conn.execute("SELECT COUNT(*) FROM tax_withholding_entry "
                            "WHERE taxable_voucher_id=?", (pi_id,)).fetchone()[0] == 3
        canc = call_action(mod.cancel_purchase_invoice, conn, ns(purchase_invoice_id=pi_id))
        assert is_ok(canc), canc
        assert conn.execute("SELECT COUNT(*) FROM tax_withholding_entry "
                            "WHERE taxable_voucher_id=?", (pi_id,)).fetchone()[0] == 0


class TestRateGuards:
    def test_setup_rejects_rate_over_100(self, conn, env):
        res = _setup(conn, env, rates={"BR-ISS": "120"})
        assert is_error(res)

    def test_submit_rejects_retention_exceeding_total(self, conn, env):
        # Two individually-valid rates (<=100) that together exceed 100%.
        _setup(conn, env, rates={"BR-ISS": "60", "BR-IRRF": "60"})
        pi_id = _standalone(conn, env, _service_item(conn), "1000")["purchase_invoice_id"]
        sub = _submit(conn, pi_id)
        assert is_error(sub)
        assert "exceed" in (sub.get("error", "") + sub.get("message", "")).lower()
        # Nothing was posted: no active GL for this voucher.
        assert conn.execute("SELECT COUNT(*) FROM gl_entry WHERE voucher_id=?",
                            (pi_id,)).fetchone()[0] == 0


class TestReconciliation:
    def test_warns_when_net_differs_from_declared(self, conn, env, tmp_path):
        conn.execute("UPDATE supplier SET tax_id='12345678000190' WHERE id=?",
                     (env["supplier"],)); conn.commit()
        _setup(conn, env)
        item = _service_item(conn)
        # Nota declares net 9500 but our config withholds 1115 → net 8885 ≠ 9500.
        xml = _write_xml(tmp_path, _abrasf(iss_retido="1", valor_liquido="9500.00"))
        imp = call_action(mod.import_nfse_action, conn, ns(
            xml_path=xml, company_id=env["company_id"], item_id=item, supplier_id=None))
        sub = _submit(conn, imp["purchase_invoice_id"])
        assert "reconciliation_warning" in sub
        assert "9500" in sub["reconciliation_warning"]

    def test_no_warning_when_net_matches(self, conn, env, tmp_path):
        conn.execute("UPDATE supplier SET tax_id='12345678000190' WHERE id=?",
                     (env["supplier"],)); conn.commit()
        _setup(conn, env)
        item = _service_item(conn)
        xml = _write_xml(tmp_path, _abrasf(iss_retido="1", valor_liquido="8885.00"))
        imp = call_action(mod.import_nfse_action, conn, ns(
            xml_path=xml, company_id=env["company_id"], item_id=item, supplier_id=None))
        sub = _submit(conn, imp["purchase_invoice_id"])
        assert "reconciliation_warning" not in sub
