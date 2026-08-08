# Condomínio Auxiliadora RS

Automação de download e processamento de boletos de condomínio no portal
da **Auxiliadora Predial** (`portal.auxiliadorapredial.com.br`), gerando o
arquivo de retorno (layout SAP/Fênix) para importação.

Substitui o fluxo equivalente do Automation Anywhere: lê a planilha de
entrada, resolve o empreendimento pelo De/Para, faz login, seleciona o
perfil, filtra os boletos da unidade, baixa o PDF e preenche o AR.

## Arquitetura

Quase tudo em **HTTP puro (`requests`)**. Um navegador (**Playwright +
Chrome**) é usado **apenas** para gerar o arquivo PDF do boleto — porque
o portal monta o PDF no navegador via JavaScript (`html2canvas` +
`jsPDF`), não há PDF no servidor para baixar.

| Módulo | Papel |
|---|---|
| `apoio.py` | Lê o `Config.xlsx` (senha, site, caminhos) e o De/Para (`Unidades em estoque.xlsm`) |
| `auxiliadora_login.py` | Login (CNPJ → senha → seleção de perfil) e o motor de postback WebForms (normal, AJAX Delta, não-commit) |
| `boletos.py` | Consulta: filtro de ano/status e paginação da grade de boletos |
| `boleto.py` | Download do HTML do boleto e extração dos dados (linha digitável, código de barras, valores, taxas) |
| `boleto_pdf.py` | Geração do PDF via Playwright (replica o download do site) |
| `boleto_pdf_html.py` | Alternativa: gera o PDF a partir do HTML com PyMuPDF, sem navegador (layout mais simples) |
| `processar_entrada.py` | **Orquestrador**: entrada → login/consulta/download → arquivo de retorno |
| `baixar_tudo.py` | Utilitário de download em lote por perfil |

## Fluxo (`processar_entrada.py`)

Para cada linha (unidade) da planilha de entrada:

1. Pula cabeçalho e linhas já processadas (`Processamento` contém "OK").
2. Se o site da linha ≠ site do Config → marca "OK - Outra ADM".
3. Resolve o empreendimento pela `Referência` no De/Para. Não achou →
   "Empreendimento não encontrado".
4. Agrupa por empreendimento; para cada grupo: login (CNPJ da linha +
   senha do Config), **seleciona o perfil pelo texto do Condomínio da
   entrada**, filtra boletos (ano = Exercício, status "Em Aberto"),
   percorre as páginas e baixa o PDF de cada unidade pedida.
5. Grava uma linha por boleto no arquivo de retorno (cópia do
   `TemplateRetorno.xlsx`) e marca a entrada como "I: OK".

Saída em `arquivos excel/retorno/<nome-da-entrada>/`:
`{Referência}{MMAA}.pdf` + `COND_Retorno_<...>.xlsx`.

## Uso

```bash
pip install requests beautifulsoup4 openpyxl playwright pymupdf
# Playwright usa o Chrome já instalado (channel="chrome")

python processar_entrada.py                       # toda a pasta entrada/
python processar_entrada.py --limite 10           # teste com 10 unidades
python processar_entrada.py --so-empreendimento 6901
python processar_entrada.py --sem-pdf             # só dados, sem navegador
python processar_entrada.py --pdf-motor html      # PDF sem navegador (PyMuPDF)
```

## Pastas

```
arquivos excel/
├── apoio/      Config.xlsx, De/Para, TemplateRetorno.xlsx
├── entrada/    planilhas a processar
└── retorno/    saída (PDFs + AR), por nome de entrada
```
