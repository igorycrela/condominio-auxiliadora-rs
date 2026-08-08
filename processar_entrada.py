"""
Orquestrador de ponta a ponta -- espelha o fluxo do Automation Anywhere.

PARA CADA planilha de entrada (pasta 'entrada'), PARA CADA guia, PARA CADA
linha (unidade):

  1. pula cabecalho e linhas ja processadas (Processamento contem "OK");
  2. se o Site da linha != Site do Config  -> marca "OK - Outra ADM";
  3. resolve o EMPREENDIMENTO (perfil no portal) pela Referencia, no
     De/Para (Unidades em estoque). Nao achou -> "Empreendimento nao
     encontrado";
  4. agrupa por empreendimento; para cada grupo faz login (CNPJ da linha +
     senha do Config), seleciona o perfil, filtra boletos (ano=Exercicio,
     status "Em Aberto") e, varrendo as paginas, baixa o PDF de cada
     unidade pedida e extrai os dados;
  5. grava uma linha por boleto no arquivo de RETORNO (copia do ModeloAR)
     e marca a linha da entrada como "I: OK".

SAIDA (pasta 'retorno'):
    retorno/<AAAA-MM-DD>/AR_<nome-da-entrada>.xlsx   (uma linha por boleto)
    retorno/<AAAA-MM-DD>/pdfs/<empreend>_<unidade>.pdf

Uso:
    python processar_entrada.py
    python processar_entrada.py --entrada "arquivos excel/entrada/COND_nova Olaria - ago.26.xlsx"
    python processar_entrada.py --so-empreendimento 6901        # so o MALL
    python processar_entrada.py --limite 3                      # 3 unidades
    python processar_entrada.py --sem-pdf                       # so extrai dados
"""

import argparse
import glob
import os
import re

import openpyxl

import boleto_pdf_html
from apoio import DePara, ler_config
from auxiliadora_login import PortalAuxiliadora
from boleto import baixar_boleto, extrair_dados
from boleto_pdf import GeradorPDFBoleto
from boletos import ConsultaBoletos

# Caminhos relativos a ESTE arquivo (projeto portavel, sem depender de
# C:\Git\cyrela-iptus).
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PASTA_DADOS = os.path.join(BASE_DIR, "arquivos excel")
PASTA_ENTRADA = os.path.join(PASTA_DADOS, "entrada")
PASTA_RETORNO = os.path.join(PASTA_DADOS, "retorno")

# Template do arquivo de RETORNO (layout SAP/Fenix de importacao): molde
# limpo com apenas o CABECALHO (43 colunas) em apoio. As colunas
# constantes (regras de negocio) ficam em CONSTANTES_AR, abaixo.
TEMPLATE_RETORNO = os.path.join(PASTA_DADOS, "apoio", "TemplateRetorno.xlsx")

STATUS_REGRA = "Em Aberto"   # regra de quais boletos processar

# Colunas por-boleto do AR (0-based). O resto vem de CONSTANTES_AR.
AR = {"empreendimento": 2, "ref_mes": 13, "databasse_y": 24, "barras": 25,
      "montante_bruto": 27, "databasse_ac": 28, "referencia": 30,
      "montante": 33, "nota_remessa": 35, "multas": 36, "juros": 37,
      "correcao": 38, "local_arquivo": 39}

# Colunas constantes do AR (0-based -> valor), iguais em toda linha.
# Capturadas do AR de exemplo real.
CONSTANTES_AR = {0: "ATIVO", 1: "CONDOMINIO", 6: "10", 7: "5200501008",
                 8: "ED", 21: "1", 22: "VB", 23: "F", 32: "2022", 34: "1",
                 41: "CONDOMINIO"}

# Colunas da planilha de entrada (0-based).
COL = {"periodo": 0, "cnpj": 1, "parcela": 2, "exercicio": 3, "local": 4,
       "regiao": 5, "referencia": 6, "id_unidade": 7, "site": 8,
       "processamento": 9, "condominio": 10}


def _slug(texto: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]+", "-", str(texto)).strip("-") or "x"


def _codigo_perfil(empreendimento: str) -> str:
    """'6901-CONDOMINIO NOVA OLARIA MALL' -> '6901' (chave estavel para
    casar com o perfil no portal)."""
    return re.split(r"[-\s]", str(empreendimento).strip(), 1)[0]


