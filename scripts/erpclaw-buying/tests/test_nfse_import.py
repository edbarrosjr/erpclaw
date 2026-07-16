"""Tests for the NFS-e XML parser and the import-nfse action (ADR-BR-001, fase c).

Parsing is namespace-agnostic and tag-name based, so both an ABRASF municipal
layout and the padrão nacional parse without per-município code. The action turns
the parsed document into a DRAFT service purchase_invoice; submit is what posts GL
and applies the retentions.
"""
import os
import json
import uuid
import pytest
from decimal import Decimal
from buying_helpers import call_action, ns, is_ok, is_error, load_db_query

mod = load_db_query()

# Load the parser lib directly for unit tests.
import importlib
nfse = importlib.import_module("erpclaw_lib.nfse_import")


ABRASF_XML = """<?xml version="1.0" encoding="UTF-8"?>
<CompNfse xmlns="http://www.abrasf.org.br/nfse.xsd">
  <Nfse>
    <InfNfse>
      <Numero>202600001</Numero>
      <CodigoVerificacao>ABC-XYZ-123</CodigoVerificacao>
      <DataEmissao>2026-06-20T10:30:00</DataEmissao>
      <PrestadorServico>
        <IdentificacaoPrestador>
          <Cnpj>12345678000190</Cnpj>
          <InscricaoMunicipal>987654</InscricaoMunicipal>
        </IdentificacaoPrestador>
        <RazaoSocial>Consultoria XYZ Ltda</RazaoSocial>
      </PrestadorServico>
      <TomadorServico>
        <IdentificacaoTomador>
          <CpfCnpj><Cnpj>99888777000166</Cnpj></CpfCnpj>
        </IdentificacaoTomador>
      </TomadorServico>
      <Servico>
        <Valores>
          <ValorServicos>10000.00</ValorServicos>
          <ValorIss>500.00</ValorIss>
          <IssRetido>1</IssRetido>
          <ValorPis>65.00</ValorPis>
          <ValorCofins>300.00</ValorCofins>
          <ValorCsll>100.00</ValorCsll>
          <ValorIr>150.00</ValorIr>
          <Aliquota>5.00</Aliquota>
          <ValorLiquidoNfse>8885.00</ValorLiquidoNfse>
        </Valores>
        <ItemListaServico>0107</ItemListaServico>
        <Discriminacao>Servicos de consultoria em TI</Discriminacao>
        <CodigoMunicipio>3550308</CodigoMunicipio>
      </Servico>
    </InfNfse>
  </Nfse>
</CompNfse>"""

NACIONAL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<NFSe xmlns="http://www.sped.fazenda.gov.br/nfse">
  <infNFSe>
    <nNFSe>1234</nNFSe>
    <DPS><infDPS>
      <prest><CNPJ>12345678000190</CNPJ></prest>
      <toma><CNPJ>99888777000166</CNPJ></toma>
      <serv><cServ><cTribNac>010701</cTribNac><xDescServ>Consultoria</xDescServ></cServ></serv>
      <valores><vServPrest><vServ>5000.00</vServ></vServPrest></valores>
    </infDPS></DPS>
  </infNFSe>
