"""Wikipedia em inglês e em português (pelo Wikidata) -> raw_wikipedia.

Plano: planos/plano_wikipedia.md (B15). Para cada espécie do escopo (`ingest/escopo.py`),
procura no Wikidata os itens com o nome científico (P225) e os artigos ligados a eles na
Wikipedia em inglês e em português; depois lê cada artigo em texto puro pela API do
MediaWiki (TextExtracts), sem scraping. Um documento por item:

    _id   = "wikidata:<Q-id>"
    dados = {qid, nomes (P225 que casaram), licenca, licenca_url,
             artigos: {en: Artigo | None, pt: Artigo | None}}
    Artigo = {titulo, url, pageid, revid, revisado_em, redirecionado_de, caracteres,
              texto (como veio), secoes: [{ordem, titulo, nivel, pai, caracteres, texto}]}

O texto fica como veio; `secoes` só o divide pelos títulos (a introdução é a seção 0, sem
título). Quais seções contam e a tradução são da etapa `traduzir`, com
`config/wikipedia.yaml`. O casamento com o species_registry é da etapa C do plano.

Roda depois do `resolve`. Uma consulta SPARQL por bloco de 100 nomes, uma consulta da
revisão atual por bloco de 50 títulos e uma chamada por artigo novo ou editado desde a
última coleta (o artigo com a mesma revisão é reaproveitado do banco; `--refazer` baixa
tudo de novo). A gravação é feita em blocos, então uma coleta interrompida retoma de onde
parou.
"""

from __future__ import annotations

import csv
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests
from pymongo.database import Database

from avesrag_builder.core.escopo import escopo_padrao
from avesrag_builder.core.logging import get_logger
from avesrag_builder.core.regras_wikipedia import (
    OUTROS,
    RegrasWikipedia,
    regras_wikipedia_padrao,
)
from avesrag_builder.core.settings import Settings, get_settings
from avesrag_builder.db.collections import RAW_WIKIPEDIA
from avesrag_builder.ingest.base import Registro, ResultadoIngestao, gravar_envelopes
from avesrag_builder.ingest.escopo import EspecieEscopo, especies_com_nomes
from avesrag_builder.ingest.http import ClienteJson

log = get_logger(__name__)

FONTE = "wikipedia"
PREFIXO = "wikidata:"
LINGUAS = ("en", "pt")
SPARQL_URL = "https://query.wikidata.org/sparql"
RANK_ESPECIE = "Q7432"
BLOCO_NOMES = 100
BLOCO_TITULOS = 50
BLOCO_GRAVACAO = 25
INTERVALO_S = 1.0
LICENCA = "CC BY-SA 4.0"
LICENCA_URL = "https://creativecommons.org/licenses/by-sa/4.0/"


def api_url(lingua: str) -> str:
    return f"https://{lingua}.wikipedia.org/w/api.php"


def _blocos(itens: list[Any], tamanho: int) -> Iterable[list[Any]]:
    for inicio in range(0, len(itens), tamanho):
        yield itens[inicio : inicio + tamanho]


# ---------------------------------------------------------------------------
# Wikidata: nome científico -> item e títulos dos artigos
# ---------------------------------------------------------------------------


def consulta_sparql(nomes: list[str]) -> str:
    valores = " ".join('"' + n.replace("\\", "\\\\").replace('"', '\\"') + '"' for n in nomes)
    sitelinks = " ".join(
        f"OPTIONAL {{ ?a_{lg} schema:about ?item ; "
        f"schema:isPartOf <https://{lg}.wikipedia.org/> ; schema:name ?{lg} . }}"
        for lg in LINGUAS
    )
    variaveis = " ".join(f"?{lg}" for lg in LINGUAS)
    return (
        f"SELECT ?item ?nome ?rank {variaveis} WHERE {{ VALUES ?nome {{ {valores} }} "
        f"?item wdt:P225 ?nome . OPTIONAL {{ ?item wdt:P105 ?rank . }} {sitelinks} }}"
    )


def baixar_sitelinks(cliente: ClienteJson, nomes: list[str]) -> list[dict[str, Any]]:
    resposta = cliente.get(SPARQL_URL, {"query": consulta_sparql(nomes), "format": "json"})
    return resposta["results"]["bindings"]


