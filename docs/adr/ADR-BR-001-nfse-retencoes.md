# ADR-BR-001 — NFS-e brasileira: retenções na fonte no AP

- **Status:** Aceito (prototipado)
- **Data:** 2026-07-16
- **Escopo:** Faturas de compra de serviço (NFS-e tomada) — lado AP / Contas a Pagar
- **Módulos afetados:** `erpclaw-buying` (submit), `erpclaw_lib` (nova lib de retenção),
  reuso de `tax_withholding_*` (erpclaw-tax) e `custom_field_value` (erpclaw-setup)

> ⚠️ **Aviso fiscal.** As alíquotas, limites de dispensa e regras de aplicabilidade
> abaixo são *defaults configuráveis* e uma simplificação do arcabouço tributário
> brasileiro. Cada empresa deve validar com seu contador e ajustar as categorias de
> retenção (alíquota, conta, limite, aplicabilidade) à sua realidade. O ERPClaw não
> substitui apuração fiscal profissional.

## Contexto

Uma NFS-e recebida de um prestador de serviço é, contabilmente, uma
`purchase_invoice` (AP). O motor de GL e o ciclo da fatura já existem. O que **não**
existe é o tratamento das **retenções na fonte** que o *tomador* é obrigado a reter e
recolher ao governo:

- o "input tax" atual é **débito** (imposto que você paga a mais, às vezes recuperável);
- a retenção é **crédito** numa conta "… a Recolher" e **reduz o líquido** pago ao
  prestador — você paga menos a ele e repassa a diferença ao fisco.

Além disso, o `record-withholding-entry` de hoje (modelado para o 1099 americano)
apenas registra a retenção para relatório — **não posta no GL nem reduz o pagamento**.

## Decisão

### 1. Modelo contábil — "Modelo A" (retenção reconhecida no submit)

No `submit-purchase-invoice`, quando a empresa tiver retenções BR configuradas e a
fatura for elegível (serviço, não-devolução, não-CWIP), o sistema:

1. calcula cada retenção sobre a base do serviço;
2. adiciona uma **perna CR** para a conta "… a Recolher" de cada retenção;
3. **abate o CR de Trade Payables** para o valor líquido;
4. grava o **PLE** e o `outstanding_amount` da fatura já **líquidos**;
5. registra um `tax_withholding_entry` por retenção (trilha fiscal / guias).

Exemplo — NFS-e de **R$ 10.000**, prestador PJ (Lucro Presumido), com ISS retido 5%,
IRRF 1,5% e CSRF 4,65%:

| Conta | Débito | Crédito |
|---|---|---|
| Despesa de serviço | 10.000,00 | |
| Trade Payables *(party = prestador)* — **líquido** | | **8.885,00** |
| ISS a Recolher | | 500,00 |
| IRRF a Recolher | | 150,00 |
| PIS/COFINS/CSLL a Recolher | | 465,00 |

Continua balanceado (10.000 = 8.885 + 500 + 150 + 465) e passa pelos 13 passos de
validação do GL sem qualquer mudança no núcleo. Ao recolher cada guia (DARF / guia
municipal): **DR "… a Recolher" / CR Banco**.

### 2. Reuso do schema existente

Uma retenção BR é uma `tax_withholding_category` cujo `category_code` começa com
`BR-`, com um `tax_withholding_group` corrente carregando a **alíquota** (`rate`) e a
**conta de retenção** (`account_id`), e `single_threshold` como limite de dispensa.

| `category_code` | Retenção | Alíquota default | Esfera | Base |
|---|---|---|---|---|
| `BR-ISS`  | ISS retido (ISSQN)      | 2%–5% (municipal) | Municipal | valor do serviço |
| `BR-IRRF` | IRRF s/ serviços        | 1,5%              | Federal   | valor do serviço |
| `BR-CSRF` | PIS+COFINS+CSLL (4,65%) | 4,65%             | Federal   | valor do serviço |
| `BR-INSS` | INSS retido (cessão MO) | 11%               | Federal   | valor do serviço |

Isso evita nova tabela e mantém as retenções **parametrizáveis em runtime** (mudança
de alíquota vira novo `tax_withholding_group` com `effective_from`, preservando o
histórico).

### 3. Aplicabilidade

- **Elegibilidade da fatura:** só faturas de serviço, `is_return=0`, sem `cwip_asset_id`.
- **Limite de dispensa:** a retenção é pulada se `base < single_threshold` (ex.: a
  CSRF é dispensada quando o valor a reter seria ínfimo; o limite é configurável).
