"""Publica a base pronta num MongoDB de destino, para o beta (plano_ciclo3.md §3.1, P4).

Só sobem as collections de `COLECOES_PUBLICAS`: `species` e `species_retrieval_docs`. Nunca as
`raw_*`, a `species_extractions` nem a `raw_texto_manual` (têm trechos do WikiAves, P5), nem a
`species_overrides` (a curadoria, com o convite de quem corrigiu).

A cópia é por `_id`, no lugar: cada documento da origem substitui o do destino (com `upsert`) e o
que só existe no destino é apagado. Assim os índices de busca do destino ficam onde estão e se
atualizam sozinhos, e o beta nunca vê a collection vazia. Rodar de novo sem mudança na origem dá o
mesmo resultado. Depois, `indices.garantir` cria ou confere os dois índices de busca e espera a
indexação, e a conferência roda uma consulta `$vectorSearch` (com um vetor que já está na base, sem
embedding novo) e uma `$search`, e compara as contagens e os `species_id` dos dois lados.

A conferência não usa o `verificar_busca` do `index --verificar`: ele exige MongoDB 8.2+, que é a
exigência do `mongot` local, e o Atlas gerenciado aceita a busca em versões anteriores.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field

from pymongo import ReplaceOne
from pymongo.database import Database

from avesrag_builder.core.logging import get_logger
from avesrag_builder.db.busca import BuscaIndisponivel
from avesrag_builder.db.collections import SPECIES, SPECIES_RETRIEVAL_DOCS
from avesrag_builder.docs import indices

log = get_logger(__name__)

COLECOES_PUBLICAS: tuple[str, ...] = (SPECIES, SPECIES_RETRIEVAL_DOCS)
LOTE = 100


class PublicacaoRecusada(RuntimeError):
    """O destino é a própria origem, ou a conferência depois da cópia falhou."""


def mesmo_banco(uri_a: str, banco_a: str, uri_b: str, banco_b: str) -> bool:
    """Os dois apontam para o mesmo banco? (compara a URI sem barra no fim e o nome do banco)."""
    return uri_a.strip().rstrip("/") == uri_b.strip().rstrip("/") and banco_a == banco_b


@dataclass
class ResultadoColecao:
    nome: str
    origem: int
    gravados: int
    apagados: int
    destino: int


@dataclass
class ResultadoPublicacao:
    colecoes: list[ResultadoColecao] = field(default_factory=list)
    indices: indices.ResultadoIndices | None = None
    consulta_vetor: int = 0
    consulta_texto: int = 0

    def linhas(self) -> list[str]:
        saida = [
            f"{c.nome}: {c.origem} na origem, {c.gravados} gravado(s), {c.apagados} apagado(s) "
            f"só do destino, {c.destino} no destino"
            for c in self.colecoes
        ]
        if self.indices is not None:
            saida += self.indices.linhas()
        saida.append(
            f"conferência: $vectorSearch devolveu {self.consulta_vetor} documento(s), "
            f"$search {self.consulta_texto}"
        )
        return saida


def _lotes(docs: Iterable[dict], tamanho: int) -> Iterable[list[dict]]:
    lote: list[dict] = []
    for doc in docs:
        lote.append(doc)
        if len(lote) == tamanho:
            yield lote
            lote = []
    if lote:
        yield lote


def copiar(origem: Database, destino: Database, nome: str, lote: int = LOTE) -> ResultadoColecao:
    if nome not in COLECOES_PUBLICAS:
        raise PublicacaoRecusada(f"{nome!r} não é uma collection pública ({COLECOES_PUBLICAS})")
    ids = []
    gravados = 0
    for parte in _lotes(origem[nome].find({}), lote):
        ids += [d["_id"] for d in parte]
        destino[nome].bulk_write(
            [ReplaceOne({"_id": d["_id"]}, d, upsert=True) for d in parte], ordered=False
        )
        gravados += len(parte)
    apagados = destino[nome].delete_many({"_id": {"$nin": ids}}).deleted_count
    return ResultadoColecao(
        nome,
        origem[nome].count_documents({}),
        gravados,
        apagados,
        destino[nome].count_documents({}),
    )


def assinatura(db: Database, nome: str) -> str:
    """sha256 dos `species_id` ordenados (e de quantas vezes cada um aparece)."""
    ids = sorted(str(d.get("species_id")) for d in db[nome].find({}, {"species_id": 1}))
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


def consultar(destino: Database) -> tuple[int, int]:
    """Uma `$vectorSearch` com um vetor da própria base e uma `$search` com um nome dela."""
    col = destino[SPECIES_RETRIEVAL_DOCS]
    exemplo = col.find_one({}, {"embedding": 1, "nomes": 1})
    if exemplo is None:
        return 0, 0
    vetor = list(
        col.aggregate(
            [
                {
                    "$vectorSearch": {
                        "index": indices.INDICE_VETOR,
                        "path": "embedding",
                        "queryVector": exemplo["embedding"],
                        "numCandidates": 50,
                        "limit": 5,
                    }
                },
                {"$project": {"_id": 1}},
            ]
        )
    )
    nomes = exemplo.get("nomes") or []
    termo = nomes[0] if isinstance(nomes, list) and nomes else str(nomes or "ave")
    texto = list(
        col.aggregate(
            [
                {
                    "$search": {
                        "index": indices.INDICE_TEXTO,
                        "text": {"query": termo, "path": "nomes"},
                    }
                },
                {"$limit": 5},
                {"$project": {"_id": 1}},
            ]
        )
    )
    return len(vetor), len(texto)


def publicar(
    origem: Database,
    destino: Database,
    timeout_s: float = 600,
    com_indices: bool = True,
) -> ResultadoPublicacao:
    res = ResultadoPublicacao()
    for nome in COLECOES_PUBLICAS:
        res.colecoes.append(copiar(origem, destino, nome))
    for c in res.colecoes:
        if c.origem != c.destino:
            raise PublicacaoRecusada(f"{c.nome}: {c.origem} na origem e {c.destino} no destino")
        if assinatura(origem, c.nome) != assinatura(destino, c.nome):
            raise PublicacaoRecusada(f"{c.nome}: os species_id dos dois lados não batem")
    if not com_indices:
        return res
    try:
        res.indices = indices.garantir(destino, timeout_s=timeout_s)
    except BuscaIndisponivel as e:
        raise PublicacaoRecusada(f"os índices de busca não ficaram prontos no destino: {e}") from e
    res.consulta_vetor, res.consulta_texto = consultar(destino)
    if not res.consulta_vetor or not res.consulta_texto:
        raise PublicacaoRecusada(
            f"a busca no destino não devolveu nada ($vectorSearch {res.consulta_vetor}, "
            f"$search {res.consulta_texto})"
        )
    log.info("base publicada: " + "; ".join(res.linhas()))
    return res
