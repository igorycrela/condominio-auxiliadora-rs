"""
Download e extracao de UM boleto (a "ficha de compensacao").

FLUXO (descoberto inspecionando o portal)
-----------------------------------------
Nao ha arquivo PDF: o boleto e uma pagina HTML. Para obte-la:

  1. postar o botao Download da linha
     (ctl00$ContentPlaceHolder1$rptBoletos$ctlNN$btnDownload) -- postback
     COMPLETO. A resposta e um re-render da Boletos.aspx que embute a URL
     do documento, com um token `bh` recem-gerado pelo servidor;
  2. GET nessa URL (VisualizarBoletoServicoImprimir.aspx?bh=...&download=1)
     -> devolve o HTML do boleto.

O passo 1 usa requisitar_postback() (nao-commit): baixar um boleto NAO
pode mexer na pagina/filtro que a consulta esta percorrendo.

O HTML do boleto ja traz tudo que interessa (linha digitavel, codigo de
barras, nosso numero, vencimento, valores, taxas), entao a extracao sai
dele direto -- sem parsear PDF.

Uso:
    from auxiliadora_login import PortalAuxiliadora
    from boletos import ConsultaBoletos
    from boleto import baixar_boleto, extrair_dados

    with PortalAuxiliadora() as portal:
        portal.login(cnpj, senha, perfil="STUDIOS")
        consulta = ConsultaBoletos(portal); consulta.abrir()
        consulta.filtrar(ano="2026")
        for b in consulta.listar_pagina():          # boletos da pagina atual
            doc = baixar_boleto(portal, b)           # {url, html}
            dados = extrair_dados(doc["html"])
            ...
"""

import re
from urllib.parse import urljoin

from auxiliadora_login import BASE_URL

BOLETOS_URL = f"{BASE_URL}/Boletos.aspx"

# URL do documento embutida na resposta do clique em Download.
_URL_DOC = re.compile(r'VisualizarBoletoServicoImprimir\.aspx\?bh=[^"\'<>\\ ]+')


def gerar_url_documento(portal, boleto: dict) -> dict:
    """Posta o botao Download e devolve {url, bh} do documento -- SEM
    baixar o conteudo.

    Separado de baixar_boleto porque o `bh` pode ser de uso unico: quando
    o PDF sera gerado pelo navegador (ver boleto_pdf), o GET aqui
    consumiria o token antes do Playwright. Gera-se um bh fresco por
    finalidade. Nao altera a navegacao (postback nao-commit).
    """
    alvo = boleto.get("alvo_download")
    if not alvo:
        raise ValueError("Boleto sem 'alvo_download' -- veio da listagem?")

    resposta = portal.requisitar_postback(alvo=alvo)
    achado = _URL_DOC.search(resposta.text)
    if not achado:
        raise RuntimeError(
            "URL do documento (bh) nao veio na resposta do Download. O "
            "boleto pode nao estar na pagina atual, ou a sessao caiu."
        )
    url_rel = achado.group(0)
    return {
        "url": urljoin(BOLETOS_URL, url_rel),
        "bh": re.search(r"bh=([^&]+)", url_rel).group(1),
    }


def baixar_boleto(portal, boleto: dict) -> dict:
    """Baixa o documento HTML de um boleto que esteja na PAGINA ATUAL da
    consulta.

    `boleto` e um item devolvido por ConsultaBoletos.listar_*; usa o
    campo `alvo_download`. Devolve {url, bh, html}. Nao altera a
    navegacao da consulta (o postback do Download e nao-commit).
    """
    ref = gerar_url_documento(portal, boleto)

    documento = portal.sessao.get(
        ref["url"],
        headers={"Referer": BOLETOS_URL},
        timeout=40,
    )
    documento.raise_for_status()
    bh = ref["bh"]
    # A pagina declara utf-8 mas serve latin-1; corrige para nao perder
    # acentos nas descricoes das taxas.
    if documento.encoding and documento.encoding.lower() in ("utf-8", "iso-8859-1"):
        documento.encoding = "latin-1"
    return {"url": documento.url, "bh": bh, "html": documento.text}


# -- extracao ----------------------------------------------------------

def _linhas(html: str) -> list:
    """Texto do boleto em linhas nao vazias e normalizadas."""
    from bs4 import BeautifulSoup
    texto = BeautifulSoup(html, "html.parser").get_text("\n")
    return [re.sub(r"[ \t]+", " ", l).strip()
            for l in texto.split("\n") if l.strip()]


def _valor_apos(linhas: list, rotulo: str) -> str:
    """Valor que aparece na linha seguinte a um rotulo (layout label/valor
    em linhas separadas)."""
    alvo = rotulo.lower()
    for i, linha in enumerate(linhas[:-1]):
        if linha.lower().startswith(alvo):
            return linhas[i + 1].strip()
    return ""


def _num(texto: str) -> float | None:
    """'1.540,12' -> 1540.12"""
    m = re.search(r"[\d.]*\d,\d{2}", texto or "")
    if not m:
        return None
    return float(m.group(0).replace(".", "").replace(",", "."))


