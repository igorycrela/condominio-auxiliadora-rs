"""
Login no portal da Auxiliadora Predial (ASP.NET WebForms), duas etapas.

POR QUE O CURL DO NAVEGADOR NAO SE REPETE
-----------------------------------------
O Login.aspx e um postback classico de WebForms: o formulario da POST
nele mesmo carregando o estado da pagina em campos ocultos --
__VIEWSTATE, __VIEWSTATEGENERATOR e __EVENTVALIDATION. Esses valores sao
assinados pelo servidor e ficam presos ao ASP.NET_SessionId daquele
render. Copiar um curl do DevTools funciona por alguns minutos e depois
passa a devolver erro de validacao.

A unica forma estavel e refazer as requisicoes toda vez, e o login e em
DUAS ETAPAS:

  1. GET  /Login.aspx       -> nasce o cookie ASP.NET_SessionId e vem o
                               HTML com os campos ocultos;
  2. POST /Login.aspx       -> txtLogin (CNPJ) + btnEntrar=Acessar.
                               Se o CNPJ existe, o servidor redireciona
                               para LoginSenha.aspx?Id=... (o Id carrega
                               o usuario identificado);
  3. POST /LoginSenha.aspx  -> txtSenha + btnEntrar=Entrar. So aqui nasce
                               o cookie .ASPXAUTH da sessao autenticada.

O par nome=value do botao (btnEntrar=Acessar na etapa 1, btnEntrar=Entrar
na etapa 2) e o que sinaliza ao servidor qual botao foi clicado -- e o
que dispara o *_Click no code-behind. Sem ele o POST vira um refresh.

Do curl original, so o cookie ASP.NET_SessionId tem funcao (o resto e
Google Analytics e Microsoft Clarity). Dos headers, valem content-type,
Origin, Referer e um User-Agent de navegador real.

A SENHA nao fica no codigo: e lida de --senha, da variavel de ambiente
AUXILIADORA_SENHA ou perguntada no terminal (sem eco).

Uso:
    python auxiliadora_login.py [cnpj]
    python auxiliadora_login.py [cnpj] --senha SUA_SENHA
    AUXILIADORA_SENHA=... python auxiliadora_login.py [cnpj]
    python auxiliadora_login.py [cnpj] --debug   # grava o HTML recebido
"""

import getpass
import os
import re
import sys
import unicodedata
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://portal.auxiliadorapredial.com.br"
LOGIN_URL = f"{BASE_URL}/Login.aspx"
HTML_DEBUG = "auxiliadora_resposta.html"

# Paginas que ainda fazem parte do fluxo de login: estar em uma delas nao
# significa estar autenticado.
PAGINAS_LOGIN = ("login.aspx", "loginsenha.aspx")

# Tela intermediaria: a senha ja passou, mas o portal exige escolher um
# perfil (condominio) antes de liberar o sistema.
PAGINA_PERFIL = "selecionaperfil.aspx"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)

# Cookie emitido pelo FormsAuthentication quando o login e aceito.
COOKIE_AUTENTICADO = ".ASPXAUTH"

TEMPO_LIMITE = 30


def _normalizar(texto: str) -> str:
    """Sem acento, maiuscula, espacos colapsados -- para casar nomes de
    perfil vindos da planilha com os do portal."""
    sem_acento = (unicodedata.normalize("NFKD", str(texto))
                  .encode("ascii", "ignore").decode())
    return " ".join(sem_acento.upper().split())


