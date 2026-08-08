"""
Gera o PDF do boleto A PARTIR DO HTML, sem navegador (PyMuPDF/fitz).

Alternativa ao boleto_pdf (Playwright): em vez de deixar o JS do site
montar o PDF no Chrome, baixamos o HTML por requests, embutimos as
imagens (codigo de barras, logos) como data URI e renderizamos com o
motor de HTML do PyMuPDF. 100% sem navegador.

O layout nao fica pixel-a-pixel igual ao "print" do site (o motor tem
suporte a CSS limitado), mas o documento contem todos os dados do boleto
-- inclusive a imagem do codigo de barras.
"""

import base64
from urllib.parse import urljoin

import fitz
from bs4 import BeautifulSoup

from auxiliadora_login import BASE_URL
from boleto import gerar_url_documento

BOLETOS_URL = f"{BASE_URL}/Boletos.aspx"


def _inline_imagens(soup, sessao) -> None:
    """Troca cada <img src=relativo> por data URI, buscando o binario com a
    sessao autenticada (a imagem do codigo de barras e protegida)."""
    for img in soup.find_all("img"):
        src = img.get("src")
        if not src or src.startswith("data:"):
            continue
        try:
            resp = sessao.get(urljoin(BOLETOS_URL, src), timeout=30)
            if resp.ok and resp.content:
                mime = (resp.headers.get("Content-Type") or "image/png").split(";")[0]
                b64 = base64.b64encode(resp.content).decode()
                img["src"] = f"data:{mime};base64,{b64}"
            else:
                img.decompose()
        except Exception:
            img.decompose()


# CSS de normalizacao: a ficha e de largura fixa; sem isso o motor
# espreme as colunas e quebra o texto caractere a caractere. Fonte
# monoespacada pequena + nowrap mantem as colunas inteiras.
_CSS = """
* { font-family: "Courier New", monospace; font-size: 6pt;
    line-height: 1.05; }
table { table-layout: auto; border-collapse: collapse; }
td, th { white-space: nowrap; padding: 0 1px; vertical-align: top; }
img { max-width: 260px; }
"""


def html_para_pdf(html: str, sessao, caminho_pdf: str) -> str:
    """Renderiza o HTML do boleto em PDF A4. Remove scripts, embute as
    imagens, injeta CSS de normalizacao e desenha pagina a pagina."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "noscript", "link", "style"]):
        tag.decompose()
    _inline_imagens(soup, sessao)

    estilo = soup.new_tag("style")
    estilo.string = _CSS
    (soup.head or soup).insert(0, estilo)

    # A4 em paisagem: a ficha e larga; retrato corta as colunas.
    story = fitz.Story(html=str(soup))
    escritor = fitz.DocumentWriter(caminho_pdf)
    media = fitz.paper_rect("a4-l")
    area = media + (20, 20, -20, -20)
    faltando = 1
    while faltando:
        dispositivo = escritor.begin_page(media)
        faltando, _ = story.place(area)
        story.draw(dispositivo)
        escritor.end_page()
    escritor.close()
    return caminho_pdf


def salvar_pdf(portal, boleto: dict, caminho_pdf: str) -> dict:
    """Baixa o HTML do boleto (bh fresco) e o renderiza em PDF, sem
    navegador. Devolve {arquivo, bh, html}.

    Nao altera a navegacao da consulta (usa postback nao-commit)."""
    ref = gerar_url_documento(portal, boleto)
    resp = portal.sessao.get(ref["url"], headers={"Referer": BOLETOS_URL}, timeout=40)
    resp.raise_for_status()
    resp.encoding = "utf-8"   # a pagina do boleto e UTF-8 (acentos corretos)
    html = resp.text
    html_para_pdf(html, portal.sessao, caminho_pdf)
    return {"arquivo": caminho_pdf, "bh": ref["bh"], "html": html}


if __name__ == "__main__":
    import os

    from auxiliadora_login import PortalAuxiliadora
    from boletos import ConsultaBoletos

    os.makedirs("boletos_pdf_html", exist_ok=True)
    with PortalAuxiliadora() as portal:
        portal.login("34814396000203", "@Cyrela2022", perfil="STUDIOS")
        consulta = ConsultaBoletos(portal)
        consulta.abrir()
        consulta.filtrar(ano="2026", status="Em Aberto")
        boleto = consulta.listar_pagina()[0]
        destino = f"boletos_pdf_html/{boleto['unidade'].replace('/', '-')}.pdf"
        print(f"gerando PDF (via HTML, sem navegador) do boleto {boleto['unidade']} ...")
        res = salvar_pdf(portal, boleto, destino)
        tam = os.path.getsize(destino)
        assinatura = open(destino, "rb").read(5)
        doc = fitz.open(destino)
        texto = "\n".join(p.get_text() for p in doc)
        alvos = ["VENCIMENTO", "VALOR DO DOCUMENTO", "908,78",
                 "NOSSO", "DESCRI", "Cedente"]
        print(f"  arquivo : {destino}")
        print(f"  tamanho : {tam} bytes | paginas: {doc.page_count} | PDF? {assinatura==b'%PDF-'}")
        print("  integridade (string aparece inteira no texto):")
        for a in alvos:
            print(f"    {a:20} -> {a in texto}")
        doc.close()
