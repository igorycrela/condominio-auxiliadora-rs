"""
Orquestrador: baixa PDF + extrai dados de todos os boletos que casam com
a regra (por padrao, status "Em Aberto"), varrendo paginas e, se pedido,
todos os condominios do login.

JUNTA AS QUATRO PECAS
---------------------
  auxiliadora_login  -> login (CNPJ/senha) + selecao de perfil
  boletos            -> filtro de ano/status + paginacao
  boleto             -> extracao dos dados do HTML
  boleto_pdf         -> PDF via Chrome (intercepta o download do site)

Por que pagina a pagina: o alvo_download de cada boleto so vale na pagina
em que foi lido, entao o processamento (baixar/extrair) acontece com a
grade posicionada naquela pagina -- via consulta.iter_paginas().

RETOMADA: pula boletos cujo PDF ja existe; o JSON consolidado por perfil
e reaproveitado, entao rodar de novo completa o que faltou sem refazer.

Saida:
    <saida>/<perfil>/<unidade>.pdf
    <saida>/<perfil>/boletos_<ano>_<status>.json   (dados extraidos)

Uso:
    python baixar_tudo.py --perfil STUDIOS
    python baixar_tudo.py --perfil STUDIOS --ano 2026 --status "Em Aberto"
    python baixar_tudo.py --todos-perfis --ano Todos
    python baixar_tudo.py --perfil MALL --limite 5        # lote de teste
    python baixar_tudo.py --perfil STUDIOS --sem-pdf      # so extrai dados
"""

import argparse
import json
import os
import re

from auxiliadora_login import PortalAuxiliadora
from boleto import baixar_boleto, extrair_dados
from boleto_pdf import GeradorPDFBoleto
from boletos import ConsultaBoletos

CNPJ_PADRAO = "34814396000203"
SENHA = "@Cyrela2022"   # senha fixa para testes (ver _ler_senha em auxiliadora_login)


def _slug(texto: str) -> str:
    """Nome de arquivo/pasta seguro a partir de um rotulo."""
    return re.sub(r"[^0-9A-Za-z._-]+", "-", texto).strip("-") or "sem-nome"


def _perfis_alvo(portal: PortalAuxiliadora, todos: bool, escolhido) -> list:
    """Resolve a lista de perfis a processar (todos, ou um)."""
    perfis = portal.perfis()
    if todos:
        return list(range(len(perfis)))
    return [escolhido]  # nome ou indice; selecionar_perfil() resolve


