"""`avesrag-builder status`: o estado de cada etapa e o próximo passo.

Só lê o banco: não grava nada, não chama API e não precisa de chave. Serve para
quem está reproduzindo o piloto confirmar o resultado e saber onde parou.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pymongo.database import Database

from avesrag_builder.db.collections import (
    LLM_BATCHES,
    LOTES_ABERTOS_DO_EXTRACT,
    RAW_AVONET,
    RAW_BIRDALBUM,
    RAW_BIRDBASE,
    RAW_CBRO,
    RAW_COMMONS,
    RAW_EBIRD,
    RAW_GBIF_EBIRD,
    RAW_IBGE,
    RAW_IBGE_REGIOES,
    RAW_INATURALIST,
    RAW_WIKIAVES,
    SPECIES,
    SPECIES_EXTRACTIONS,
    SPECIES_OCCURRENCE,
    SPECIES_REGISTRY,
    SPECIES_RETRIEVAL_DOCS,
)
from avesrag_builder.docs.indices import INDICE_TEXTO, INDICE_VETOR

PROMPTS = 3
PLANILHAS = ("cbro", "ibge", "birdbase", "avonet")


@dataclass
class Estado:
    piloto: bool
    raw: dict[str, int] = field(default_factory=dict)  # fonte -> documentos
    ebird_municipios: int = 0
    wikiaves_paginas: int = 0
    registry: int = 0
    piloto_codigos: int = 0  # espécies do eBird nos municípios do escopo
    escopo: int = 0  # espécies do registry no escopo
    escopo_com_pagina: int = 0
    pares: int = 0
    pares_validos: int = 0
    pares_sem_texto: int = 0
    ocorrencias: int = 0  # espécies do escopo com species_occurrence
    lotes_abertos: int = 0
    fichas: int = 0
    com_ilustracao: int = 0
    com_foto: int = 0
    dq: dict[str, int] = field(default_factory=dict)
    sem_dq: int = 0
    documentos: int = 0
    documentos_inativos: int = 0  # `ativo: false` (o b04, B22): a busca os ignora
    especies_com_documento: int = 0
    indices: dict[str, str] = field(default_factory=dict)  # nome -> status

    @property
    def aptas(self) -> int:
        return self.dq.get("apta", 0)

    @property
    def pct_aptas(self) -> float:
        return 100 * self.aptas / self.fichas if self.fichas else 0.0

    @property
    def pares_esperados(self) -> int:
        return self.escopo * PROMPTS


def _flag(piloto: bool) -> str:
    return " --piloto" if piloto else ""


def proximo_passo(e: Estado) -> str | None:
    """Primeira etapa incompleta, na ordem do pipeline (None = tudo pronto)."""
    p = _flag(e.piloto)
    faltam = [f for f in PLANILHAS if not e.raw.get(f)]
    if faltam:
        return f"ingest {faltam[0]}"
    for fonte in ("ibge_regioes", "gbif_ebird"):  # arquivos locais (data/raw/)
        if not e.raw.get(fonte):
            return f"ingest {fonte}"
    if e.ebird_municipios == 0:
        return "ingest ebird" + p
    if e.wikiaves_paginas == 0:
        return "ingest wikiaves" + p
    if not e.raw.get("birdalbum"):
        return "ingest birdalbum"
    if e.registry == 0:
        return "resolve"
    if e.escopo_com_pagina < e.escopo:
        return "ingest wikiaves" + p + " (faltam páginas de espécies do escopo)"
    if not e.raw.get("commons"):
        return "ingest commons" + p  # parte do registry
    if not e.raw.get("inaturalist"):
        return "ingest inaturalist" + p  # parte do registry
    if e.lotes_abertos:
        return f"extract{p} --sem-esperar (lote em andamento; rode de novo mais tarde)"
    if e.pares < e.pares_esperados:
        return "extract" + p
    if e.ocorrencias == 0:
        return "ocorrencia" + p
    if e.fichas < e.escopo:
        return "fuse" + p
    if e.sem_dq:
        return "validate" + p
    if e.aptas and e.especies_com_documento < e.aptas:
        return "docs" + p
    if e.documentos and any(e.indices.get(n) != "READY" for n in (INDICE_VETOR, INDICE_TEXTO)):
        return "index"
    return None


def linhas(e: Estado) -> list[str]:
    raw = " · ".join(f"{f} {e.raw.get(f, 0)}" for f in PLANILHAS)
    out = [
        f"raw_*: {raw} · ebird {e.ebird_municipios} município(s) · "
        f"wikiaves {e.raw.get('wikiaves', 0)} ({e.wikiaves_paginas} páginas) · "
        f"birdalbum {e.raw.get('birdalbum', 0)} · commons {e.raw.get('commons', 0)} · "
        f"inaturalist {e.raw.get('inaturalist', 0)} · "
        f"ibge_regioes {e.raw.get('ibge_regioes', 0)} · gbif_ebird {e.raw.get('gbif_ebird', 0)}",
        f"species_registry: {e.registry} espécies"
        + (
            f"; piloto {e.escopo} de {e.piloto_codigos} do eBird "
            f"({100 * e.escopo / e.piloto_codigos:.1f}%)"
            if e.piloto and e.piloto_codigos
            else f"; escopo {e.escopo}"
        ),
        f"species_extractions: {e.pares} de {e.pares_esperados} pares; "
        f"{e.pares_validos} válidas, {e.pares_sem_texto} sem texto; {e.lotes_abertos} lote(s) aberto(s)",
        f"species_occurrence: {e.ocorrencias} de {e.escopo} espécies",
        f"species: {e.fichas} fichas; apta {e.aptas} ({e.pct_aptas:.1f}%), "
        f"incompleta {e.dq.get('incompleta', 0)}, bloqueada {e.dq.get('bloqueada', 0)}"
        + (f", sem classificação {e.sem_dq}" if e.sem_dq else "")
        + f"; {e.com_foto} com foto, {e.com_ilustracao} com ilustração",
        f"species_retrieval_docs: {e.documentos} documentos de {e.especies_com_documento} espécies"
        + (f" ({e.documentos_inativos} inativos)" if e.documentos_inativos else "")
        + "; "
        + ", ".join(f"{n} {e.indices.get(n, 'ausente')}" for n in (INDICE_VETOR, INDICE_TEXTO)),
    ]
    passo = proximo_passo(e)
    out.append(
        f"próximo passo: avesrag-builder {passo}"
        if passo
        else "próximo passo: nenhum, o escopo está completo"
    )
    return out


def coletar(db: Database, piloto: bool, geocodigos: list[str] | None = None) -> Estado:
    from avesrag_builder.resolve.registry import codigos_do_escopo, especies_do_piloto

    e = Estado(piloto=piloto)
    for fonte, col in (
        ("cbro", RAW_CBRO),
        ("ibge", RAW_IBGE),
        ("birdbase", RAW_BIRDBASE),
        ("avonet", RAW_AVONET),
        ("wikiaves", RAW_WIKIAVES),
        ("birdalbum", RAW_BIRDALBUM),
        ("commons", RAW_COMMONS),
        ("inaturalist", RAW_INATURALIST),
        ("ibge_regioes", RAW_IBGE_REGIOES),
        ("gbif_ebird", RAW_GBIF_EBIRD),
    ):
        e.raw[fonte] = db[col].estimated_document_count()
    e.ebird_municipios = db[RAW_EBIRD].count_documents({"_id": {"$regex": "^municipio:"}})
    e.wikiaves_paginas = db[RAW_WIKIAVES].count_documents({"dados.pagina": {"$type": "object"}})
    e.registry = db[SPECIES_REGISTRY].estimated_document_count()
    if e.registry == 0:
        return e

    if piloto:
        try:
            e.piloto_codigos = len(codigos_do_escopo(db, geocodigos))
            ids = especies_do_piloto(db, geocodigos)
        except ValueError:  # raw_ebird sem algum município do escopo
            ids = []
    else:
        ids = [d["species_id"] for d in db[SPECIES_REGISTRY].find({}, {"species_id": 1})]
    e.escopo = len(ids)
    no_escopo = {"species_id": {"$in": ids}}

    chaves = [
        d["chaves"]["wikiaves"]
        for d in db[SPECIES_REGISTRY].find(no_escopo, {"chaves.wikiaves": 1})
    ]
    e.escopo_com_pagina = db[RAW_WIKIAVES].count_documents(
        {"_id": {"$in": chaves}, "dados.pagina": {"$type": "object"}}
    )

    ext = db[SPECIES_EXTRACTIONS]
    e.pares = ext.count_documents(no_escopo)
    e.pares_validos = ext.count_documents({**no_escopo, "validacao.ok": True})
    e.pares_sem_texto = ext.count_documents({**no_escopo, "validacao.erro": "sem_texto"})
    e.lotes_abertos = db[LLM_BATCHES].count_documents(LOTES_ABERTOS_DO_EXTRACT)
    e.ocorrencias = db[SPECIES_OCCURRENCE].count_documents(no_escopo)

    for d in db[SPECIES].find(
        no_escopo, {"_meta.dq_status": 1, "midia.ilustracao.url": 1, "midia.foto.url": 1}
    ):
        status = (d.get("_meta") or {}).get("dq_status")
        e.fichas += 1
        midia = d.get("midia") or {}
        e.com_ilustracao += bool((midia.get("ilustracao") or {}).get("url"))
        e.com_foto += bool((midia.get("foto") or {}).get("url"))
        if status:
            e.dq[status] = e.dq.get(status, 0) + 1
        else:
            e.sem_dq += 1

    docs = db[SPECIES_RETRIEVAL_DOCS]
    e.documentos = docs.count_documents(no_escopo)
    e.documentos_inativos = docs.count_documents({**no_escopo, "ativo": False})
    e.especies_com_documento = len(docs.distinct("species_id", no_escopo))
    if SPECIES_RETRIEVAL_DOCS in db.list_collection_names():
        e.indices = {i["name"]: i.get("status", "?") for i in docs.list_search_indexes()}
    return e
