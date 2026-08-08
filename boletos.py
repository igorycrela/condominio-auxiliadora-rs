"""
Consulta CRUA (sem navegador) dos boletos no portal da Auxiliadora.

DEPENDE DO LOGIN
----------------
Reaproveita a sessao autenticada de auxiliadora_login.PortalAuxiliadora:
login (CNPJ + senha) -> selecao de perfil (condominio) -> Boletos.aspx.

COMO A TELA FUNCIONA (descoberto inspecionando a pagina)
--------------------------------------------------------
Boletos.aspx e WebForms com UpdatePanel (updtExtrato). Nada da grade vem
por querystring; tudo e postback:

  Ano (dropdown Bootstrap, nao <select>):
    - "Todos"        -> __EVENTTARGET = ctl00$ContentPlaceHolder1$lnkAno
    - um ano (2026)  -> ctl00$ContentPlaceHolder1$rptAnos$ctlNN$lnkAno
    (o ano vigente aparece em #ContentPlaceHolder1_lblAnoSelecionado)

  Status (mesmo esquema):
    - Todos    -> lnkTodosStatus
    - Em Aberto-> lnkEmAberto
    - Vencido  -> lnkEmAtraso
    - Pago     -> lnkPago

  Grade: <table class="table-digital"> num repeater rptBoletos. Cada
  linha ctlNN traz [unidade, vencimento, valor, (pago), status, acoes].
  As 4 acoes sao postbacks:
    rptBoletos$ctlNN$btnVisualizar | btnImprimir | btnDownload | btnEmail
  O "nosso numero" do boleto (usado no download) fica no CommandArgument
  desses botoes, dentro do VIEWSTATE -- nao aparece no HTML renderizado.
  Por isso a listagem guarda o ALVO de postback de cada acao; o download
  em si (que gera o VisualizarBoletoServicoImprimir.aspx?bh=...) e a etapa
  seguinte, feita postando esse alvo.

  Paginacao (20 por pagina): um pager com controles de nome fixo. CUIDADO:
  os botoes rotulados "Previous"/"Next" sao na verdade PRIMEIRA/ULTIMA
  pagina (linkFirst / linkLast) -- clicar em "Next" pula para a ultima.
  Para andar de uma em uma, clica-se no LINK NUMERADO igual a
  (pagina_atual + 1). E o que _proxima_pagina() faz.

Uso:
    python boletos.py                      # ano corrente, todos os status
    python boletos.py --ano 2026
    python boletos.py --ano Todos --status "Em Aberto"
    python boletos.py --perfil STUDIOS --ano 2026
"""

import re
import sys

from auxiliadora_login import BASE_URL, PortalAuxiliadora

BOLETOS_URL = f"{BASE_URL}/Boletos.aspx"

# UpdatePanel que embrulha filtros + grade + paginacao. Todos os eventos
# (ano, status, paginacao) sao filhos dele e viajam por postback parcial.
UPDATE_PANEL = "ctl00$ContentPlaceHolder1$updtExtrato"

# Alvos de postback dos filtros de status (nomes fixos na pagina).
STATUS_ALVO = {
    "todos": "ctl00$ContentPlaceHolder1$lnkTodosStatus",
    "em aberto": "ctl00$ContentPlaceHolder1$lnkEmAberto",
    "vencido": "ctl00$ContentPlaceHolder1$lnkEmAtraso",
    "pago": "ctl00$ContentPlaceHolder1$lnkPago",
}

# Guarda contra loop infinito de paginacao (o crawl para sozinho antes).
MAX_PAGINAS = 200


def _alvo_do_link(elemento) -> str:
    """Extrai o __EVENTTARGET de um <a> que usa
    WebForm_DoPostBackWithOptions ou __doPostBack."""
    texto = (elemento.get("href", "") + " " + elemento.get("onclick", ""))
    achado = re.search(r'PostBackOptions\("([^"]+)"', texto) \
        or re.search(r"__doPostBack\('([^']+)'", texto)
    return achado.group(1) if achado else ""