def processar_perfil(cnpj, senha, perfil, ano, status, gerar_pdf,
                     limite, saida_base) -> dict:
    """Login, seleciona o perfil, varre as paginas e processa cada boleto.
    Usa uma sessao/login proprio por perfil (estado limpo)."""
    with PortalAuxiliadora() as portal:
        situacao = portal.login(cnpj, senha, perfil=perfil)
        if situacao["estado"] != "autenticado":
            raise RuntimeError(
                f"Perfil {perfil!r}: login parou em {situacao['estado']}."
            )
        # nome legivel do perfil selecionado (para a pasta)
        rotulo = perfil if isinstance(perfil, str) else f"perfil-{perfil}"

        consulta = ConsultaBoletos(portal)
        consulta.abrir()
        consulta.filtrar(ano=ano, status=status)
        ano_efetivo = consulta.ano_selecionado() or (ano or "atual")

        pasta = os.path.join(saida_base, _slug(str(rotulo)))
        os.makedirs(pasta, exist_ok=True)
        caminho_json = os.path.join(
            pasta, f"boletos_{_slug(str(ano_efetivo))}_{_slug(status or 'todos')}.json")

        # retomada: reaproveita dados ja extraidos (chave = unidade)
        ja = {}
        if os.path.exists(caminho_json):
            with open(caminho_json, encoding="utf-8") as arq:
                ja = {b["unidade"]: b for b in json.load(arq)}

        registros = dict(ja)
        baixados = pulados = falhas = 0
        gerador = GeradorPDFBoleto(portal) if gerar_pdf else None
        if gerador:
            gerador.abrir()
        try:
            for _pagina, boletos in consulta.iter_paginas():
                for boleto in boletos:
                    if limite and baixados + pulados >= limite:
                        break
                    unidade = boleto["unidade"]
                    destino_pdf = os.path.join(pasta, f"{_slug(unidade)}.pdf")

                    # ja processado?
                    pronto = (unidade in registros) and (
                        not gerar_pdf or os.path.exists(destino_pdf))
                    if pronto:
                        pulados += 1
                        continue

                    try:
                        if gerar_pdf:
                            res = gerador.salvar(boleto, destino_pdf)
                            dados = extrair_dados(res["html"])
                            dados["_arquivo_pdf"] = destino_pdf
                            dados["_bh"] = res["bh"]
                        else:
                            doc = baixar_boleto(portal, boleto)
                            dados = extrair_dados(doc["html"])
                            dados["_bh"] = doc["bh"]
                        # completa com o que a listagem ja sabia
                        dados.update({
                            "unidade": unidade,
                            "vencimento_listagem": boleto["vencimento"],
                            "valor_listagem": boleto["valor"],
                            "status_listagem": boleto["status"],
                        })
                        registros[unidade] = dados
                        baixados += 1
                        print(f"    [{rotulo}] {unidade} ok "
                              f"(venc {boleto['vencimento']}, {boleto['valor']})")
                    except Exception as erro:
                        falhas += 1
                        print(f"    [{rotulo}] {unidade} FALHOU: "
                              f"{type(erro).__name__}: {str(erro).splitlines()[0][:80]}")
                    finally:
                        # grava incremental (resiliente a interrupcao)
                        with open(caminho_json, "w", encoding="utf-8") as arq:
                            json.dump(list(registros.values()), arq,
                                      indent=2, ensure_ascii=False)
                if limite and baixados + pulados >= limite:
                    break
        finally:
            if gerador:
                gerador.fechar()

        return {"perfil": rotulo, "novos": baixados, "pulados": pulados,
                "falhas": falhas, "total_no_json": len(registros),
                "json": caminho_json}


def main() -> None:
    ap = argparse.ArgumentParser(description="Baixa/extrai boletos da Auxiliadora.")
    ap.add_argument("--cnpj", default=CNPJ_PADRAO)
    ap.add_argument("--perfil", help="nome (trecho) ou indice do condominio")
    ap.add_argument("--todos-perfis", action="store_true",
                    help="varre os 5 condominios do login")
    ap.add_argument("--ano", default="2026", help="ano de referencia ou 'Todos'")
    ap.add_argument("--status", default="Em Aberto",
                    help="Todos | Em Aberto | Vencido | Pago")
    ap.add_argument("--sem-pdf", action="store_true",
                    help="so extrai dados, nao gera PDF")
    ap.add_argument("--limite", type=int, default=0,
                    help="maximo de boletos por perfil (0 = sem limite)")
    ap.add_argument("--saida", default="saida")
    args = ap.parse_args()

    if not args.perfil and not args.todos_perfis:
        ap.error("informe --perfil NOME ou --todos-perfis")

    # descobre a lista de perfis (um login rapido so para enumerar)
    if args.todos_perfis:
        with PortalAuxiliadora() as portal:
            portal.login(args.cnpj, SENHA)  # para no estado 'perfil'
            alvos = list(range(len(portal.perfis())))
    else:
        alvos = [int(args.perfil) if args.perfil.isdigit() else args.perfil]

    print(f"Perfis a processar: {alvos} | ano={args.ano} | status={args.status} "
          f"| pdf={'nao' if args.sem_pdf else 'sim'}")

    resumo = []
    for alvo in alvos:
        print(f"\n=== perfil {alvo} ===")
        try:
            r = processar_perfil(args.cnpj, SENHA, alvo, args.ano, args.status,
                                  not args.sem_pdf, args.limite, args.saida)
            resumo.append(r)
            print(f"  -> novos={r['novos']} pulados={r['pulados']} "
                  f"falhas={r['falhas']} (json: {r['json']})")
        except Exception as erro:
            print(f"  -> ERRO no perfil {alvo}: {erro}")
            resumo.append({"perfil": alvo, "erro": str(erro)})

    print("\n=== resumo final ===")
    for r in resumo:
        print("  ", r)


if __name__ == "__main__":
    main()
