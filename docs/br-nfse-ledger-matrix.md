# NFS-e brasileira — casos e alocação no Razão (Ledger)

> Anexo de referência do [ADR-BR-001](adr/ADR-BR-001-nfse-retencoes.md). Mapeia cada
> caso de fatura de serviço (NFS-e tomada, lado AP) para os lançamentos de débito/
> crédito no `gl_entry`. Todo lançamento é **balanceado** (Σdébito = Σcrédito) e passa
> pelos 13 passos de validação do GL.

> ⚠️ **Aviso fiscal.** Alíquotas e regras de aplicabilidade são *defaults configuráveis*
> e uma simplificação. Valide com seu contador (Simples, CPF, limites, convênios
> municipais). O ERPClaw provisiona o passivo e deixa a trilha; não substitui apuração.

## 1. Alocação das contas no plano (onde cada conta vive)

| Conta | `root_type` | `account_type` | Natureza | Grupo no balanço | Precisa `party`? |
|---|---|---|---|---|---|
| Despesa de Serviço | expense | expense | Devedora | DRE — Despesas | não (mas exige cost center) |
| Estoque / Ativo em Construção (CWIP) | asset | stock / capital_work_in_progress | Devedora | BP — Ativo | não |
| **Fornecedores** (Trade Payables) | liability | payable | Credora | BP — Passivo Circulante | **sim (supplier)** |
| ISS a Recolher | liability | tax | Credora | BP — Obrigações Tributárias | não |
| IRRF a Recolher | liability | tax | Credora | BP — Obrigações Tributárias | não |
| PIS/COFINS/CSLL a Recolher (CSRF) | liability | tax | Credora | BP — Obrigações Tributárias | não |
| INSS a Recolher | liability | tax | Credora | BP — Obrigações Tributárias | não |
| Banco / Caixa | asset | bank / cash | Devedora | BP — Ativo | não |

Alíquotas default: **ISS 5%** · **IRRF 1,5%** · **CSRF 4,65%** (PIS 0,65 + COFINS 3 +
CSLL 1) · **INSS 11%**. Exemplo base nas tabelas: serviço de **R$ 10.000,00**.

## 2. Matriz de casos — reconhecimento da nota (no `submit`)

### Caso 1 — PJ (Lucro Presumido/Real), ISS retido + federais
Retém ISS + IRRF + CSRF. `net = 10.000 − 500 − 150 − 465 = 8.885`.

| Conta | Débito | Crédito |
|---|---|---|
| Despesa de Serviço | 10.000,00 | |
| Fornecedores *(supplier, líquido)* | | 8.885,00 |
| ISS a Recolher | | 500,00 |
| IRRF a Recolher | | 150,00 |
| PIS/COFINS/CSLL a Recolher | | 465,00 |

### Caso 2 — ISS **não-retido** (prestador recolhe o ISS)
ISS embutido no preço (não lançado). Só IRRF + CSRF. `net = 9.385`.

| Conta | Débito | Crédito |
|---|---|---|
| Despesa de Serviço | 10.000,00 | |
| Fornecedores | | 9.385,00 |
| IRRF a Recolher | | 150,00 |
| PIS/COFINS/CSLL a Recolher | | 465,00 |

### Caso 3 — Prestador **Simples Nacional** (federais dispensados, ISS retido)
`net = 9.500`.

| Conta | Débito | Crédito |
|---|---|---|
| Despesa de Serviço | 10.000,00 | |
| Fornecedores | | 9.500,00 |
| ISS a Recolher | | 500,00 |

### Caso 4 — Simples Nacional + ISS não-retido (sem retenção)

| Conta | Débito | Crédito |
|---|---|---|
| Despesa de Serviço | 10.000,00 | |
| Fornecedores | | 10.000,00 |

### Caso 5 — Cessão de mão de obra / empreitada (**INSS 11%** + federais + ISS)
`net = 10.000 − 500 − 150 − 465 − 1.100 = 7.785`.

| Conta | Débito | Crédito |
|---|---|---|
| Despesa de Serviço | 10.000,00 | |
| Fornecedores | | 7.785,00 |
| ISS a Recolher | | 500,00 |
| IRRF a Recolher | | 150,00 |
| PIS/COFINS/CSLL a Recolher | | 465,00 |
| INSS a Recolher | | 1.100,00 |