class PortalAuxiliadora:
    """Sessao HTTP contra o portal, com o estado do WebForms sempre em dia.

    Cada resposta recebida vira o novo "estado atual": os campos ocultos
    do proximo postback saem sempre do ultimo HTML, nunca de valores
    guardados. Use como context manager para fechar a sessao:

        with PortalAuxiliadora() as portal:
            portal.abrir()
            situacao = portal.entrar("34814396000203")
    """

    def __init__(self):
        self.sessao = requests.Session()
        self.sessao.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8"
            ),
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
            "Upgrade-Insecure-Requests": "1",
        })
        self.html = ""
        self.url_atual = LOGIN_URL

    def __enter__(self) -> "PortalAuxiliadora":
        return self

    def __exit__(self, *_) -> None:
        self.sessao.close()

    # -- estado da pagina ---------------------------------------------

    @property
    def sopa(self) -> BeautifulSoup:
        return BeautifulSoup(self.html, "html.parser")

    def _guardar(self, resposta: requests.Response) -> None:
        resposta.raise_for_status()
        self.html = resposta.text
        self.url_atual = resposta.url

    def campos_ocultos(self) -> dict:
        """Todos os hidden inputs do HTML atual.

        Pega tudo em vez de so os quatro conhecidos: telas de WebForms
        costumam trazer campos extras (__SCROLLPOSITION, hidden do
        code-behind) que o servidor espera de volta.
        """
        campos = {}
        for campo in self.sopa.select("input[type=hidden][name]"):
            campos[campo["name"]] = campo.get("value", "")
        if "__VIEWSTATE" not in campos:
            raise RuntimeError(
                "Nenhum __VIEWSTATE no HTML atual -- a pagina recebida nao "
                "e um formulario WebForms (bloqueio, erro ou redirect?)."
            )
        return campos

    def _campos_do_form(self) -> dict:
        """Todos os controles nomeados do <form> com o valor atual --
        como um navegador montaria o submit.

        Manda os hidden E os campos de texto vazios (cpf_cnpj, txtBusca,
        txtAReport na tela de perfil vem assim). NAO inclui botoes: quem
        dispara o postback e sempre o par nome=value passado a postback(),
        entao mandar um segundo submit confundiria o servidor.
        """
        form = self.sopa.find("form") or self.sopa
        campos = {}
        for elemento in form.select("input[name], select[name], textarea[name]"):
            nome = elemento.get("name")
            if elemento.name == "textarea":
                campos[nome] = elemento.get_text()
            elif elemento.name == "select":
                opcao = (elemento.select_one("option[selected]")
                         or elemento.select_one("option"))
                campos[nome] = opcao.get("value", opcao.get_text(strip=True)) \
                    if opcao else ""
            else:  # input
                tipo = (elemento.get("type") or "text").lower()
                if tipo in ("submit", "image", "button", "reset"):
                    continue  # so o botao clicado entra, via postback()
                if tipo in ("checkbox", "radio"):
                    if elemento.has_attr("checked"):
                        campos[nome] = elemento.get("value", "on")
                    continue
                campos[nome] = elemento.get("value", "")
        if "__VIEWSTATE" not in campos:
            raise RuntimeError(
                "Nenhum __VIEWSTATE no HTML atual -- a pagina recebida nao "
                "e um formulario WebForms (bloqueio, erro ou redirect?)."
            )
        return campos

    def _destino_do_form(self) -> str:
        """Para onde o postback deve ir.

        O WebForms escreve o action com querystring propria
        (ex.: './Login.aspx?ReturnUrl=...'); postar na URL crua perde
        esse contexto.
        """
        form = self.sopa.find("form")
        acao = (form.get("action") or "").strip() if form else ""
        return urljoin(self.url_atual, acao) if acao else self.url_atual

    # -- requisicoes ---------------------------------------------------

    def abrir(self) -> None:
        """GET inicial: cria o ASP.NET_SessionId e traz os campos ocultos."""
        self._guardar(self.sessao.get(LOGIN_URL, timeout=TEMPO_LIMITE))

    def postback(self, alvo: str = "", argumento: str = "", **campos) -> None:
        """Reenvia a pagina atual com os campos ocultos vigentes.

        `alvo` vira __EVENTTARGET (usado quando o postback nasce de
        __doPostBack, como em links e dropdowns). Para um <input
        type=submit>, deixe vazio e passe o botao em `campos` -- e a
        presenca do par nome=value do botao que identifica o clique.
        """
        if not self.html:
            raise RuntimeError("Chame abrir() antes do primeiro postback().")

        destino = self._destino_do_form()
        dados = self._campos_do_form()
        dados["__EVENTTARGET"] = alvo
        dados["__EVENTARGUMENT"] = argumento
        dados.update(campos)

        self._guardar(self.sessao.post(
            destino,
            data=dados,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": BASE_URL,
                "Referer": self.url_atual,
            },
            timeout=TEMPO_LIMITE,
            allow_redirects=True,
        ))

    def requisitar_postback(self, alvo: str = "", argumento: str = "",
                            **campos):
        """Postback completo que RETORNA a resposta e NAO altera o estado
        (self.html / url_atual).

        Para acoes-satelite -- como o clique em 'Download' de um boleto,
        que devolve uma pagina com a URL do documento -- que nao devem
        mexer na navegacao (pagina/filtro) que estamos percorrendo. O
        VIEWSTATE atual continua valido para o proximo postback.
        """
        if not self.html:
            raise RuntimeError("Chame abrir() antes de requisitar_postback().")
        dados = self._campos_do_form()
        dados["__EVENTTARGET"] = alvo
        dados["__EVENTARGUMENT"] = argumento
        dados.update(campos)
        resposta = self.sessao.post(
            self._destino_do_form(),
            data=dados,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": BASE_URL,
                "Referer": self.url_atual,
            },
            timeout=TEMPO_LIMITE,
            allow_redirects=True,
        )
        resposta.raise_for_status()
        return resposta

    # -- postback assincrono (UpdatePanel / ASP.NET AJAX) --------------

    def postback_delta(self, update_panel: str, alvo: str,
                       argumento: str = "", **campos) -> None:
        """Postback parcial de UpdatePanel, como o navegador faz.

        Necessario para telas em que o postback completo devolve a grade
        vazia de forma intermitente (o conteudo e populado "via WS" no
        caminho assincrono). Envia o campo do ScriptManager
        (update_panel|alvo), o cabecalho X-MicrosoftAjax e __ASYNCPOST, e
        aplica o delta da resposta sobre o HTML atual -- atualizando os
        campos ocultos (VIEWSTATE etc.) e o conteudo dos paineis.
        """
        if not self.html:
            raise RuntimeError("Chame abrir() antes de postback_delta().")

        dados = self._campos_do_form()
        dados["__EVENTTARGET"] = alvo
        dados["__EVENTARGUMENT"] = argumento
        dados["ctl00$ScriptManager1"] = f"{update_panel}|{alvo}"
        dados["__ASYNCPOST"] = "true"
        dados.update(campos)

        resposta = self.sessao.post(
            self._destino_do_form(),
            data=dados,
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-MicrosoftAjax": "Delta=true",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": BASE_URL,
                "Referer": self.url_atual,
            },
            timeout=TEMPO_LIMITE,
        )
        resposta.raise_for_status()
        self._aplicar_delta(resposta.text)

    @staticmethod
    def _parse_delta(texto: str) -> list:
        """Quebra a resposta ASP.NET AJAX em (tipo, id, conteudo).

        Formato: `tamanho|tipo|id|conteudo|` repetido. Le pelo TAMANHO
        (nao por split de '|'), porque o conteudo contem '|' -- ex.: o
        CommandArgument do e-mail e '302679|0000020584813'.
        """
        segmentos, pos, fim = [], 0, len(texto)
        while pos < fim:
            p1 = texto.find("|", pos)
            if p1 < 0:
                break
            try:
                tamanho = int(texto[pos:p1])
            except ValueError:
                break  # cauda nao-delta (ex.: pagina de erro)
            p2 = texto.find("|", p1 + 1)
            p3 = texto.find("|", p2 + 1)
            tipo, ident = texto[p1 + 1:p2], texto[p2 + 1:p3]
            conteudo = texto[p3 + 1:p3 + 1 + tamanho]
            segmentos.append((tipo, ident, conteudo))
            pos = p3 + 1 + tamanho + 1  # pula o '|' final do segmento
        return segmentos

    def _aplicar_delta(self, texto: str) -> None:
        """Funde o delta no HTML atual: troca os hidden fields e o miolo
        dos UpdatePanels citados. Mantem o resto da pagina intacto."""
        segmentos = self._parse_delta(texto)
        if not segmentos:
            # Sessao expirada/erro costuma vir como pageRedirect ou HTML.
            if "pageRedirect" in texto:
                raise RuntimeError(
                    "Delta retornou pageRedirect -- sessao expirou ou o "
                    "portal exigiu re-login."
                )
            raise RuntimeError("Resposta delta vazia/ilegivel.")

        sopa = BeautifulSoup(self.html, "html.parser")
        formulario = sopa.find("form") or sopa
        for tipo, ident, conteudo in segmentos:
            if tipo == "hiddenField":
                campo = sopa.find("input", {"name": ident})
                if campo:
                    campo["value"] = conteudo
                else:
                    formulario.append(sopa.new_tag(
                        "input", attrs={"type": "hidden",
                                        "name": ident, "value": conteudo}))
            elif tipo == "updatePanel":
                painel = sopa.find(id=ident)
                if painel:
                    painel.clear()
                    painel.append(BeautifulSoup(conteudo, "html.parser"))
        self.html = str(sopa)

    def entrar(self, login: str) -> dict:
        """Etapa 1: envia o CNPJ. Em caso de sucesso o portal redireciona
        para LoginSenha.aspx (visto em situacao()['estado'] == 'senha')."""
        self.postback(txtLogin=login, btnEntrar="Acessar")
        return self.situacao()

    def entrar_senha(self, senha: str) -> dict:
        """Etapa 2: envia a senha na tela LoginSenha.aspx.

        So funciona depois de entrar() ter caido no estado 'senha' -- e a
        partir dai que existe o campo txtSenha e o Id do usuario na URL.
        O botao aqui e btnEntrar=Entrar (a etapa 1 usa =Acessar).
        """
        if "loginsenha.aspx" not in self.url_atual.lower():
            raise RuntimeError(
                "entrar_senha() so vale na tela LoginSenha.aspx. "
                f"A sessao esta em {self.url_atual!r} -- rode entrar(cnpj) "
                "antes e confirme que o estado ficou 'senha'."
            )
        self.postback(txtSenha=senha, btnEntrar="Entrar")
        return self.situacao()

    def login(self, cnpj: str, senha: str, perfil=None) -> dict:
        """Fluxo completo: CNPJ, senha e -- se pedido -- a selecao de
        perfil.

        `perfil` e repassado a selecionar_perfil() (nome, indice ou nome
        do botao). Se None, para no estado 'perfil' com a lista pronta em
        perfis(), deixando a escolha para quem chamou.
        """
        if not self.html:
            self.abrir()  # GET inicial (cria sessao + campos ocultos)
        situacao = self.entrar(cnpj)
        if situacao["estado"] == "senha":
            situacao = self.entrar_senha(senha)
        if situacao["estado"] == "perfil" and perfil is not None:
            situacao = self.selecionar_perfil(perfil)
        return situacao

    # -- selecao de perfil ---------------------------------------------

    def perfis(self) -> list:
        """Lista os perfis (condominios) da grade grdPerfis na tela atual.

        Cada item traz o nome exibido, o indice do ClickLink e o nome do
        botao de submit -- que e o que selecionar_perfil() posta. O
        CommandArgument (id interno) nao precisa ser enviado: o servidor o
        resolve pelo nome do botao clicado.
        """
        lista = []
        seletor = "input[type=submit][name], button[name]"
        for posicao, botao in enumerate(self.sopa.select(seletor)):
            nome_botao = botao.get("name", "")
            if not re.search(r"grdPerfis.*btnSelecionar", nome_botao):
                continue
            linha = botao.find_parent("tr")
            nome = ""
            if linha:
                ancora = linha.find("a")
                # A grade renderizada nem sempre traz ClickLink(n); o nome
                # sai do texto da celula/ancora.
                alvo = ancora or linha
                nome = alvo.get_text(" ", strip=True)
            lista.append({
                # indice = posicao na grade (0, 1, 2...), estavel mesmo
                # sem ClickLink no onclick.
                "indice": len(lista),
                "nome": nome,
                "botao": nome_botao,
                "valor": botao.get("value", "Acessar Perfil"),
            })
        return lista

    def selecionar_perfil(self, chave=None) -> dict:
        """Seleciona um perfil da grade e devolve a nova situacao.

        `chave` pode ser:
          - None      -> so vale quando ha um unico perfil;
          - int       -> o indice do ClickLink (0, 1, 2...);
          - str       -> trecho do nome (ex.: "RESIDENCIAL", "6901");
                         precisa casar com exatamente um perfil.
        """
        perfis = self.perfis()
        if not perfis:
            raise RuntimeError(
                "Nenhum perfil na tela atual. selecionar_perfil() so vale "
                f"em {PAGINA_PERFIL} (a sessao esta em {self.url_atual!r})."
            )

        if chave is None:
            if len(perfis) != 1:
                nomes = " | ".join(p["nome"] for p in perfis)
                raise RuntimeError(
                    f"Ha {len(perfis)} perfis; informe qual. Opcoes: {nomes}"
                )
            escolhido = perfis[0]
        elif isinstance(chave, int):
            escolhido = next((p for p in perfis if p["indice"] == chave), None)
            if escolhido is None:
                raise RuntimeError(
                    f"Nenhum perfil com indice {chave}. "
                    f"Indices: {[p['indice'] for p in perfis]}"
                )
        else:
            # Casamento por TEXTO, tolerante a acento/caixa/espacos: o texto
            # pode vir da planilha de entrada (ex.: "6901-CONDOMINIO NOVA
            # OLARIA MALL") e casar com o nome do perfil no portal.
            alvo = _normalizar(chave)
            candidatos = [p for p in perfis
                          if alvo in _normalizar(p["nome"])
                          or _normalizar(p["nome"]) in alvo]
            if len(candidatos) != 1:
                nomes = " | ".join(p["nome"] for p in perfis)
                raise RuntimeError(
                    f"{chave!r} casou com {len(candidatos)} perfis "
                    f"(precisa ser 1). Opcoes: {nomes}"
                )
            escolhido = candidatos[0]

        self.postback(**{escolhido["botao"]: escolhido["valor"]})
        return self.situacao()

    # -- leitura do resultado ------------------------------------------

    @staticmethod
    def _esta_escondido(elemento) -> bool:
        """A tela de senha ja traz o label de erro no HTML com
        `display:none` e so o revela quando o login falha. Um elemento
        oculto (nele ou em algum ancestral) nao conta como mensagem."""
        no = elemento
        while no is not None and getattr(no, "get", None):
            estilo = (no.get("style") or "").replace(" ", "").lower()
            if "display:none" in estilo or "visibility:hidden" in estilo:
                return True
            no = no.parent
        return False

    def _mensagens(self) -> list:
        """Textos visiveis que o WebForms usa para reclamar: Labels de
        erro e os spans dos validators. Ignora o que esta escondido."""
        vistos, mensagens = set(), []
        alvos = self.sopa.select(
            "span[style*='color'], .alert, .erro, .erroForm, .spanErro, "
            "[id*='Erro'], [id*='erro'], [id*='Msg'], [id*='msg']"
        )
        for elemento in alvos:
            if self._esta_escondido(elemento):
                continue
            texto = elemento.get_text(" ", strip=True)
            if texto and texto not in vistos:
                vistos.add(texto)
                mensagens.append(texto)
        return mensagens

    def situacao(self) -> dict:
        """Diz em que ponto do fluxo a sessao parou.

        estado:
          autenticado -- passou do login e do perfil; ja esta no sistema
          perfil      -- senha aceita, mas falta escolher o perfil
                         (tela SelecionaPerfil.aspx; veja perfis())
          senha       -- parou numa tela com campo de senha (etapa 2)
          erro        -- o portal recusou e escreveu o motivo na tela
          indefinido  -- continua no login sem pista; olhe o html

        A ordem importa. Um erro ("Usuario ou senha incorretos") volta
        para uma tela que TAMBEM tem campo de senha; por isso o erro e
        checado antes do estado 'senha', senao toda recusa pareceria
        "pediu a senha de novo".
        """
        pagina = self.url_atual.lower()
        campos_senha = [
            campo.get("name", "")
            for campo in self.sopa.select("input[type=password][name]")
        ]
        mensagens = self._mensagens()

        if any(p in pagina for p in PAGINAS_LOGIN):
            if mensagens:
                estado = "erro"
            elif campos_senha:
                estado = "senha"
            else:
                estado = "indefinido"
        elif PAGINA_PERFIL in pagina:
            estado = "perfil"
        else:
            estado = "autenticado"

        return {
            "estado": estado,
            "url": self.url_atual,
            "mensagens": mensagens,
            "campos_senha": campos_senha,
            "perfis": self.perfis() if estado == "perfil" else [],
            "cookies": list(self.sessao.cookies.get_dict()),
        }