- **Simples Nacional:** prestador optante pelo Simples é, em regra, **dispensado das
  retenções federais** (IRRF/CSRF/INSS). O ISS retido pode continuar aplicável conforme
  o município. O regime é lido do campo customizado `regime_tributario` do fornecedor
  (`simples_nacional` → só `BR-ISS`). Sem o campo, aplica-se tudo (default conservador).

### 4. Metadados fiscais — `custom_field_value` (EAV)

Sem alterar schema do core:

- em `supplier`: `cnpj_cpf`, `inscricao_municipal`, `regime_tributario`, `municipio`;
- em `purchase_invoice`: `codigo_servico_lc116`, `municipio_incidencia`,
  `natureza_operacao`, `numero_nfse`, `codigo_verificacao`.

Onde uma dimensão contábil precisar entrar no `gl_entry` (ex.: município de incidência
para apuração), usa-se o `dimension_registry` já existente.

### 5. Entrada do documento — parser de XML (fase separada)

A ingestão do XML da NFS-e (padrão **nacional / DPS** ou **ABRASF**) é uma ação
isolada (`import-nfse`) que popula uma `purchase_invoice` em **rascunho** a partir do
arquivo. Fica fora do caminho contábil — o submit é que aplica as retenções. Assim o
contábil independe do layout municipal.

## Consequências

**Positivas**
- Núcleo do GL intocado — retenção é só mais um conjunto de pernas balanceadas.
- Zero mudança de comportamento quando não há retenção BR configurada (o hook é
  guardado por `is_br_withholding_configured`), preservando todos os testes atuais.
- Alíquotas/limites/contas parametrizáveis por empresa e versionados por vigência.
- Caminho natural para EFD-Reinf / DCTFWeb a partir de `tax_withholding_entry`.

**Negativas / limitações do protótipo**
- Aplicabilidade simplificada (não cobre todas as listas de serviço, convênios
  municipais, nem a tabela progressiva do IRRF de pessoa física).
- ISS "por dentro" (não-retido) continua sendo responsabilidade do prestador — não é
  modelado como retenção.
- Não emite guias nem transmite ao fisco; apenas provisiona o passivo e deixa a trilha.

## Hardening pós-auditoria (revisão)

Uma auditoria adversarial (40 hipóteses → 28 confirmadas) apontou que quase todos os
defeitos produziam lançamentos *balanceados e válidos, porém errados* — nenhuma
invariante do GL os pegava. Guardas implementadas (com teste em
`test_br_withholding_hardening.py`):

- **Elegibilidade serviço-vs-produto:** o hook só retém quando **todos** os itens da
  fatura são não-estocáveis (serviço). Compras de mercadoria / ligadas a GRN nunca
  sofrem retenção.
- **`iss_retido` por nota:** o `import-nfse` persiste o flag do XML; o submit pula
  BR-ISS quando a nota é *não-retido*. Faturas montadas à mão (sem o flag) mantêm o
  comportamento configurado.
- **Recusa de net negativo:** se `total_retention > grand_total` (alíquotas somando
  >100%), o submit falha antes de postar; `setup-br-retentions` também rejeita
  alíquota fora de [0, 100].
- **Limpeza no cancelamento:** `cancel-purchase-invoice` remove os
  `tax_withholding_entry` do voucher (sem guia fantasma em EFD-Reinf).
- **Reconciliação contra a fonte:** o submit compara o líquido calculado com o
  `ValorLiquidoNfse` declarado na nota e devolve `reconciliation_warning` na
  divergência — controle contra alíquota alucinada.

**Ainda em aberto (backlog, exige regra fiscal do contador):** nota de débito contra
fatura netada super-reverte o Payables; dimensões (município) nas pernas de retenção;
detecção de Simples por variação de grafia e leitura do flag Optante no XML; CPF /
pessoa física com alíquotas de PJ; limite cumulativo mensal; NFS-e em lote;
idempotência do `import-nfse` por número/código.

## Alternativas consideradas

- **Modelo B (bruto no payable, retenção no pagamento):** creditar Payables pelo
  valor cheio e aplicar as retenções só no Payment Entry. Rejeitado como default por
  divergir da prática brasileira (retenção reconhecida na competência da nota), mas é
  alcançável reusando `allocate-payment`.
- **Retenção como linha de `tax_template_line` com `add_deduct='deduct'`:** o motor de
  imposto suporta linhas dedutivas, mas o submit trata toda linha de imposto como
  input tax (DR). Reaproveitar exigiria distinguir "imposto a recuperar" de "imposto
  retido a recolher" no template — mais intrusivo que o hook dedicado. Rejeitado.