def _qid(uri: str) -> str:
    return uri.rsplit("/", 1)[-1]


def ler_sitelinks(bindings: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Q-id -> {qid, nomes, titulos: {língua: título}}.

    Ficam só os itens de posto de espécie ou sem posto informado: um gênero ou uma
    subespécie com o mesmo nome não descreve a espécie.
    """
    itens: dict[str, dict[str, Any]] = {}
    ranks: dict[str, set[str]] = {}
    for b in bindings:
        qid = _qid(b["item"]["value"])
        item = itens.setdefault(qid, {"qid": qid, "nomes": set(), "titulos": {}})
        if "nome" in b:
            item["nomes"].add(b["nome"]["value"])
        if "rank" in b:
            ranks.setdefault(qid, set()).add(_qid(b["rank"]["value"]))
        for lg in LINGUAS:
            if lg in b:
                item["titulos"].setdefault(lg, b[lg]["value"])
    return {
        qid: {"qid": qid, "nomes": sorted(i["nomes"]), "titulos": i["titulos"]}
        for qid, i in sorted(itens.items())
        if qid not in ranks or RANK_ESPECIE in ranks[qid]
    }


# ---------------------------------------------------------------------------
# Reserva: o nome científico como título na Wikipedia
# ---------------------------------------------------------------------------
#
# Quando o gênero muda (Tangara cayana -> Stilpnia cayana), o Wikidata ganha um item novo
# com o nome novo e sem artigo, e o artigo fica ligado ao item do nome antigo. A Wikipedia
# quase sempre tem um redirecionamento do nome científico novo para o artigo, e a página
# diz o item dela no Wikidata (`wikibase_item`). Medido em 30/11: 9 das 10 espécies sem
# artigo `en` pelo P225 acharam o artigo assim.


def baixar_paginas_por_nome(cliente: ClienteJson, lingua: str, nomes: list[str]) -> dict[str, Any]:
    return cliente.get(
        api_url(lingua),
        {
            "action": "query",
            "titles": "|".join(nomes),
            "redirects": 1,
            "prop": "pageprops",
            "ppprop": "wikibase_item",
            "format": "json",
            "formatversion": 2,
        },
    )


def ler_paginas_por_nome(resposta: dict[str, Any], pedidos: Iterable[str]) -> dict[str, str]:
    """nome pedido -> Q-id do artigo a que ele leva (direto ou por redirecionamento)."""
    query = resposta.get("query", {})
    normalizado = {n["from"]: n["to"] for n in query.get("normalized", [])}
    redirecionado = {r["from"]: r["to"] for r in query.get("redirects", [])}
    paginas = {p["title"]: p for p in query.get("pages", []) if not p.get("missing")}
    out = {}
    for pedido in pedidos:
        titulo = normalizado.get(pedido, pedido)
        pagina = paginas.get(redirecionado.get(titulo, titulo))
        qid = ((pagina or {}).get("pageprops") or {}).get("wikibase_item")
        if qid:
            out[pedido] = qid
    return out


def consulta_itens(qids: list[str]) -> str:
    valores = " ".join(f"wd:{q}" for q in qids)
    sitelinks = " ".join(
        f"OPTIONAL {{ ?a_{lg} schema:about ?item ; "
        f"schema:isPartOf <https://{lg}.wikipedia.org/> ; schema:name ?{lg} . }}"
        for lg in LINGUAS
    )
    variaveis = " ".join(f"?{lg}" for lg in LINGUAS)
    return (
        f"SELECT ?item ?nome ?rank {variaveis} WHERE {{ VALUES ?item {{ {valores} }} "
        f"OPTIONAL {{ ?item wdt:P225 ?nome . }} OPTIONAL {{ ?item wdt:P105 ?rank . }} "
        f"{sitelinks} }}"
    )


def nomes_sem_artigo(
    especies: list[EspecieEscopo], itens: dict[str, dict[str, Any]], lingua: str
) -> list[str]:
    """Os nomes das espécies sem nenhum item com artigo na língua."""
    por_nome: dict[str, list[str]] = {}
    for qid, item in itens.items():
        for nome in item["nomes"]:
            por_nome.setdefault(nome, []).append(qid)
    return sorted(
        {
            n
            for e in especies
            if not any(
                itens[q]["titulos"].get(lingua) for m in e.nomes for q in por_nome.get(m, [])
            )
            for n in e.nomes
        }
    )


def juntar_reserva(
    itens: dict[str, dict[str, Any]],
    achados: dict[str, dict[str, str]],
    novos: dict[str, dict[str, Any]],
) -> None:
    """Junta aos itens os achados pelo título (língua -> nome -> Q-id), com os dados de cada
    Q-id no Wikidata (`novos`, já sem os que não são espécie). O nome buscado entra em
    `nomes`, para a espécie casar com o item, e fica em `redirecionamento` por língua."""
    for lingua, por_nome in sorted(achados.items()):
        for nome, qid in sorted(por_nome.items()):
            if qid not in novos:
                continue
            item = itens.setdefault(qid, {"qid": qid, "nomes": [], "titulos": {}})
            item["nomes"] = sorted({*item["nomes"], *novos[qid]["nomes"], nome})
            for lg, titulo in novos[qid]["titulos"].items():
                item["titulos"].setdefault(lg, titulo)
            item.setdefault("redirecionamento", {})[lingua] = nome


# ---------------------------------------------------------------------------
# MediaWiki: revisão atual de cada título e o artigo em texto puro
# ---------------------------------------------------------------------------


def baixar_revisoes(cliente: ClienteJson, lingua: str, titulos: list[str]) -> dict[str, Any]:
    return cliente.get(
        api_url(lingua),
        {
            "action": "query",
            "titles": "|".join(titulos),
            "prop": "info",
            "redirects": 1,
            "format": "json",
            "formatversion": 2,
        },
    )


def ler_revisoes(resposta: dict[str, Any], pedidos: Iterable[str]) -> dict[str, dict[str, Any]]:
    """título pedido -> {pageid, revid, redirecionado_de}. Títulos sem página ficam de fora.

    O título pedido passa pela normalização e pelo redirecionamento do MediaWiki; o
    `redirecionado_de` só é preenchido no redirecionamento de verdade (não na troca de
    `_` por espaço).
    """
    query = resposta.get("query", {})
    normalizado = {n["from"]: n["to"] for n in query.get("normalized", [])}
    redirecionado = {r["from"]: r["to"] for r in query.get("redirects", [])}
    paginas = {p["title"]: p for p in query.get("pages", []) if not p.get("missing")}
    out = {}
    for pedido in pedidos:
        titulo = normalizado.get(pedido, pedido)
        pagina = paginas.get(redirecionado.get(titulo, titulo))
        if pagina is None:
            continue
        out[pedido] = {
            "pageid": pagina["pageid"],
            "revid": pagina["lastrevid"],
            "redirecionado_de": titulo if titulo in redirecionado else None,
        }
    return out


def baixar_artigo(cliente: ClienteJson, lingua: str, pageid: int) -> dict[str, Any]:
    return cliente.get(
        api_url(lingua),
        {
            "action": "query",
            "pageids": pageid,
            "prop": "extracts|revisions|info",
            "explaintext": 1,
            "exsectionformat": "wiki",
            "rvprop": "ids|timestamp",
            "inprop": "url",
            "format": "json",
            "formatversion": 2,
        },
    )


_TITULO = re.compile(r"^(={2,6})\s*(.+?)\s*\1\s*$", re.MULTILINE)


def cortar_secoes(texto: str) -> list[dict[str, Any]]:
    """O texto dividido pelos títulos `== x ==`, na ordem. A introdução é a seção 0, sem
    título e de nível 1; cada subseção guarda o título da seção de cima em `pai`."""
    secoes = []
    acima: dict[int, str] = {}  # nível -> título da última seção desse nível
    inicio, titulo, nivel = 0, None, 1
    for m in [*_TITULO.finditer(texto), None]:
        corpo = texto[inicio : m.start() if m else len(texto)].strip()
        pai = next((acima[n] for n in range(nivel - 1, 1, -1) if n in acima), None)
        secoes.append(
            {
                "ordem": len(secoes),
                "titulo": titulo,
                "nivel": nivel,
                "pai": pai,
                "caracteres": len(corpo),
                "texto": corpo,
            }
        )
        if m is None:
            break
        nivel, titulo, inicio = len(m.group(1)), m.group(2), m.end()
        acima = {n: t for n, t in acima.items() if n < nivel}
        acima[nivel] = titulo
    return secoes


def ler_artigo(resposta: dict[str, Any], redirecionado_de: str | None) -> dict[str, Any] | None:
    paginas = resposta.get("query", {}).get("pages", [])
    if not paginas or paginas[0].get("missing"):
        return None
    pagina = paginas[0]
    revisao = (pagina.get("revisions") or [{}])[0]
    texto = (pagina.get("extract") or "").strip()
    return {
        "titulo": pagina["title"],
        "url": pagina.get("canonicalurl") or pagina.get("fullurl"),
        "pageid": pagina["pageid"],
        "revid": revisao.get("revid", pagina.get("lastrevid")),
        "revisado_em": revisao.get("timestamp"),
        "redirecionado_de": redirecionado_de,
        "caracteres": len(texto),
        "texto": texto,
        "secoes": cortar_secoes(texto),
    }


# ---------------------------------------------------------------------------
# Coleta
# ---------------------------------------------------------------------------


@dataclass
class _Coleta:
    db: Database
    cliente: ClienteJson
    refazer: bool
    baixados: int = 0
    reaproveitados: int = 0
    erros: list[str] = field(default_factory=list)

    def anteriores(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        if self.refazer:
            return {}
        return {
            d["_id"]: d.get("dados") or {}
            for d in self.db[RAW_WIKIPEDIA].find({"_id": {"$in": ids}}, {"dados.artigos": 1})
        }

    def revisoes(self, itens: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """língua -> título pedido -> revisão atual."""
        out: dict[str, dict[str, Any]] = {}
        for lg in LINGUAS:
            titulos = sorted({t for i in itens.values() if (t := i["titulos"].get(lg))})
            out[lg] = {}
            for bloco in _blocos(titulos, BLOCO_TITULOS):
                out[lg] |= ler_revisoes(baixar_revisoes(self.cliente, lg, bloco), bloco)
        return out

    def artigo(
        self, lingua: str, revisao: dict[str, Any] | None, anterior: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if revisao is None:
            return None
        if anterior and anterior.get("revid") == revisao["revid"]:
            self.reaproveitados += 1
            return anterior
        self.baixados += 1
        resposta = baixar_artigo(self.cliente, lingua, revisao["pageid"])
        return ler_artigo(resposta, revisao["redirecionado_de"])


def montar_dados(item: dict[str, Any], artigos: dict[str, Any]) -> dict[str, Any]:
    dados = {
        "qid": item["qid"],
        "nomes": item["nomes"],
        "licenca": LICENCA,
        "licenca_url": LICENCA_URL,
        "artigos": {lg: artigos.get(lg) for lg in LINGUAS},
    }
    if item.get("redirecionamento"):
        # O item veio pelo título (nome científico -> artigo), não pelo P225: ver a reserva.
        dados["redirecionamento"] = item["redirecionamento"]
    return dados


def completar_pela_wikipedia(
    cliente: ClienteJson, especies: list[EspecieEscopo], itens: dict[str, dict[str, Any]]
) -> None:
    """A reserva: para as espécies sem artigo numa língua, o nome científico como título."""
    achados: dict[str, dict[str, str]] = {}
    for lg in LINGUAS:
        faltam = nomes_sem_artigo(especies, itens, lg)
        achados[lg] = {}
        for bloco in _blocos(faltam, BLOCO_TITULOS):
            achados[lg] |= ler_paginas_por_nome(baixar_paginas_por_nome(cliente, lg, bloco), bloco)
        log.info(
            "Wikipedia %s: %d nomes sem artigo pelo P225, %d achados pelo título",
            lg,
            len(faltam),
            len(achados[lg]),
        )
    qids = sorted({q for por_nome in achados.values() for q in por_nome.values()})
    novos: dict[str, dict[str, Any]] = {}
    for bloco in _blocos(qids, BLOCO_NOMES):
        resposta = cliente.get(SPARQL_URL, {"query": consulta_itens(bloco), "format": "json"})
        novos |= ler_sitelinks(resposta["results"]["bindings"])
    juntar_reserva(itens, achados, novos)


def ingerir(
    db: Database,
    piloto: bool = False,
    refazer: bool = False,
    settings: Settings | None = None,
    cliente: ClienteJson | None = None,
    regras: RegrasWikipedia | None = None,
) -> list[ResultadoIngestao]:
    settings = settings or get_settings()
    regras = regras or regras_wikipedia_padrao()
    cliente = cliente or ClienteJson(settings.HTTP_USER_AGENT, intervalo=INTERVALO_S)
    especies = especies_com_nomes(db, piloto, escopo_padrao(settings).geocodigos)
    nomes = sorted({n for e in especies for n in e.nomes})

    log.info("Wikidata: artigos de %d nomes (%d espécies)…", len(nomes), len(especies))
    bindings: list[dict[str, Any]] = []
    for bloco in _blocos(nomes, BLOCO_NOMES):
        bindings += baixar_sitelinks(cliente, bloco)
    itens = ler_sitelinks(bindings)
    completar_pela_wikipedia(cliente, especies, itens)

    coleta = _Coleta(db, cliente, refazer)
    log.info("Wikipedia: revisão atual dos artigos de %d itens…", len(itens))
    revisoes = coleta.revisoes(itens)
    anteriores = coleta.anteriores([f"{PREFIXO}{q}" for q in itens])

    resultado = ResultadoIngestao(fonte=FONTE, collection=RAW_WIKIPEDIA)
    gravados: dict[str, dict[str, Any]] = {}
    pendentes: list[Registro] = []

    def gravar() -> None:
        if pendentes:
            parcial = gravar_envelopes(db[RAW_WIKIPEDIA], pendentes, FONTE)
            resultado.somar(parcial)
            pendentes.clear()

    for i, qid in enumerate(sorted(itens), start=1):
        item, id_ = itens[qid], f"{PREFIXO}{qid}"
        anterior = (anteriores.get(id_) or {}).get("artigos") or {}
        try:
            artigos = {
                lg: coleta.artigo(lg, revisoes[lg].get(t), anterior.get(lg))
                if (t := item["titulos"].get(lg))
                else None
                for lg in LINGUAS
            }
        except requests.RequestException as e:
            # Não grava: a próxima execução tenta de novo, e o documento antigo fica.
            resultado.erros.append(f"{qid}: {type(e).__name__}: {e}")
            continue
        dados = montar_dados(item, artigos)
        gravados[qid] = dados
        pendentes.append((id_, dados))
        if len(pendentes) >= BLOCO_GRAVACAO:
            gravar()
            log.info("Wikipedia: %d de %d itens", i, len(itens))
    gravar()

    if not piloto:
        ids = {f"{PREFIXO}{q}" for q in itens}
        resultado.ausentes_na_fonte = sum(
            1 for d in db[RAW_WIKIPEDIA].find({}, {"_id": 1}) if d["_id"] not in ids
        )
    log.info(
        "Wikipedia: %d artigos baixados, %d reaproveitados (mesma revisão)",
        coleta.baixados,
        coleta.reaproveitados,
    )

    cobertura = relatorio_cobertura(especies, gravados, regras)
    caminho = gravar_relatorio(cobertura, regras, settings.REPORTS_DIR / "wikipedia")
    log.info("Wikipedia: %s; relatório em %s", resumo_cobertura(cobertura), caminho)
    return [resultado]


# ---------------------------------------------------------------------------
# Relatório de cobertura
# ---------------------------------------------------------------------------

COLUNAS = [
    "species_id",
    "nomes",
    "qids",
    "en_titulo",
    "en_caracteres",
    "en_secoes",
    "en_descricao_caracteres",
    "en_outros",
    "pt_titulo",
    "pt_caracteres",
    "avisos",
]


def _artigo_da_especie(
    qids: list[str], gravados: dict[str, dict[str, Any]], lingua: str
) -> tuple[str | None, dict[str, Any] | None]:
    """O primeiro item da espécie com artigo na língua, e o artigo."""
    for qid in qids:
        if artigo := gravados[qid]["artigos"].get(lingua):
            return qid, artigo
    return None, None


def relatorio_cobertura(
    especies: list[EspecieEscopo],
    gravados: dict[str, dict[str, Any]],
    regras: RegrasWikipedia,
) -> list[dict[str, Any]]:
    """Uma linha por espécie do escopo: o item, os artigos e o tamanho da descrição."""
    por_nome: dict[str, list[str]] = {}
    for qid, dados in gravados.items():
        for nome in dados["nomes"]:
            por_nome.setdefault(nome, []).append(qid)
    especies_do_qid: Counter[str] = Counter()
    qids_por_especie = {}
    for e in especies:
        qids = list(dict.fromkeys(q for n in e.nomes for q in sorted(por_nome.get(n, []))))
        qids_por_especie[e.species_id] = qids
        especies_do_qid.update(qids)

    linhas = []
    for e in especies:
        qids = qids_por_especie[e.species_id]
        qid_en, en = _artigo_da_especie(qids, gravados, "en")
        _, pt = _artigo_da_especie(qids, gravados, "pt")
        avisos = []
        if not qids:
            avisos.append("sem item no Wikidata")
        elif en is None:
            avisos.append("sem artigo en")
        if len(qids) > 1:
            avisos.append(f"{len(qids)} itens")
        if compartilhados := [q for q in qids if especies_do_qid[q] > 1]:
            avisos.append(f"item de mais de uma espécie: {','.join(compartilhados)}")
        if en and en.get("redirecionado_de"):
            avisos.append(f"en redirecionado de {en['redirecionado_de']}")
        if qid_en and (nome := (gravados[qid_en].get("redirecionamento") or {}).get("en")):
            avisos.append(f"en pelo título {nome} (item de outro nome)")

        descricao, outros = 0, []
        if en:
            grupos = regras.grupos_das_secoes(en["secoes"])
            descricao = sum(
                s["caracteres"]
                for s, g in zip(en["secoes"], grupos, strict=True)
                if g == "descricao"
            )
            if en["secoes"] and not descricao:
                avisos.append("en sem seção de descrição")
            outros = [
                s["titulo"]
                for s, g in zip(en["secoes"], grupos, strict=True)
                if g == OUTROS and s["caracteres"]
            ]
        linhas.append(
            {
                "species_id": e.species_id,
                "nomes": ";".join(e.nomes),
                "qids": ";".join(qids),
                "en_titulo": en["titulo"] if en else "",
                "en_caracteres": en["caracteres"] if en else 0,
                "en_secoes": len(en["secoes"]) if en else 0,
                "en_descricao_caracteres": descricao,
                "en_outros": ";".join(outros),
                "pt_titulo": pt["titulo"] if pt else "",
                "pt_caracteres": pt["caracteres"] if pt else 0,
                "avisos": "; ".join(avisos),
            }
        )
    return linhas


def resumo_cobertura(linhas: list[dict[str, Any]]) -> str:
    total = len(linhas)
    com_item = sum(1 for linha in linhas if linha["qids"])
    com_en = sum(1 for linha in linhas if linha["en_titulo"])
    com_descricao = sum(1 for linha in linhas if linha["en_descricao_caracteres"])
    com_pt = sum(1 for linha in linhas if linha["pt_titulo"])
    return (
        f"{total} espécies: {com_item} com item no Wikidata, {com_en} com artigo en "
        f"({com_descricao} com seção de descrição), {com_pt} com artigo pt"
    )


def gravar_relatorio(linhas: list[dict[str, Any]], regras: RegrasWikipedia, pasta: Path) -> Path:
    """`cobertura.tsv` (uma linha por espécie) e `titulos_outros.tsv` (os títulos de seção
    que caíram em `outros`, para o config/wikipedia.yaml ganhar sinônimos)."""
    pasta.mkdir(parents=True, exist_ok=True)
    caminho = pasta / "cobertura.tsv"
    with caminho.open("w", encoding="utf-8", newline="") as f:
        escritor = csv.DictWriter(f, COLUNAS, delimiter="\t", lineterminator="\n")
        escritor.writeheader()
        escritor.writerows(linhas)

    contagem = Counter(t for linha in linhas for t in linha["en_outros"].split(";") if t)
    with (pasta / "titulos_outros.tsv").open("w", encoding="utf-8", newline="") as f:
        f.write(f"titulo\tespecies\t# config/wikipedia.yaml {regras.versao}\n")
        for titulo, n in sorted(contagem.items(), key=lambda par: (-par[1], par[0])):
            f.write(f"{titulo}\t{n}\n")
    return caminho