def _ler_senha() -> str:
    """Senha por --senha, variavel de ambiente ou prompt sem eco --
    nunca no codigo."""
    if "--senha" in sys.argv:
        return sys.argv[sys.argv.index("--senha") + 1]
    if os.environ.get("AUXILIADORA_SENHA"):
        return os.environ["AUXILIADORA_SENHA"]
    return getpass.getpass("Senha: ")


def _mostrar(rotulo: str, situacao: dict) -> None:
    print(f"\n  {rotulo}")
    print(f"    estado : {situacao['estado']}")
    print(f"    url    : {situacao['url']}")
    print(f"    cookies: {', '.join(situacao['cookies'])}")
    for mensagem in situacao["mensagens"]:
        print(f"    aviso  : {mensagem}")


def _valor_de(flag: str):
    """Le o valor de uma opcao '--x valor' da linha de comando."""
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return None


def _escolher_perfil(portal: "PortalAuxiliadora", situacao: dict) -> dict:
    """Mostra a grade de perfis e seleciona um: por --perfil, ou pedindo
    ao usuario no terminal."""
    perfis = situacao["perfis"]
    print("\nEtapa 3 -- SelecionaPerfil.aspx: perfis disponiveis:")
    for perfil in perfis:
        print(f"    [{perfil['indice']}] {perfil['nome']}")

    escolha = _valor_de("--perfil")
    if escolha is None:
        escolha = input("  Perfil (indice ou trecho do nome): ").strip()
    # So vira indice do ClickLink se for mesmo um indice existente (0-4);
    # um numero como 6900 e codigo de condominio, entao vai como texto e
    # casa pelo nome.
    indices = {str(p["indice"]) for p in perfis}
    chave = int(escolha) if escolha in indices else escolha

    print(f"\n  POST /SelecionaPerfil.aspx (selecionando {escolha!r}) ...")
    return portal.selecionar_perfil(chave)


