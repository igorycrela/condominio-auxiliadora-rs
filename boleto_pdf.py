"""
Geracao do PDF do boleto -- exatamente como o site faz.

POR QUE PRECISA DE NAVEGADOR
----------------------------
Nao existe PDF no servidor. A pagina VisualizarBoletoServicoImprimir.aspx,
quando aberta com ?download=1, roda no NAVEGADOR:

    html2canvas(document.body) -> PNG -> jsPDF -> save('boleto.pdf')

Ou seja, o "PDF" e um print (imagem A4) da propria pagina, montado por
JavaScript. requests nao executa JS, entao aqui usamos Playwright + o
Chrome ja instalado, reaproveitando os COOKIES da sessao autenticada do
requests (mesmo ASP.NET_SessionId), e INTERCEPTAMOS o download que a
pagina dispara -- o arquivo fica identico ao do uso manual.

Para nao consumir o token `bh` duas vezes, gera-se um bh fresco (via
requests) e o Playwright abre essa URL uma unica vez.

Uso:
    from auxiliadora_login import PortalAuxiliadora
    from boletos import ConsultaBoletos
    from boleto_pdf import GeradorPDFBoleto

    with PortalAuxiliadora() as portal:
        portal.login(cnpj, senha, perfil="STUDIOS")
        consulta = ConsultaBoletos(portal); consulta.abrir()
        consulta.filtrar(ano="2026", status="Em Aberto")
        with GeradorPDFBoleto(portal) as pdf:
            for b in consulta.listar_pagina():
                pdf.salvar(b, f"boletos/{b['unidade'].replace('/','-')}.pdf")
"""

from playwright.sync_api import sync_playwright

from auxiliadora_login import BASE_URL, USER_AGENT
from boleto import gerar_url_documento

DOMINIO = "portal.auxiliadorapredial.com.br"


class GeradorPDFBoleto:
    """Mantem um Chrome aberto (com os cookies da sessao) para gerar o PDF
    de varios boletos sem reabrir o navegador a cada um.

    Use como context manager. O `portal` deve estar autenticado e com o
    perfil selecionado; cada boleto passado a salvar() precisa estar na
    pagina atual da consulta (o bh e gerado na hora)."""

    def __init__(self, portal, headless: bool = True):
        self.portal = portal
        self._headless = headless
        self._pw = None
        self._browser = None
        self.context = None

    def __enter__(self) -> "GeradorPDFBoleto":
        self.abrir()
        return self

    def __exit__(self, *_) -> None:
        self.fechar()

    def abrir(self) -> None:
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            channel="chrome", headless=self._headless
        )
        self.context = self._browser.new_context(
            user_agent=USER_AGENT, accept_downloads=True
        )
        self._sincronizar_cookies()

    def fechar(self) -> None:
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()

    def _sincronizar_cookies(self) -> None:
        """Copia os cookies do requests.Session para o contexto do Chrome
        (o mesmo ASP.NET_SessionId valida a sessao e libera a imagem do
        codigo de barras via ImagemCodigoBarra.ashx)."""
        cookies = [
            {"name": c.name, "value": c.value, "domain": DOMINIO, "path": "/"}
            for c in self.portal.sessao.cookies
        ]
        self.context.clear_cookies()
        self.context.add_cookies(cookies)

    def salvar(self, boleto: dict, caminho_pdf: str, timeout_ms: int = 45000) -> dict:
        """Gera o PDF de um boleto e grava em `caminho_pdf`.

        Devolve {arquivo, bh, url}. Levanta se a pagina nao disparar o
        download dentro do timeout (indicio de que o JS nao rodou ou a
        sessao caiu)."""
        ref = gerar_url_documento(self.portal, boleto)  # bh fresco (requests)
        self._sincronizar_cookies()                     # cookie mais recente

        pagina = self.context.new_page()
        try:
            with pagina.expect_download(timeout=timeout_ms) as info:
                # ?download=1 na URL dispara geraPDF() -> save('boleto.pdf')
                pagina.goto(ref["url"], wait_until="load", timeout=timeout_ms)
            info.value.save_as(caminho_pdf)
            # O HTML renderizado pelo Chrome ja vem com acentos corretos;
            # aproveita para a extracao sem gastar outro bh.
            html = pagina.content()
        finally:
            pagina.close()
        return {"arquivo": caminho_pdf, "bh": ref["bh"],
                "url": ref["url"], "html": html}


if __name__ == "__main__":
    # Demo: gera o PDF do 1o boleto de STUDIOS/2026.
    import os

    from auxiliadora_login import PortalAuxiliadora
    from boletos import ConsultaBoletos

    os.makedirs("boletos_pdf", exist_ok=True)
    with PortalAuxiliadora() as portal:
        portal.login("34814396000203", "@Cyrela2022", perfil="STUDIOS")
        consulta = ConsultaBoletos(portal)
        consulta.abrir()
        consulta.filtrar(ano="2026", status="Em Aberto")
        boleto = consulta.listar_pagina()[0]
        destino = f"boletos_pdf/{boleto['unidade'].replace('/', '-')}.pdf"
        print(f"gerando PDF do boleto {boleto['unidade']} ...")

        with GeradorPDFBoleto(portal, headless=True) as gerador:
            resultado = gerador.salvar(boleto, destino)

        tamanho = os.path.getsize(destino)
        assinatura = open(destino, "rb").read(5)
        print(f"  arquivo : {resultado['arquivo']}")
        print(f"  tamanho : {tamanho} bytes")
        print(f"  e PDF?  : {assinatura == b'%PDF-'} ({assinatura})")