def _brl(valor) -> str:
    """Numero -> '657,89' (sem separador de milhar, virgula decimal),
    como no AR de exemplo. None -> '0,00'."""
    if valor is None:
        return "0,00"
    return f"{float(valor):.2f}".replace(".", ",")


def _ref_mes(referencia: str, periodo) -> str:
    """Referencia + MMYY do periodo. periodo 202608 -> '0826'."""
    p = str(periodo or "").strip()
    sufixo = (p[4:6] + p[2:4]) if len(p) >= 6 else ""
    return f"{referencia}{sufixo}"


def _data_pt(data: str) -> str:
    """'10/08/2026' -> '10.08.2026'."""
    return (data or "").replace("/", ".")


class ArquivoRetorno:
    """Arquivo de RETORNO no layout SAP/Fenix.

    Usa o template (exemplo real) para herdar o cabecalho e TODAS as
    colunas constantes (ATIVO, CONDOMINIO, OPERACAO=10, CONTARAZAO, ED,
    ITEM=1, VB, F, ANO, CAMPO TEXTO...). Cada boleto vira uma linha; so as
    colunas por-boleto (AR{}) sao sobrescritas.
    """

    def __init__(self, template: str, destino: str):
        wb = openpyxl.load_workbook(template)
        ws = wb.active
        self._cabecalho = [c.value for c in ws[1]]  # cabecalho do template
        wb.close()
        # constantes vem do codigo (o template so traz o cabecalho)
        self._constantes = [CONSTANTES_AR.get(j)
                            for j in range(len(self._cabecalho))]

        self.caminho = destino
        self._wb = openpyxl.Workbook()
        self._ws = self._wb.active
        self._ws.append(self._cabecalho)
        self._proxima = 2

    def acrescentar_boleto(self, entrada: dict, dados: dict,
                           empreendimento: str, pdf_path: str) -> None:
        linha = list(self._constantes)  # herda as constantes do template
        while len(linha) < len(self._cabecalho):
            linha.append(None)

        ref_mes = _ref_mes(entrada["referencia"], entrada["periodo"])
        venc = _data_pt(dados.get("vencimento"))
        barras = re.sub(r"\D", "", dados.get("linha_digitavel") or "")
        valor_bruto = dados.get("valor_documento")
        valor_pagar = dados.get("valor_cobrado") or valor_bruto

        linha[AR["empreendimento"]] = empreendimento
        linha[AR["ref_mes"]] = ref_mes
        linha[AR["referencia"]] = ref_mes
        linha[AR["nota_remessa"]] = ref_mes
        linha[AR["databasse_y"]] = venc
        linha[AR["databasse_ac"]] = venc
        linha[AR["barras"]] = barras
        linha[AR["montante_bruto"]] = _brl(valor_bruto)
        linha[AR["montante"]] = _brl(valor_pagar)
        linha[AR["multas"]] = _brl(dados.get("mora_multa"))
        linha[AR["juros"]] = _brl(None)      # boleto nao itemiza juros
        linha[AR["correcao"]] = _brl(None)   # nem correcao separadamente
        linha[AR["local_arquivo"]] = pdf_path

        for j, valor in enumerate(linha, start=1):
            self._ws.cell(row=self._proxima, column=j, value=valor)
        self._proxima += 1

    def salvar(self) -> None:
        self._wb.save(self.caminho)


def _ler_linhas_entrada(ws) -> list:
    """Le as linhas de dados da guia (pula cabecalho, para na 1a sem ID)."""
    linhas = []
    for excel_row, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        def val(nome):
            i = COL[nome]
            return row[i] if i < len(row) else None
        id_unidade = val("id_unidade")
        if not id_unidade or not str(id_unidade).strip():
            break  # fim dos dados
        linhas.append({
            "excel_row": excel_row,
            "periodo": val("periodo"),
            "cnpj": str(val("cnpj")).strip() if val("cnpj") else "",
            "exercicio": val("exercicio"),
            "referencia": str(val("referencia")).strip() if val("referencia") else "",
            "id_unidade": str(id_unidade).strip(),
            "site": (val("site") or "").strip(),
            "processamento": (val("processamento") or ""),
            "condominio": val("condominio"),
        })
    return linhas