def main() -> None:
    opcoes_com_valor = {"--senha", "--perfil"}
    argumentos, pular = [], False
    for arg in sys.argv[1:]:
        if pular:
            pular = False
        elif arg in opcoes_com_valor:
            pular = True  # o proximo token e o valor desta opcao
        elif not arg.startswith("--"):
            argumentos.append(arg)
    cnpj = argumentos[0] if argumentos else input("CNPJ do login: ").strip()
    debug = "--debug" in sys.argv

    with PortalAuxiliadora() as portal:
        print("GET /Login.aspx ...")
        portal.abrir()
        print(f"  sessao: {portal.sessao.cookies.get('ASP.NET_SessionId')}")

        print(f"\nEtapa 1 -- POST /Login.aspx (txtLogin={cnpj}) ...")
        situacao = portal.entrar(cnpj)
        _mostrar("etapa 1 (CNPJ)", situacao)

        if situacao["estado"] == "senha":
            # Senha fixa para testes. Para tirar do codigo, troque por
            # _ler_senha() (usa --senha / env AUXILIADORA_SENHA / prompt).
            senha = "@Cyrela2022"
            print("\nEtapa 2 -- POST /LoginSenha.aspx (txtSenha=***) ...")
            situacao = portal.entrar_senha(senha)
            _mostrar("etapa 2 (senha)", situacao)

        if situacao["estado"] == "perfil":
            situacao = _escolher_perfil(portal, situacao)
            _mostrar("etapa 3 (perfil)", situacao)

        print(f"\n>>> desfecho final: {situacao['estado']}")

        if debug or situacao["estado"] in ("indefinido", "erro"):
            with open(HTML_DEBUG, "w", encoding="utf-8") as arquivo:
                arquivo.write(portal.html)
            print(f"(HTML da resposta em {HTML_DEBUG})")


if __name__ == "__main__":
    main()