def extrair_dados(html: str) -> dict:
    """Extrai os campos do HTML do boleto.

    Campos financeiros (nosso numero, linha digitavel, codigo de barras,
    vencimento, valores) sao ASCII e saem confiaveis; descricoes com
    acento dependem do encoding (ver baixar_boleto).
    """
    linhas = _linhas(html)
    juntado = "\n".join(linhas)

    def busca(padrao, grupo=1, flags=0):
        m = re.search(padrao, juntado, flags)
        return m.group(grupo).strip() if m else ""

    # Linha digitavel: 5.5 5.6 5.6 1 14
    digitavel = busca(r"\d{5}\.\d{5} \d{5}\.\d{6} \d{5}\.\d{6} \d \d{14}", 0)
    # Codigo de barras: vem no src da <img>, que get_text() descarta --
    # por isso busca no HTML cru, nao no texto.
    achado_barras = re.search(r"ImagemCodigoBarra\.ashx\?code=(\d{40,48})", html)
    barras = achado_barras.group(1) if achado_barras else ""

    # Taxas: "<codigo>-<descricao>" seguido do valor na linha de baixo.
    taxas = []
    for i, linha in enumerate(linhas[:-1]):
        m = re.match(r"(\d{5})-(.+)", linha)
        if m and _num(linhas[i + 1]) is not None and "TARIFA" not in linha.upper():
            taxas.append({
                "codigo": m.group(1),
                "descricao": m.group(2).strip(),
                "valor": _num(linhas[i + 1]),
            })

    return {
        "nosso_numero": busca(r"NOSSO NRO:\s*(\d+)")
                        or busca(r"Nosso Numero\s*\n\s*([\d-]+)").replace("-", ""),
        "linha_digitavel": digitavel,
        "codigo_barras": barras,
        "banco": busca(r"\n(\d{3}-\d)\n"),
        "vencimento": busca(r"VENCIMENTO\s*\n\s*(\d{2}/\d{2}/\d{4})")
                      or _valor_apos(linhas, "Vencimento"),
        # Rotulos com acento (COMPETENCIA, CONDOMINIO, CONDOMINO): usa '.'
        # no lugar do caractere acentuado, que \w nao casa se o encoding
        # tropecar.
        "competencia": busca(r"COMPET.{0,3}NCIA:\s*([\d/]+ \([^)]+\))"),
        "condominio": busca(r"CONDOM.{0,3}NIO\s*:\s*(.+)"),
        "unidade": busca(r"ECONOMIA\s*:\s*(.+?)\s+NOSSO"),
        "condomino": busca(r"COND.{0,3}MINO\s*:\s*(.+)"),
        "num_documento": busca(r"Num\. do Documento\s*\n\s*(.+)"),
        "data_documento": busca(r"Data Documento\s*\n\s*(\d{2}/\d{2}/\d{4})"),
        "cedente": _valor_apos(linhas, "Cedente"),
        "agencia_codigo_cedente": busca(r"AG/COD\.BEN:\s*([\d/]+)")
                                  or _valor_apos(linhas, "Ag"),
        "valor_documento": _num(_valor_apos(linhas, "VALOR DO DOCUMENTO")),
        "total_sem_tarifa": _num(_valor_apos(linhas, "TOTAL S/TARIFA")),
        # Bloco de pagamento da ficha de compensacao. Em 2a via nao vencida
        # vem vazio (None) -> tratar como 0 no consumo. Em boleto vencido
        # traz os encargos.
        "valor_cobrado": _num(_valor_apos(linhas, "(=) Valor Cobrado")),
        "mora_multa": _num(_valor_apos(linhas, "(+) Mora")),
        "desconto": _num(_valor_apos(linhas, "(-) Desconto")),
        "taxas": taxas,
    }


def baixar_e_extrair(portal, boleto: dict, salvar_html: str = None) -> dict:
    """Conveniencia: baixa o documento e devolve os dados extraidos,
    incluindo url/bh. Opcionalmente grava o HTML do boleto em disco."""
    doc = baixar_boleto(portal, boleto)
    if salvar_html:
        with open(salvar_html, "w", encoding="utf-8") as arquivo:
            arquivo.write(doc["html"])
    dados = extrair_dados(doc["html"])
    dados["_url"] = doc["url"]
    dados["_bh"] = doc["bh"]
    if salvar_html:
        dados["_arquivo"] = salvar_html
    return dados


if __name__ == "__main__":
    # Demo: baixa e extrai o 1o boleto de STUDIOS/2026.
    import json

    from auxiliadora_login import PortalAuxiliadora
    from boletos import ConsultaBoletos

    with PortalAuxiliadora() as portal:
        portal.login("34814396000203", "@Cyrela2022", perfil="STUDIOS")
        consulta = ConsultaBoletos(portal)
        consulta.abrir()
        consulta.filtrar(ano="2026")
        boleto = consulta.listar_pagina()[0]
        print(f"baixando boleto da unidade {boleto['unidade']} "
              f"(venc {boleto['vencimento']}, valor {boleto['valor']}) ...")

        dados = baixar_e_extrair(portal, boleto, salvar_html="boleto_teste.html")
        print("\n--- dados extraidos ---")
        print(json.dumps(dados, indent=2, ensure_ascii=False))
