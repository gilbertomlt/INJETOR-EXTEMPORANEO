# Injetor de NFC-e Extemporânea (`COD_SIT = 01`) — SPED EFD ICMS/IPI

Ferramenta visual local (Python 3 puro, **zero dependências externas** e **100% offline**) para injetar notas fiscais eletrônicas para consumidor final (**NFC-e — Modelo `65`**) em **escrituração extemporânea de documento regular (`COD_SIT = 01`)** dentro de um arquivo **SPED EFD ICMS/IPI (`.txt`)** já gerado pelo ERP.

Projetada para operar em **fechamentos mensais completos** (arquivos com **30.000+ NFC-e** e centenas de milhares de linhas processados e auditados em menos de 1 segundo), mantendo intacta toda a escrituração original do sistema.

---

## Principais Funcionalidades

- **Processamento 100% Local e Seguro:** Nenhum arquivo SPED ou XML sai da máquina (`127.0.0.1`). O arquivo SPED original **nunca é sobrescrito** (gera automaticamente um novo arquivo `*_ComExtemporaneas.txt` preservando codificação `ISO-8859-1` e quebras `CRLF`).
- **Leitura em Lote de XMLs Autorizados:** Aceita seleção direta de pastas inteiras de XMLs, múltiplos arquivos `.xml` ou pacotes `.zip`, além de carregamento direto pelo caminho no disco.
- **Conformidade Estrita com o Guia Prático EFD ICMS/IPI v3.2.4 (Leiaute 020 / 2026):**
  - **Registro `C100` (Exceção 9 — Modelo `65`, `COD_SIT = 01`):**
    - `IND_OPER = 1` (Saída), `IND_EMIT = 0` (Emissão própria), `COD_PART` vazio, `COD_MOD = 65`, `COD_SIT = 01`.
    - `SER` formatado obrigatoriamente com **3 posições** (`001`, `101`, etc.) e `NUM_DOC` inteiro sem zeros à esquerda.
    - `DT_E_S = DT_DOC`, `IND_PGTO = 2`, `IND_FRT = 9` e campos `23` a `29` vazios (`||||||||`).
  - **Registro `C190` (Consolidação Analítica):**
    - Agrupamento automático dos itens `<det>` por `(CST_ICMS 3 dígitos, CFOP 5xxx, ALIQ_ICMS)`.
    - Tratamento automático de descontos (`vDesc`), desonerações abatidas (`vICMSDeson`), FCP próprio quando destacado e zeramento obrigatório de base/alíquota/ICMS para CSTs não tributados/ST/monofásicos (`x02`, `x15`, `x30`, `x40`, `x41`, `x50`, `x53`, `x60`, `x61`).
    - **Adequação Reforma Tributária 2026 (Seção 10 do Guia Prático):** exclui automaticamente valores de `<IBSCBS>` / `IBS` / `CBS` / `IS` de `VL_DOC` e `VL_OPR`.
- **Travas Fiscais Automáticas do PVA:**
  - Bloqueia notas emitidas dentro ou após o período do SPED (`DT_DOC >= DT_INI` do `0000`, pois `COD_SIT = 01` exige emissão estritamente anterior à competência atual).
  - Ignora chaves de acesso ou `Série + Número` já escriturados no arquivo SPED original ou duplicados dentro do lote.
  - Barra XMLs de outro CNPJ emitente, outros modelos (`!= 65`), ambiente de homologação (`tpAmb = 2`), dígito verificador Mod-11 inválido e notas acompanhadas de XML de **evento de cancelamento (`110111` / `110112`)** no mesmo lote.
- **Tratamento Flexível da Apuração no Bloco E (`E110` e `E116`):**
  1. **Somar no `DEB_ESP` (`E110`) + Gerar `E116` por Competência *(Recomendado)*:** mantém `VL_TOT_DEBITOS` e eventual saldo credor intactos, soma o ICMS extemporâneo no Campo 15 (`DEB_ESP`) e gera automaticamente um registro `E116` por competência de origem (`MES_REF = mmaaaa`), com parâmetros editáveis e lista oficial da **SEFIN-RO** (`1662` — *ICMS Denúncia Espontânea / Extemporâneo*, `1212` — *ICMS Comércio Normal*, etc.).
  2. **Somar apenas no `DEB_ESP` (`E110`):** atualiza o `DEB_ESP` e deixa o `E116` para preenchimento manual dentro do PVA.
  3. **Não alterar Bloco E:** injeta apenas `C100`/`C190` e recalcula o Bloco 9.