### Caso 6 — Valor abaixo do limite de dispensa federal (ex.: R$ 100)
Federais dispensados; só ISS (5% = 5). `net = 95`.

| Conta | Débito | Crédito |
|---|---|---|
| Despesa de Serviço | 100,00 | |
| Fornecedores | | 95,00 |
| ISS a Recolher | | 5,00 |

### Caso 7 — Serviço **capitalizável** (ativo em construção, `--cwip-asset-id`)
Débito vai para CWIP em vez de despesa.

| Conta | Débito | Crédito |
|---|---|---|
| Ativo em Construção (CWIP) | 10.000,00 | |
| Fornecedores | | 8.885,00 |
| ISS / IRRF / CSRF a Recolher | | 1.115,00 (somados) |

> No protótipo atual, CWIP está **excluído** das retenções (o hook pula CWIP). Este é
> o comportamento-alvo, listado como backlog.

## 3. Liquidação e recolhimento (etapas posteriores)

### Caso 8 — Pagamento ao prestador (quita o Fornecedores pelo líquido)

| Conta | Débito | Crédito |
|---|---|---|
| Fornecedores *(supplier)* | 8.885,00 | |
| Banco | | 8.885,00 |

### Caso 9 — Recolhimento das guias ao governo (cada uma no vencimento)

| Guia | Débito | Crédito |
|---|---|---|
| ISS a Recolher → Banco (guia municipal) | 500,00 | 500,00 |
| IRRF a Recolher → Banco (DARF 1708) | 150,00 | 150,00 |
| CSRF a Recolher → Banco (DARF 5952) | 465,00 | 465,00 |
| INSS a Recolher → Banco (GPS/GFIP) | 1.100,00 | 1.100,00 |

Após o pagamento + os recolhimentos, todas as contas "… a Recolher" e Fornecedores
zeram; a despesa permanece na DRE.

## 4. Estorno e devolução

### Caso 10 — Cancelamento da NFS-e (estorno espelho — automático)
`reverse_gl_entries` inverte **todas** as pernas (inclui as retenções):

| Conta | Débito | Crédito |
|---|---|---|
| Fornecedores | 8.885,00 | |
| ISS a Recolher | 500,00 | |
| IRRF a Recolher | 150,00 | |
| PIS/COFINS/CSLL a Recolher | 465,00 | |
| Despesa de Serviço | | 10.000,00 |

### Caso 11 — Nota de débito / devolução parcial ⚠️ *(em aberto)*
O alvo é estornar **proporcionalmente** despesa + retenções + fornecedor líquido.
Hoje a devolução dá `DR Fornecedores = grand_total` cheio e **super-reverte** pela
retenção, deixando as contas "… a Recolher" órfãs — corrigir antes de produção.

## 5. Situação na implementação

| Caso | Situação | Onde |
|---|---|---|
| 1 · PJ ISS retido + federais | ✅ funciona | hook do `submit` |
| 2 · ISS não-retido | ✅ respeitado via flag da nota | `import-nfse` + `iss_retido` |
| 3–4 · Simples Nacional | ✅ federais dispensados | `_supplier_is_simples` |
| 5 · INSS retido | ⚠️ categoria não criada no setup default | `setup-br-retentions --codes BR-INSS` |
| 6 · Dispensa por limite | ✅ `single_threshold` | `compute_br_retentions` |
| 7 · CWIP | ⚠️ excluído (alvo) | hook do `submit` |
| 8 · Pagamento | ✅ fluxo `erpclaw-payments` | — |
| 9 · Recolhimento de guias | ⚠️ lançamento manual (sem ação dedicada) | backlog |
| 10 · Cancelamento | ✅ espelho + limpa `tax_withholding_entry` | `cancel-purchase-invoice` |
| 11 · Devolução parcial | ⚠️ super-reverte (bug conhecido) | backlog P0 |

**Guardas ativas** (pós-auditoria): retenção só em serviço (não em mercadoria);
recusa de `net < 0`; reconciliação do líquido calculado × `ValorLiquidoNfse` da nota.