class ConsultaBoletos:
    """Consulta boletos numa sessao ja autenticada e com perfil escolhido.

        with PortalAuxiliadora() as portal:
            portal.login(cnpj, senha, perfil="STUDIOS")
            consulta = ConsultaBoletos(portal)
            consulta.abrir()
            consulta.filtrar(ano="2026", status="Em Aberto")
            boletos = consulta.listar_tudo()
    """

    def __init__(self, portal: PortalAuxiliadora):
        self.portal = portal

    @property
    def sopa(self):
        return self.portal.sopa

    # -- navegacao / filtros -------------------------------------------

    def abrir(self) -> None:
        """Entra na Boletos.aspx (GET, como o navegador faz)."""
        self.portal._guardar(
            self.portal.sessao.get(BOLETOS_URL, timeout=30)
        )
        if "Boletos.aspx" not in self.portal.url_atual:
            raise RuntimeError(
                "Nao chegou na Boletos.aspx (a sessao caiu ou o perfil nao "
                f"foi selecionado). Parou em {self.portal.url_atual!r}."
            )

    def anos_disponiveis(self) -> dict:
        """Mapa {rotulo: alvo_postback} do dropdown de ano.

        Inclui 'Todos' e cada ano listado (so aparecem anos com boletos).
        """
        anos = {}
        for ancora in self.sopa.select("a.dropdown-item"):
            alvo = _alvo_do_link(ancora)
            if "lnkAno" in alvo:
                anos[ancora.get_text(strip=True)] = alvo
        return anos

    def ano_selecionado(self) -> str:
        rotulo = self.sopa.select_one("#ContentPlaceHolder1_lblAnoSelecionado")
        return rotulo.get_text(strip=True) if rotulo else ""

    def filtrar(self, ano: str = None, status: str = None) -> None:
        """Aplica ano e/ou status. Cada um e um postback separado (a
        pagina so processa um evento por vez).

        `ano` casa com o rotulo do dropdown ('2026', 'Todos'); `status`
        com 'Todos'/'Em Aberto'/'Vencido'/'Pago'.
        """
        if ano is not None:
            anos = self.anos_disponiveis()
            # casa exato ou por prefixo (ex.: '2026' em '2026')
            alvo = anos.get(ano) or next(
                (v for k, v in anos.items() if k.lower() == ano.lower()), None)
            if not alvo:
                raise RuntimeError(
                    f"Ano {ano!r} indisponivel. Opcoes: {list(anos)}"
                )
            self.portal.postback_delta(UPDATE_PANEL, alvo)

        if status is not None:
            alvo = STATUS_ALVO.get(status.lower())
            if not alvo:
                raise RuntimeError(
                    f"Status {status!r} invalido. Opcoes: {list(STATUS_ALVO)}"
                )
            self.portal.postback_delta(UPDATE_PANEL, alvo)

    # -- leitura da grade ----------------------------------------------

    def _pagina_atual(self) -> int:
        ativo = self.sopa.select_one("ul.pagination li.active")
        texto = ativo.get_text(strip=True) if ativo else ""
        return int(texto) if texto.isdigit() else 1

    def _alvo_proxima_pagina(self) -> str:
        """Alvo do link numerado igual a (pagina_atual + 1). None no fim.

        Nao usa "Next": aquele botao pula para a ULTIMA pagina.
        """
        proxima = str(self._pagina_atual() + 1)
        for ancora in self.sopa.select("ul.pagination li a"):
            if ancora.get_text(strip=True) == proxima:
                return _alvo_do_link(ancora)
        return None

    def _alvo_pager(self, contem: str) -> str:
        """Alvo de um link do pager cujo nome contem `contem`
        (ex.: 'linkFirst' = pula para a primeira pagina)."""
        for ancora in self.sopa.select("ul.pagination li a"):
            alvo = _alvo_do_link(ancora)
            if contem in alvo:
                return alvo
        return ""

    def _ir_para_primeira_pagina(self) -> None:
        """Garante que a grade esta na pagina 1 antes de varrer.

        Necessario porque aplicar um filtro no meio da paginacao NAO
        reseta a pagina no servidor -- a varredura comecaria do meio. Na
        ultima pagina a janela do pager nao mostra o link '1', por isso
        usa-se o linkFirst (a seta que salta para a primeira)."""
        if self._pagina_atual() == 1:
            return
        alvo = self._alvo_pager("linkFirst")
        if alvo:
            self._navegar(alvo, 1)

    def _navegar(self, alvo: str, esperada: int, tentativas: int = 4) -> bool:
        """Posta um evento de paginacao e CONFIRMA o resultado.

        A grade retorna, de forma intermitente, um render quebrado (vem
        como 'pagina 1, vazia'). Como o estado do WebForms vive no
        VIEWSTATE que seguramos, um delta ruim pode ser descartado: guarda
        o HTML atual, posta, e se nao chegou na `esperada` com dados,
        restaura o estado e tenta de novo o MESMO passo.

        Retorna False quando, apos as tentativas, a pagina esperada nunca
        veio com dados -- sinal de fim real dos dados (paginas alem do
        ultimo boleto vem legitimamente vazias, pois o pager superconta).
        """
        antes = self.portal.html
        for _ in range(tentativas):
            self.portal.html = antes  # re-posta sempre do mesmo estado
            self.portal.postback_delta(UPDATE_PANEL, alvo)
            if self._pagina_atual() == esperada and self.listar_pagina():
                return True
        return False

    def _boletos_da_pagina(self) -> list:
        """Le as linhas de boleto da grade atualmente carregada."""
        tabela = self.sopa.select_one("table.table-digital")
        if not tabela:
            return []
        pagina = self._pagina_atual()
        boletos = []
        for linha in tabela.select("tr"):
            celulas = linha.find_all("td", recursive=False)
            if len(celulas) < 6:
                continue  # cabecalho (th) ou linha de "nenhum resultado"

            acoes = {}
            for ancora in celulas[-1].find_all("a"):
                ident = ancora.get("id", "")
                alvo = _alvo_do_link(ancora)
                for chave in ("Visualizar", "Imprimir", "Download", "Email"):
                    if f"btn{chave}" in ident and alvo:
                        acoes[chave.lower()] = alvo
            if not acoes:
                continue  # linha sem acoes nao e um boleto

            boletos.append({
                "pagina": pagina,
                "unidade": celulas[0].get_text(" ", strip=True),
                "vencimento": celulas[1].get_text(" ", strip=True),
                "valor": celulas[2].get_text(" ", strip=True),
                "valor_pago": celulas[3].get_text(" ", strip=True),
                "status": celulas[4].get_text(" ", strip=True),
                # alvos de postback para a etapa de download/2a via
                "alvo_download": acoes.get("download", ""),
                "alvo_imprimir": acoes.get("imprimir", ""),
                "alvo_visualizar": acoes.get("visualizar", ""),
                "alvo_email": acoes.get("email", ""),
            })
        return boletos

    def listar_pagina(self) -> list:
        """Boletos apenas da pagina atual."""
        return self._boletos_da_pagina()

    def listar_tudo(self) -> list:
        """Percorre todas as paginas (uma a uma) e devolve todos os
        boletos com os filtros vigentes.

        Para no PRIMEIRO sinal de fim real: quando nao ha link para a
        proxima pagina, ou quando a proxima nunca vem com dados (o pager
        anuncia mais paginas do que existem; o excedente vem vazio)."""
        self._ir_para_primeira_pagina()
        todos = []
        for pagina in range(1, MAX_PAGINAS + 1):
            linhas = self._boletos_da_pagina()
            if not linhas:
                break  # pagina vazia = fim dos dados (ou filtro sem boletos)
            todos.extend(linhas)

            alvo = self._alvo_proxima_pagina()
            if not alvo:
                break  # sem link para (pagina + 1) -> ultima pagina
            if not self._navegar(alvo, pagina + 1):
                break  # proxima pagina so retornou vazia -> fim dos dados
        return todos

    def iter_paginas(self):
        """Gera (numero_pagina, boletos_da_pagina) posicionando a grade em
        cada pagina.

        Diferente de listar_tudo(): a grade PERMANECE na pagina corrente
        enquanto o chamador processa os boletos -- necessario para baixar
        cada boleto, cujo alvo_download (ctlNN) so vale na pagina em que
        foi lido. Os downloads usam postback nao-commit, entao nao movem a
        grade; ao fim do processamento o iterador avanca."""
        self._ir_para_primeira_pagina()
        for pagina in range(1, MAX_PAGINAS + 1):
            linhas = self._boletos_da_pagina()
            if not linhas:
                break
            yield pagina, linhas
            alvo = self._alvo_proxima_pagina()
            if not alvo:
                break
            if not self._navegar(alvo, pagina + 1):
                break


