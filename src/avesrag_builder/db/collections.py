"""Nomes das collections do builder (Modelo de Dados > Documentos)."""

from pymongo import ASCENDING
from pymongo.database import Database

RAW_WIKIAVES = "raw_wikiaves"
RAW_AVONET = "raw_avonet"
RAW_BIRDBASE = "raw_birdbase"
RAW_CBRO = "raw_cbro"
RAW_EBIRD = "raw_ebird"
RAW_IBGE = "raw_ibge"
RAW_BIRDALBUM = "raw_birdalbum"
RAW_COMMONS = "raw_commons"
RAW_INATURALIST = "raw_inaturalist"
# Artigos da Wikipedia em inglês e em português, pelo Wikidata (plano_wikipedia.md, B15).
RAW_WIKIPEDIA = "raw_wikipedia"
# Contagens de listas do eBird pelo GBIF (consultas SQL) e a região imediata de cada
# município do IBGE: a etapa `ocorrencia` (plano_mapa.md).
RAW_GBIF_EBIRD = "raw_gbif_ebird"
RAW_IBGE_REGIOES = "raw_ibge_regioes"
# Textos do WikiAves colados à mão pela curadoria (plano_texto_manual.md); vale por cima do
# `raw_wikiaves`, campo a campo, na extração.
RAW_TEXTO_MANUAL = "raw_texto_manual"

SPECIES_REGISTRY = "species_registry"
SPECIES_EXTRACTIONS = "species_extractions"
SPECIES_OCCURRENCE = "species_occurrence"
SPECIES = "species"
SPECIES_RETRIEVAL_DOCS = "species_retrieval_docs"
# Descrição visual de cada espécie pela ilustração (b04, `descrever-imagem`): só para avaliação,
# nenhuma outra etapa lê.
SPECIES_IMAGE_DESCRIPTIONS = "species_image_descriptions"
# Cópia da `species` com as cores por parte completadas pela frase do b04 (B22, 03/12): só as
# partes que a ficha não tem; escrita por `avesrag-assistant/scripts/montar_species_v2.py`, só
# para avaliação. Nenhuma etapa do builder lê nem escreve.
SPECIES_V2 = "species_v2"

# Tradução para o português das seções dos artigos da Wikipedia em inglês (`traduzir`, b05;
# plano_wikipedia.md): um documento por parte de artigo; nenhuma etapa lê ainda.
WIKIPEDIA_TRADUCOES = "wikipedia_traducoes"

# Correções manuais (curadoria) por espécie: o `fuse` as aplica por cima de todas as fontes.
SPECIES_OVERRIDES = "species_overrides"

# Coleta temporária da curadoria (escrita pelo assistant): o texto colado, antes do `ingest texto_manual`.
REVISAO_TEXTO_WIKIAVES = "revisao_texto_wikiaves"

# Operacional: lotes enviados à API de batch do LLM, para retomar o `extract` e o
# `descrever-imagem` e o `traduzir` (campo `etapa`; os lotes sem ele são do `extract`).
LLM_BATCHES = "llm_batches"
LOTES_ABERTOS_DO_EXTRACT = {"status": "enviado", "etapa": {"$in": [None, "extract"]}}

RAW_COLLECTIONS = (
    RAW_WIKIAVES,
    RAW_AVONET,
    RAW_BIRDBASE,
    RAW_CBRO,
    RAW_EBIRD,
    RAW_IBGE,
    RAW_BIRDALBUM,
    RAW_COMMONS,
    RAW_INATURALIST,
    RAW_TEXTO_MANUAL,
    RAW_GBIF_EBIRD,
    RAW_IBGE_REGIOES,
    RAW_WIKIPEDIA,
)

# Escritas pelo builder, na ordem do pipeline.
BUILDER_COLLECTIONS = (
    *RAW_COLLECTIONS,
    SPECIES_REGISTRY,
    SPECIES_EXTRACTIONS,
    SPECIES_OCCURRENCE,
    SPECIES,
    SPECIES_RETRIEVAL_DOCS,
    SPECIES_IMAGE_DESCRIPTIONS,
    WIKIPEDIA_TRADUCOES,
)

# Collections com um doc por espécie: `_id` é ObjectId e o slug fica em `species_id`.
POR_ESPECIE = (SPECIES_REGISTRY, SPECIES_OCCURRENCE, SPECIES, SPECIES_OVERRIDES)


def garantir_indices(db: Database) -> None:
    """Índice único em `species_id` nas collections por espécie (idempotente).

    Chamado pelo `resolve` e pelo `fuse` antes de gravar: sem ele, dois upserts
    pelo mesmo `species_id` poderiam criar documentos duplicados.
    """
    for nome in POR_ESPECIE:
        db[nome].create_index([("species_id", ASCENDING)], unique=True, name="species_id_unico")