def processar_guia(ws, cfg, depara, gerar_pdf, pdf_motor, limite, so_empreendimento,
                   retorno: ArquivoRetorno, pasta_saida, basename, marcar) -> dict:
    """Processa uma guia da entrada. `marcar(excel_row, texto)` grava a
    coluna Processamento na planilha de entrada."""
    linhas = _ler_linhas_entrada(ws)
    contagem = {"outra_adm": 0, "sem_depara": 0, "ja_ok": 0,
                "boletos": 0, "sem_boleto": 0, "falhas": 0, "unidades": 0}

    # separa pendentes e agrupa por empreendimento (perfil)
    pendentes = []
    for ln in linhas:
        if "OK" in str(ln["processamento"]):
            contagem["ja_ok"] += 1
            continue
        if cfg["site"] and ln["site"] and ln["site"] != cfg["site"].strip():
            marcar(ln["excel_row"], "OK - Outra ADM")
            contagem["outra_adm"] += 1
            continue
        # De/Para e a REGRA (a unidade precisa existir no estoque); se nao
        # achar, nao processa.
        if not depara.empreendimento(ln["referencia"]):
            marcar(ln["excel_row"], "Empreendimento nao encontrado")
            contagem["sem_depara"] += 1
            continue
        # O empreendimento usado para SELECIONAR o perfil e preencher o AR
        # vem do TEXTO da entrada (coluna Condominio).
        empreendimento = (ln["condominio"] or "").strip()
        if not empreendimento:
            marcar(ln["excel_row"], "Condominio vazio na entrada")
            contagem["sem_depara"] += 1
            continue
        ln["empreendimento"] = empreendimento
        ln["cod_perfil"] = _codigo_perfil(empreendimento)
        if so_empreendimento and ln["cod_perfil"] != str(so_empreendimento):
            continue
        pendentes.append(ln)

    if limite:
        pendentes = pendentes[:limite]

    # agrupa preservando ordem de aparicao
    grupos = {}
    for ln in pendentes:
        grupos.setdefault(ln["cod_perfil"], []).append(ln)

    for cod_perfil, rows in grupos.items():
        empreend = rows[0]["empreendimento"]
        cnpj = rows[0]["cnpj"]
        exercicio = str(rows[0]["exercicio"] or "").strip()
        pedidos = {r["id_unidade"]: r for r in rows}
        print(f"\n  empreendimento {empreend} ({len(pedidos)} unidade(s), "
              f"CNPJ {cnpj}, ano {exercicio})")

        try:
            with PortalAuxiliadora() as portal:
                # seleciona o perfil pelo TEXTO do empreendimento (entrada)
                sit = portal.login(cnpj, cfg["senha"], perfil=empreend)
                if sit["estado"] != "autenticado":
                    raise RuntimeError(f"login parou em {sit['estado']}")
                consulta = ConsultaBoletos(portal)
                consulta.abrir()
                consulta.filtrar(ano=exercicio or None, status=STATUS_REGRA)

                # motor 'chrome' precisa manter um navegador aberto; 'html'
                # (padrao) renderiza direto do HTML, sem navegador.
                gerador = (GeradorPDFBoleto(portal)
                           if gerar_pdf and pdf_motor == "chrome" else None)
                if gerador:
                    gerador.abrir()
                try:
                    for _pag, boletos in consulta.iter_paginas():
                        for b in boletos:
                            entrada = pedidos.get(b["unidade"])
                            if not entrada:
                                continue
                            try:
                                # PDF nomeado como no exemplo: {Ref}{MMYY}.pdf
                                ref_mes = _ref_mes(entrada["referencia"],
                                                   entrada["periodo"])
                                pdf_nome = f"{ref_mes}.pdf"
                                local_pdf = os.path.join(pasta_saida, pdf_nome)
                                # LOCALDOARQUIVO = caminho REAL onde o PDF da
                                # guia esta sendo salvo (dinamico).
                                pdf_producao = os.path.abspath(local_pdf)
                                if gerar_pdf and pdf_motor == "html":
                                    res = boleto_pdf_html.salvar_pdf(
                                        portal, b, local_pdf)
                                    dados = extrair_dados(res["html"])
                                elif gerador:  # motor chrome
                                    res = gerador.salvar(b, local_pdf)
                                    dados = extrair_dados(res["html"])
                                else:  # --sem-pdf: so dados, via requests
                                    doc = baixar_boleto(portal, b)
                                    dados = extrair_dados(doc["html"])
                                retorno.acrescentar_boleto(
                                    entrada, dados, entrada["empreendimento"],
                                    pdf_producao)
                                retorno.salvar()
                                marcar(entrada["excel_row"], "I: OK")
                                contagem["boletos"] += 1
                                entrada["_ok"] = True
                                print(f"    {b['unidade']} -> boleto ok "
                                      f"({b['valor']})")
                            except Exception as erro:
                                contagem["falhas"] += 1
                                marcar(entrada["excel_row"],
                                       f"ERRO: {type(erro).__name__}")
                                print(f"    {b['unidade']} FALHOU: {erro}")
                finally:
                    if gerador:
                        gerador.fechar()
        except Exception as erro:
            for r in rows:
                if not r.get("_ok"):
                    marcar(r["excel_row"], f"ERRO login/perfil: {type(erro).__name__}")
            contagem["falhas"] += len(rows)
            print(f"    !! falhou o grupo {empreend}: {erro}")
            continue

        # unidades pedidas que nao apareceram na grade de boletos
        for uid, r in pedidos.items():
            if not r.get("_ok"):
                marcar(r["excel_row"], "Sem boleto para a unidade")
                contagem["sem_boleto"] += 1

        contagem["unidades"] += len(pedidos)

    return contagem


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--entrada", help="arquivo de entrada (default: todos em entrada/)")
    ap.add_argument("--so-empreendimento", help="processa so o perfil desse codigo (ex.: 6901)")
    ap.add_argument("--limite", type=int, default=0, help="max de unidades por guia")
    ap.add_argument("--sem-pdf", action="store_true", help="so extrai dados, sem PDF")
    ap.add_argument("--pdf-motor", choices=["html", "chrome"], default="chrome",
                    help="chrome (default, Playwright -- replica exatamente o "
                         "PDF do site) ou html (sem navegador, via PyMuPDF, "
                         "layout mais simples)")
    ap.add_argument("--saida", default=os.path.join(PASTA_RETORNO, "_gerado"),
                    help="pasta base do retorno (default: retorno/_gerado para "
                         "nao sobrescrever o exemplo; producao: a pasta 'retorno')")
    args = ap.parse_args()

    cfg = ler_config()
    print("Config:", {k: cfg[k] for k in ("site", "senha", "ar_modelo", "depara")})
    depara = DePara(cfg["depara"])
    print(f"De/Para: {len(depara)} referencias")

    entradas = ([args.entrada] if args.entrada
                else glob.glob(os.path.join(PASTA_ENTRADA, "*.xlsx")))
    if not entradas:
        print("Nenhum arquivo de entrada encontrado."); return

    for caminho_entrada in entradas:
        nome = os.path.splitext(os.path.basename(caminho_entrada))[0]
        print(f"\n{'='*60}\nENTRADA: {nome}")
        wb = openpyxl.load_workbook(caminho_entrada)  # gravavel (marca Processamento)

        # pasta = nome da entrada; PDFs e AR juntos, como no exemplo real
        pasta_saida = os.path.join(args.saida, nome)
        os.makedirs(pasta_saida, exist_ok=True)
        ar_nome = (nome.replace("COND_", "COND_Retorno_", 1)
                   if nome.startswith("COND_") else f"Retorno_{nome}")
        destino_ar = os.path.join(pasta_saida, f"{ar_nome}.xlsx")
        retorno = ArquivoRetorno(TEMPLATE_RETORNO, destino_ar)

        for ws in wb.worksheets:
            print(f"\n guia: {ws.title}")
            if not ws.cell(row=1, column=COL["processamento"] + 1).value:
                ws.cell(row=1, column=COL["processamento"] + 1, value="Processamento")

            def marcar(excel_row, texto, _ws=ws, _wb=wb, _cam=caminho_entrada):
                _ws.cell(row=excel_row, column=COL["processamento"] + 1, value=texto)
                _wb.save(_cam)  # incremental, resiliente a interrupcao

            contagem = processar_guia(
                ws, cfg, depara, not args.sem_pdf, args.pdf_motor, args.limite,
                args.so_empreendimento, retorno, pasta_saida, nome, marcar)
            print(f"\n  resumo guia '{ws.title}': {contagem}")

        retorno.salvar()
        wb.save(caminho_entrada)
        print(f"\n  AR salvo: {destino_ar}")

    print(f"\nConcluido. Retorno em: {args.saida}")


if __name__ == "__main__":
    main()
