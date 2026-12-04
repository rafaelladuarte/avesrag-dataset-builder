"""Textos das fontes além do WikiAves para o `extract` (ciclo 3b, D3).

A Wikipedia em inglês: a introdução e a descrição do artigo do item do registry
(`chaves.wikipedia`), divididas pelos grupos de `config/wikipedia.yaml`, como no piloto de
02/12 (`scripts/piloto_wikipedia.py`). Os outros grupos (comportamento, habitat,
taxonomia...) ficam de fora: o `b01` só lê aparência.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from pymongo.database import Database

from avesrag_builder.core.regras_wikipedia import RegrasWikipedia, regras_wikipedia_padrao
from avesrag_builder.db.collections import RAW_WIKIPEDIA, SPECIES_REGISTRY
from avesrag_builder.traducao import dividir_trechos

WIKIPEDIA_EN = "wikipedia_en"
GRUPOS_APARENCIA = ("introducao", "descricao")


def texto_do_artigo(artigo: dict[str, Any], regras: RegrasWikipedia) -> str:
    """A introdução e a descrição de um artigo em inglês, com o título de cada seção."""
    trechos = dividir_trechos(artigo.get("secoes") or [], regras)
    return "\n\n".join(
        (f"{t.titulo}\n{t.texto}" if t.titulo else t.texto)
        for t in trechos
        if t.grupo in GRUPOS_APARENCIA
    )


def textos_wikipedia_en(
    db: Database, species_ids: Iterable[str], regras: RegrasWikipedia | None = None
) -> dict[str, str]:
    """species_id -> texto do artigo em inglês ("" sem item ou sem artigo no registry)."""
    regras = regras or regras_wikipedia_padrao()
    ids = list(species_ids)
    chave = {
        d["species_id"]: (d.get("chaves") or {}).get("wikipedia")
        for d in db[SPECIES_REGISTRY].find(
            {"species_id": {"$in": ids}}, {"species_id": 1, "chaves.wikipedia": 1}
        )
    }
    artigos = {
        d["_id"]: ((d.get("dados") or {}).get("artigos") or {}).get("en") or {}
        for d in db[RAW_WIKIPEDIA].find(
            {"_id": {"$in": [c for c in chave.values() if c]}}, {"dados.artigos.en.secoes": 1}
        )
    }
    return {
        sid: texto_do_artigo(artigos[c], regras) if c and c in artigos else ""
        for sid, c in ((s, chave.get(s)) for s in ids)
    }