- **Preservação do Bloco 1 (`1601`) e Auto-Auditoria do Bloco 9:**
  - Mantém intactos os registros financeiros `1601` da competência corrente.
  - Recalcula `C990`, `E990`, `9900`, `9990` e `9999` e executa uma **auto-auditoria estrutural e aritmética completa** antes de gravar o arquivo final.

---

## Requisitos

- **Windows 10 / 11** (ou Linux/macOS para uso via terminal/navegador)
- **Python 3.10+** instalado no sistema (utiliza exclusivamente a biblioteca padrão do Python — não requer `pip install`).

---

## Como Executar

### Opção 1 — Atalho no Windows (Duplo Clique)
Dê duplo clique no arquivo:
```text
Iniciar_Injetor_SPED.bat
```
O servidor local iniciará automaticamente e abrirá o painel no navegador em `http://127.0.0.1:8765`.

### Opção 2 — Via Terminal / PowerShell
```powershell
python app_interface.py
```
Opções adicionais de linha de comando:
```powershell
python app_interface.py --port 8765 --no-browser
```

---

## Passo a Passo de Uso

1. **Etapa 1 — Arquivo SPED Base (`.txt`):**
   - Clique em **Selecionar SPED no Windows...** (ou cole o caminho do arquivo no disco) para carregar o SPED fechado pelo ERP.
   - Confira na tela a Razão Social, CNPJ, UF, competência (`0000`), quantidade atual de documentos e valores do `E110`.
2. **Etapa 2 — Lote de XMLs de NFC-e Extemporâneas:**
   - Clique em **Selecionar Pasta de XMLs...** ou **Selecionar Arquivos XML / ZIP...** (também suporta *drag-and-drop* ou caminho de pasta no disco).
   - Revise os cartões de resumo e as 3 abas de auditoria prévia:
     - **Notas Aceitas:** lista paginada e pesquisável com botão **Ver `|C100|`** para inspecionar as linhas exatas do SPED antes da gravação.
     - **Resumo Analítico `C190`:** totais consolidados por `CST_ICMS`, `CFOP` e `Alíquota`.
     - **Ignorados / Bloqueados:** motivo fiscal detalhado de cada arquivo descartado (já escriturada, período atual, evento, cancelada ou outro CNPJ).
3. **Etapa 3 — Apuração Bloco E e Geração:**
   - Escolha o modo do Bloco E (`DEB_ESP + E116`, `Apenas DEB_ESP` ou `Não alterar Bloco E`).
   - Quando `E116` estiver ativo, revise/ajuste `COD_OR` (padrão `090`), `DT_VCTO`, `COD_REC` (padrão SEFIN-RO `1662` ou `1212`) e `TXT_COMPL` para cada competência `MM/AAAA`.
   - Clique em **Gerar Novo SPED Auditado (.txt)** e importe o novo arquivo gerado diretamente no **PVA EFD ICMS/IPI**.

---

## Estrutura do Projeto

| Arquivo | Descrição |
| :--- | :--- |
| `sped_extemporaneo.py` | Motor fiscal de parsing XML NFC-e, validação de regras do Guia Prático v3.2.4, injeção nos Blocos C/E, recálculo do Bloco 9 e auto-auditoria PVA. |
| `app_interface.py` | Servidor HTTP local (`127.0.0.1`) multithread sem dependências externas. |
| `ui_index.html` | Interface visual responsiva com tabelas fixas acessíveis, prévia de linhas SPED e editor de `E116` por competência. |
| `Iniciar_Injetor_SPED.bat` | Atalho de inicialização rápida para Windows. |
| `.gitignore` | Bloqueio preventivo para impedir o versionamento acidental de arquivos `.txt` (SPED), `.xml`, `.zip` e `.pdf` com dados fiscais reais. |

---

## Segurança e Sigilo Fiscal (`.gitignore`)

Por padrão, o arquivo `.gitignore` bloqueia extensões `*.txt`, `*.xml`, `*.zip` e `*.pdf`, garantindo que **nenhuma escrituração SPED real, XML assinado ou relatório de validação** seja enviado acidentalmente para repositórios Git.
