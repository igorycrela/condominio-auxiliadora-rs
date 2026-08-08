"""
Leitura dos arquivos de APOIO: Config (senha, site, caminhos) e De/Para
(codigo/referencia da unidade -> empreendimento/perfil no portal).

Espelha o que o fluxo do Automation Anywhere le da pasta de apoio.
"""

import os

import openpyxl

# Caminhos relativos a ESTE arquivo, para o projeto funcionar de qualquer
# maquina/pasta (nao depende de C:\Git\cyrela-iptus).
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PASTA_APOIO = os.path.join(BASE_DIR, "arquivos excel", "apoio")
CONFIG_PADRAO = os.path.join(PASTA_APOIO, "Config.xlsx")
ABA_CONFIG = "Auxiliadora"


def _resolver_apoio(caminho):
    """Resolve um caminho vindo do Config: usa o valor se existir; senao,
    procura o arquivo (pelo nome) na pasta apoio local. Assim o Config
    pode conter caminhos absolutos antigos que continuam funcionando."""
    if caminho and os.path.exists(caminho):
        return caminho
    if caminho:
        local = os.path.join(PASTA_APOIO, os.path.basename(str(caminho)))
        if os.path.exists(local):
            return local
    return caminho


def ler_config(caminho: str = CONFIG_PADRAO, aba: str = ABA_CONFIG) -> dict:
    """Le a aba da administradora no Config.xlsx.

    Layout (coluna A = rotulo, B = valor):
      Diretorio do Projeto | Site | Login | Senha | Caminho AR modelo |
      Caminho da Planilha De/Para
    """
    wb = openpyxl.load_workbook(caminho, data_only=True)
    ws = wb[aba]
    valores = {}
    for linha in ws.iter_rows(values_only=True):
        if linha and linha[0]:
            valores[str(linha[0]).strip()] = linha[1]
    wb.close()
    return {
        "site": valores.get("Site Robotton") or valores.get("Site"),
        "login": valores.get("Login"),
        "senha": valores.get("Senha"),
        # resolve para a pasta apoio local se o caminho do Config nao existir
        "ar_modelo": _resolver_apoio(valores.get("Caminho do AR modelo")),
        "depara": _resolver_apoio(valores.get("Caminho da Planilha De/Para")),
        "diretorio": valores.get("Diret\u00f3rio do Projeto"),
    }


class DePara:
    """Indexa a planilha De/Para (Unidades em estoque) pela chave da
    coluna I (a mesma 'Referencia' que vem na planilha de entrada).

    lookup(referencia) devolve o registro com, entre outros:
      empreendimento (col D 'Portal Auxiliadora') -> nome do perfil no
      portal; unidade_portal (col C); situacao (col O); responsavel (N).
    """

    ABA = "Unidades em estoque"
    COL_REFERENCIA = 8   # I (0-based)
    COL_EMPREENDIMENTO = 3   # D
    COL_UNIDADE = 2          # C
    COL_RESPONSAVEL = 13     # N
    COL_SITUACAO = 14        # O

    def __init__(self, caminho: str):
        self._por_referencia = {}
        wb = openpyxl.load_workbook(caminho, data_only=True)
        ws = wb[self.ABA]
        for linha in ws.iter_rows(min_row=2, values_only=True):
            chave = linha[self.COL_REFERENCIA] if len(linha) > self.COL_REFERENCIA else None
            if chave is None:
                continue
            self._por_referencia[str(chave).strip()] = {
                "empreendimento": linha[self.COL_EMPREENDIMENTO],
                "unidade_portal": linha[self.COL_UNIDADE],
                "responsavel": linha[self.COL_RESPONSAVEL] if len(linha) > self.COL_RESPONSAVEL else None,
                "situacao": linha[self.COL_SITUACAO] if len(linha) > self.COL_SITUACAO else None,
            }
        wb.close()

    def __len__(self):
        return len(self._por_referencia)

    def lookup(self, referencia) -> dict | None:
        """Registro do De/Para para a referencia, ou None se nao achar."""
        if referencia is None:
            return None
        return self._por_referencia.get(str(referencia).strip())

    def empreendimento(self, referencia) -> str | None:
        """Nome do empreendimento/perfil no portal, ou None."""
        registro = self.lookup(referencia)
        return registro["empreendimento"] if registro else None


if __name__ == "__main__":
    cfg = ler_config()
    print("Config (aba Auxiliadora):")
    for k, v in cfg.items():
        print(f"  {k:12}: {v}")
    dp = DePara(cfg["depara"])
    print(f"\nDe/Para: {len(dp)} referencias indexadas")
    print("  802404000011 ->", dp.empreendimento("802404000011"))