def _valor_de(flag: str, padrao=None):
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return padrao


def main() -> None:
    from auxiliadora_login import _ler_senha  # noqa: usa a mesma politica

    cnpj = _valor_de("--cnpj", "34814396000203")
    perfil = _valor_de("--perfil", "STUDIOS")
    ano = _valor_de("--ano")           # None -> mantem o ano default da tela
    status = _valor_de("--status")     # None -> mantem "Todos"
    senha = "@Cyrela2022"              # senha fixa para testes (ver login)

    with PortalAuxiliadora() as portal:
        situacao = portal.login(cnpj, senha, perfil=perfil)
        print(f"login: {situacao['estado']} (perfil={perfil})")
        if situacao["estado"] != "autenticado":
            print("Nao autenticou / nao selecionou perfil. Abortando.")
            return

        consulta = ConsultaBoletos(portal)
        consulta.abrir()
        print(f"anos disponiveis: {list(consulta.anos_disponiveis())}")

        consulta.filtrar(ano=ano, status=status)
        print(f"ano selecionado : {consulta.ano_selecionado()} | "
              f"status: {status or '(default)'}")

        boletos = consulta.listar_tudo()
        paginas = sorted({b['pagina'] for b in boletos})
        print(f"\n{len(boletos)} boletos em {len(paginas)} pagina(s)\n")
        print(f"  {'unid':10} {'venc':12} {'valor':>12}  status")
        for b in boletos[:40]:
            print(f"  {b['unidade']:10} {b['vencimento']:12} "
                  f"{b['valor']:>12}  {b['status']}")
        if len(boletos) > 40:
            print(f"  ... (+{len(boletos) - 40})")

        import json
        with open("boletos.json", "w", encoding="utf-8") as arquivo:
            json.dump(boletos, arquivo, indent=2, ensure_ascii=False)
        print("\n(lista completa em boletos.json)")


if __name__ == "__main__":
    main()
