"""IBGE, municípios com a região imediata -> raw_ibge_regioes.

O arquivo `data/raw/ibge_regioes_imediatas.json` é a resposta da API de localidades do
IBGE (`/api/v1/localidades/municipios?view=nivelado`), guardada como veio: um objeto
por município, com a UF, a região imediata e a intermediária. O id é o geocódigo
(`municipio-id`, ex.: "3170206", Uberlândia). A planilha dos biomas (`raw_ibge`) não traz
a região imediata, que é a unidade do mapa da ficha (plano_mapa.md).

Para atualizar: baixe a API de novo para o mesmo arquivo e rode o `ingest ibge_regioes`.
"""

from __future__ import annotations

import json
from pathlib import Path

from pymongo.database import Database

from avesrag_builder.core.settings import Settings, get_settings
from avesrag_builder.db.collections import RAW_IBGE_REGIOES
from avesrag_builder.ingest.base import Registro, ResultadoIngestao, gravar_envelopes, id_texto

FONTE = "ibge_regioes"


def ler(path: Path) -> list[Registro]:
    with open(path, encoding="utf-8") as f:
        municipios = json.load(f)
    if not isinstance(municipios, list):
        raise ValueError(f"{path}: esperava uma lista de municípios")
    return [(id_texto(m["municipio-id"]), m) for m in municipios]


def ingerir(db: Database, settings: Settings | None = None) -> list[ResultadoIngestao]:
    settings = settings or get_settings()
    registros = ler(settings.IBGE_REGIOES_JSON)
    return [gravar_envelopes(db[RAW_IBGE_REGIOES], registros, FONTE, completo=True)]