</NFSe>"""


class TestParser:
    def test_parse_abrasf(self):
        d = nfse.parse_nfse_xml(ABRASF_XML)
        assert d["numero"] == "202600001"
        assert d["codigo_verificacao"] == "ABC-XYZ-123"
        assert d["prestador"]["cnpj"] == "12345678000190"
        assert d["prestador"]["inscricao_municipal"] == "987654"
        assert d["tomador"]["cnpj"] == "99888777000166"
        assert d["servico"]["codigo_servico"] == "0107"
        assert d["servico"]["codigo_municipio"] == "3550308"
        assert d["valores"]["valor_servicos"] == Decimal("10000.00")
        assert d["valores"]["iss_retido"] is True
        assert d["valores"]["valor_ir"] == Decimal("150.00")

    def test_parse_nacional(self):
        d = nfse.parse_nfse_xml(NACIONAL_XML)
        assert d["numero"] == "1234"
        assert d["prestador"]["cnpj"] == "12345678000190"
        assert d["tomador"]["cnpj"] == "99888777000166"
        assert d["servico"]["codigo_servico"] == "010701"
        assert d["valores"]["valor_servicos"] == Decimal("5000.00")

    def test_parse_rejects_non_nfse(self):
        with pytest.raises(ValueError):
            nfse.parse_nfse_xml("<foo><bar>1</bar></foo>")

    def test_parse_rejects_malformed(self):
        with pytest.raises(ValueError):
            nfse.parse_nfse_xml("<not-closed>")

    def test_only_digits(self):
        assert nfse.only_digits("12.345.678/0001-90") == "12345678000190"


def _service_item(conn, name="Consultoria"):
    iid = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO item (id, item_name, item_code, stock_uom, is_stock_item) "
        "VALUES (?, ?, ?, 'Hour', 0)", (iid, name, f"SVC-{iid[:6]}"))
    conn.commit()
    return iid


def _write_xml(tmp_path, text, name="nfse.xml"):
    p = os.path.join(str(tmp_path), name)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(text)
    return p


class TestImportNfseAction:
    def test_import_creates_draft_and_resolves_supplier_by_cnpj(self, conn, env, tmp_path):
        # Provider CNPJ on the supplier tax_id, formatted — matched digit-wise.
        conn.execute("UPDATE supplier SET tax_id = '12.345.678/0001-90' WHERE id = ?",
                     (env["supplier"],))
        conn.commit()
        item = _service_item(conn)
        xml = _write_xml(tmp_path, ABRASF_XML)

        res = call_action(mod.import_nfse_action, conn, ns(
            xml_path=xml, company_id=env["company_id"], item_id=item,
            supplier_id=None))
        assert is_ok(res), res
        assert res["supplier_id"] == env["supplier"]
        assert res["numero_nfse"] == "202600001"
        assert res["valor_servicos"] == "10000.00"
        assert res["iss_retido_no_xml"] is True

        pi_id = res["purchase_invoice_id"]
        pi = conn.execute(
            "SELECT status, grand_total, update_stock FROM purchase_invoice WHERE id = ?",
            (pi_id,)).fetchone()
        assert pi["status"] == "draft"
        assert Decimal(pi["grand_total"]) == Decimal("10000.00")
        assert pi["update_stock"] == 0
        # Fiscal metadata stored as custom fields.
        meta = dict(conn.execute(
            "SELECT field_name, value FROM custom_field_value "
            "WHERE table_name = 'purchase_invoice' AND doc_id = ?", (pi_id,)).fetchall())
        assert meta["numero_nfse"] == "202600001"
        assert meta["codigo_servico_lc116"] == "0107"
        assert meta["municipio_incidencia"] == "3550308"

    def test_import_then_submit_applies_retentions(self, conn, env, tmp_path):
        conn.execute("UPDATE supplier SET tax_id = '12345678000190' WHERE id = ?",
                     (env["supplier"],))
        conn.commit()
        call_action(mod.setup_br_retentions_action, conn,
                    ns(company_id=env["company_id"], codes=None, rates=None))
        item = _service_item(conn)
        xml = _write_xml(tmp_path, ABRASF_XML)
        imp = call_action(mod.import_nfse_action, conn, ns(
            xml_path=xml, company_id=env["company_id"], item_id=item, supplier_id=None))
        assert is_ok(imp), imp
        sub = call_action(mod.submit_purchase_invoice, conn,
                          ns(purchase_invoice_id=imp["purchase_invoice_id"]))
        assert is_ok(sub), sub
        # Same R$ 10.000 → net 8.885 as the hand-built invoice.
        assert sub["net_payable"] == "8885.00"

    def test_import_unknown_cnpj_errors(self, conn, env, tmp_path):
        item = _service_item(conn)
        xml = _write_xml(tmp_path, ABRASF_XML)
        res = call_action(mod.import_nfse_action, conn, ns(
            xml_path=xml, company_id=env["company_id"], item_id=item, supplier_id=None))
        assert is_error(res)
        assert "12345678000190" in (res.get("error", "") + res.get("message", ""))

    def test_import_requires_item_id(self, conn, env, tmp_path):
        xml = _write_xml(tmp_path, ABRASF_XML)
        res = call_action(mod.import_nfse_action, conn, ns(
            xml_path=xml, company_id=env["company_id"], item_id=None, supplier_id=None))
        assert is_error(res)
