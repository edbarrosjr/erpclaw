"""Parser for Brazilian NFS-e (Nota Fiscal de Serviço eletrônica) XML.

Turns an NFS-e XML — ABRASF municipal layouts or the newer padrão nacional / DPS —
into a normalized dict a caller can use to populate a draft purchase_invoice
(the tomador's AP bill). This is deliberately OUTSIDE the accounting path: it only
reads the fiscal document; the submit hook (ADR-BR-001) is what applies retentions.

Municipalities vary the exact element paths, so parsing is namespace-agnostic and
tag-name based: namespaces are stripped and each field is looked up against a list
of candidate local names, searched anywhere in the tree. This tolerates ABRASF
2.x variants and the national schema without per-município code.

Pure functions, no DB, no I/O — the caller reads the file and does the inserts.
"""
import re
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation


def _local(tag):
    """Strip any XML namespace: '{ns}Numero' -> 'numero' (lowercased)."""
    return tag.split("}", 1)[-1].lower() if tag else ""


def _iter_texts(root, names):
    """Yield stripped text of every element whose local tag is in `names`."""
    wanted = {n.lower() for n in names}
    for el in root.iter():
        if _local(el.tag) in wanted and el.text and el.text.strip():
            yield el.text.strip()


def _first(root, *names):
    """First non-empty text among descendants matching any local name, or None."""
    for txt in _iter_texts(root, names):
        return txt
    return None


def _scoped_first(root, container_names, *field_names):
    """Find a field, but only inside the first matching container subtree.

    Used to disambiguate prestador vs tomador CNPJ (both are 'Cnpj'): search the
    CNPJ only under the prestador/tomador container.
    """
    cwanted = {n.lower() for n in container_names}
    for el in root.iter():
        if _local(el.tag) in cwanted:
            hit = _first(el, *field_names)
            if hit:
                return hit
    return None


def _decimal(txt):
    """Parse a monetary/decimal string; tolerate comma decimal separators."""
    if txt is None:
        return None
    s = txt.strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        # e.g. "1.234,56" (pt-BR) -> "1234.56"
        s2 = s.replace(".", "").replace(",", ".")
        try:
            return Decimal(s2)
        except InvalidOperation:
            return None


def only_digits(s):
    """Return just the digits of a document number (CNPJ/CPF), or ''."""
    return re.sub(r"\D", "", s or "")


def _is_iss_retido(root):
    """Interpret the ISS-withheld flag across layouts.

    ABRASF: <IssRetido> 1 = retido, 2 = não retido.
    National: <tpRetISSQN> 1 = não retido, 2/3 = retido (municipal responsibility).
    Falls back to False when absent.
    """
    abrasf = _first(root, "IssRetido")
    if abrasf is not None:
        return abrasf.strip() == "1"
    nacional = _first(root, "tpRetISSQN")
    if nacional is not None:
        return nacional.strip() in ("2", "3")
    return False


def parse_nfse_xml(xml_text):
    """Parse NFS-e XML into a normalized dict.

    Returns:
        {
          "numero", "codigo_verificacao", "data_emissao",
          "prestador": {"cnpj", "razao_social", "inscricao_municipal"},
          "tomador":   {"cnpj"},
          "servico":   {"discriminacao", "codigo_servico",
                        "codigo_municipio", "aliquota_iss"},
          "valores":   {"valor_servicos", "valor_iss", "iss_retido",
                        "valor_pis", "valor_cofins", "valor_csll", "valor_ir",
                        "valor_inss", "valor_liquido"},
        }

    Raises:
        ValueError: if the XML is malformed or carries no service value.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise ValueError(f"Invalid NFS-e XML: {e}")

    valor_servicos = _decimal(
        _first(root, "ValorServicos", "vServ", "vServPrest", "valorServicos"))
    if valor_servicos is None:
        raise ValueError(
            "NFS-e XML has no service value (ValorServicos / vServ) — "
            "not a recognizable NFS-e layout")

    def dec(*names):
        return _decimal(_first(root, *names))

    data = {
        "numero": _first(root, "Numero", "nNFSe", "numero"),
        "codigo_verificacao": _first(root, "CodigoVerificacao", "codigoVerificacao"),
        "data_emissao": _first(root, "DataEmissao", "dhEmi", "dhProc", "dataEmissao"),
        "prestador": {
            "cnpj": only_digits(
                _scoped_first(root, ("PrestadorServico", "IdentificacaoPrestador",
                                     "prest", "prestador"),
                              "Cnpj", "CpfCnpj", "CNPJ", "cnpj", "Nif")),
            "razao_social": _first(root, "RazaoSocial", "xNome", "razaoSocial"),
            "inscricao_municipal": _first(root, "InscricaoMunicipal", "IM",
                                          "inscricaoMunicipal"),
        },
        "tomador": {
            "cnpj": only_digits(
                _scoped_first(root, ("TomadorServico", "IdentificacaoTomador",
                                     "toma", "tomador"),
                              "Cnpj", "CpfCnpj", "CNPJ", "cnpj")),
        },
        "servico": {
            "discriminacao": _first(root, "Discriminacao", "xDiscriminacao",
                                    "discriminacao", "xDescServ", "xServ"),
            "codigo_servico": _first(root, "ItemListaServico", "cTribNac",
                                     "CodigoTributacaoMunicipio", "codigoServico"),
            "codigo_municipio": _first(root, "CodigoMunicipio", "cMunPrest",
                                       "codigoMunicipio", "cLocIncid"),
            "aliquota_iss": dec("Aliquota", "pAliqAplic", "aliquota"),
        },
        "valores": {
            "valor_servicos": valor_servicos,
            "valor_iss": dec("ValorIss", "vISS", "valorIss"),
            "iss_retido": _is_iss_retido(root),
            "valor_pis": dec("ValorPis", "vPIS", "valorPis"),
            "valor_cofins": dec("ValorCofins", "vCOFINS", "valorCofins"),
            "valor_csll": dec("ValorCsll", "vCSLL", "valorCsll"),
            "valor_ir": dec("ValorIr", "vIR", "valorIr"),
            "valor_inss": dec("ValorInss", "vINSS", "valorInss"),
            "valor_liquido": dec("ValorLiquidoNfse", "vLiq", "valorLiquidoNfse"),
        },
    }
    return data


def to_invoice_fields(data):
    """Map parsed NFS-e data to draft-purchase_invoice inputs.

    Returns a dict with the single service line (qty=1, rate=valor_servicos) and
    the fiscal metadata to store as custom fields on the invoice.
    """
    v = data["valores"]
    return {
        "supplier_cnpj": data["prestador"]["cnpj"],
        "rate": str(v["valor_servicos"]),
        "qty": "1",
        "fiscal_meta": {
            "numero_nfse": data.get("numero") or "",
            "codigo_verificacao": data.get("codigo_verificacao") or "",
            "codigo_servico_lc116": data["servico"].get("codigo_servico") or "",
            "municipio_incidencia": data["servico"].get("codigo_municipio") or "",
            "data_emissao": data.get("data_emissao") or "",
        },
    }
