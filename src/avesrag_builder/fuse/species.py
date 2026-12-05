"""Etapa 4 (`fuse`): registry + extractions + species_occurrence + raw_* -> species.

1. Lê a `species_occurrence` das espécies do escopo (escrita pela etapa `ocorrencia`).
2. Carrega de uma vez, para as espécies do escopo, o registry, os `raw_*` pelas
   chaves do registry e as extrações.
3. Monta a ficha de cada espécie com as regras de `fuse/regras.py`, cada campo
   com a sua entrada no `_prov`.
4. Compara com a ficha gravada sem o `_meta` e só grava o que mudou. Ao gravar,
   `built_at` vira agora e o `dq_status` sai (o `validate` reclassifica). Sem
   mudança, nada é escrito e o `dq_status` continua valendo.

Sem chamadas externas. Fichas de espécies fora do registry não são apagadas;
o relatório lista essas órfãs.
"""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from pymongo import InsertOne, ReplaceOne
from pymongo.database import Database

from avesrag_builder.core.logging import get_logger
from avesrag_builder.core.models import Atributos, Meta, Prov, Species, rotulo_extracao
from avesrag_builder.core.regras_ficha import RegrasFicha, regras_ficha_padrao
from avesrag_builder.core.regras_fusao import RegrasFusao, regras_fusao_padrao
from avesrag_builder.core.regras_midia import RegrasMidia, regras_midia_padrao
from avesrag_builder.core.regras_silhueta import RegrasSilhueta, regras_silhueta_padrao
from avesrag_builder.core.settings import Settings, get_settings
from avesrag_builder.core.vocabulario import (
    RegrasBico,
    Vocabulario,
    regras_bico_padrao,
    vocabulario_padrao,
)
from avesrag_builder.db.collections import (
    RAW_AVONET,
    RAW_BIRDALBUM,
    RAW_BIRDBASE,
    RAW_CBRO,
    RAW_COMMONS,
    RAW_INATURALIST,
    RAW_WIKIAVES,
    SPECIES,
    SPECIES_EXTRACTIONS,
    SPECIES_OCCURRENCE,
    SPECIES_OVERRIDES,
    SPECIES_REGISTRY,
    garantir_indices,
)
from avesrag_builder.fuse import overrides as ov
from avesrag_builder.fuse import regras as r
from avesrag_builder.ingest.base import ResultadoIngestao
from avesrag_builder.ingest.escopo import nomes_por_especie
from avesrag_builder.resolve.registry import especies_do_piloto

log = get_logger(__name__)

LOTE = 500
OVERRIDES = "overrides"  # nome, em `Descartes`, das correções manuais inválidas

# Campos que têm reserva: o relatório mostra de onde cada um veio.
CAMPOS_COM_RESERVA = (
    "nomes.en",
    "taxonomia",
    "iucn",
    "atributos.tamanho",
    "atributos.bico_tipo",
    "atributos.ambiente",
    "atributos.onde_estava",
    "atributos.grupo",
    "midia.foto",
    "midia.fotos",
    "midia.ilustracao",
    "perfil.massa_g",
    "perfil.dieta",
)


# ---------------------------------------------------------------------------
# Escopo e carga
# ---------------------------------------------------------------------------


def escopo(db: Database, piloto: bool) -> list[str]:
    if piloto:
        return especies_do_piloto(db)
    return sorted(d["species_id"] for d in db[SPECIES_REGISTRY].find({}, {"species_id": 1}))


def _por_id(db: Database, collection: str, ids: list[str]) -> dict[str, dict[str, Any]]:
    ids = [i for i in ids if i]
    return {d["_id"]: d["dados"] for d in db[collection].find({"_id": {"$in": ids}})}


def carregar(
    db: Database, ids: list[str], ocorrencias: dict[str, dict[str, Any]]
) -> list[r.DadosEspecie]:
    registros = list(db[SPECIES_REGISTRY].find({"species_id": {"$in": ids}}))
    chaves = [reg["chaves"] for reg in registros]
    raw = {
        fonte: _por_id(db, col, [c.get(fonte) for c in chaves])
        for fonte, col in (
            ("wikiaves", RAW_WIKIAVES),
            ("cbro", RAW_CBRO),
            ("avonet", RAW_AVONET),
            ("birdbase", RAW_BIRDBASE),
        )
    }
    extracoes: dict[str, dict[str, dict[str, Any]]] = {}
    for doc in db[SPECIES_EXTRACTIONS].find({"species_id": {"$in": ids}}):
        rotulo = rotulo_extracao(doc["prompt"], doc.get("fonte") or "wikiaves")
        extracoes.setdefault(doc["species_id"], {})[rotulo] = doc

    corrigidas = {
        d["species_id"]: {ov.caminho_de(k): v for k, v in (d.get("campos") or {}).items()}
        for d in db[SPECIES_OVERRIDES].find({"species_id": {"$in": ids}})
    }

    # Bird Album: pelo código do eBird (a taxonomia da AviList difere da do WikiAves
    # em ~3% do piloto) e, sem código, pelo nome científico.
    codigos = [c.get("ebird") for c in chaves if c.get("ebird")]
    nomes = [reg["nome_cientifico"] for reg in registros]
    album_ebird: dict[str, dict[str, Any]] = {}
    album_nome: dict[str, dict[str, Any]] = {}
    for doc in db[RAW_BIRDALBUM].find(
        {"$or": [{"dados.ebird": {"$in": codigos}}, {"dados.scientific_name": {"$in": nomes}}]}
    ):
        dados_album = doc["dados"]
        if dados_album.get("ebird"):
            album_ebird.setdefault(dados_album["ebird"], dados_album)
        album_nome.setdefault(dados_album.get("scientific_name"), dados_album)

    # Fotos: pelos mesmos nomes que a ingestão consultou (eBird, depois WikiAves).
    nomes_foto = nomes_por_especie(db, registros)
    todos = sorted({n for ns in nomes_foto.values() for n in ns})
    fotos = {fonte: _por_nome(db, col, todos) for fonte, col in FONTES_FOTO}

    dados = []
    for reg in sorted(registros, key=lambda x: x["species_id"]):
        sid, ch = reg["species_id"], reg["chaves"]
        album = album_ebird.get(ch.get("ebird") or "")
        album_por = "ebird" if album else None
        if album is None and reg["nome_cientifico"] in album_nome:
            album, album_por = album_nome[reg["nome_cientifico"]], "nome"
        dados.append(
            r.DadosEspecie(
                species_id=sid,
                nome_cientifico=reg["nome_cientifico"],
                nome_comum=reg.get("nome_comum"),
                wikiaves=raw["wikiaves"].get(ch.get("wikiaves")) or {},
                cbro=raw["cbro"].get(ch.get("cbro")),
                avonet=raw["avonet"].get(ch.get("avonet")),
                birdbase=raw["birdbase"].get(ch.get("birdbase")),
                extracoes=extracoes.get(sid, {}),
                ocorrencia=ocorrencias.get(sid),
                birdalbum=album,
                birdalbum_por=album_por,
                inaturalist=_primeiro(fotos["inaturalist"], nomes_foto[sid]),
                commons=_primeiro(fotos["commons"], nomes_foto[sid]),
                overrides=corrigidas.get(sid, {}),
            )
        )
    return dados


FONTES_FOTO = (("inaturalist", RAW_INATURALIST), ("commons", RAW_COMMONS))


def _por_nome(db: Database, collection: str, nomes: list[str]) -> dict[str, dict[str, Any]]:
    """nome -> `dados` do primeiro documento (menor `_id`) que traz o nome em `dados.nomes`."""
    out: dict[str, dict[str, Any]] = {}
    for doc in db[collection].find({"dados.nomes": {"$in": nomes}}).sort("_id", 1):
        for nome in doc["dados"].get("nomes", []):
            out.setdefault(nome, doc["dados"])
    return out


def _primeiro(por_nome: dict[str, dict[str, Any]], nomes: tuple[str, ...]) -> dict | None:
    return next((por_nome[n] for n in nomes if n in por_nome), None)


# ---------------------------------------------------------------------------
# Montagem
# ---------------------------------------------------------------------------


@dataclass
class Ficha:
    species: Species
    descartes: r.Descartes
    # Correções de cor com cores que a extração pôs só na fêmea (caminho, cores), D4.
    curadoria_rever: list[tuple[str, list[str]]] = field(default_factory=list)
    # O que a Wikipedia completou, confirmou e o que ficou de fora (ciclo 3b).
    wikipedia: list[r.NotaWikipedia] = field(default_factory=list)


def _so_da_femea(atributos: dict[str, Any]) -> tuple[set[str], set[tuple[str, str]]]:
    """As cores e os pares (parte, cor) que a extração pôs só na fêmea."""
    femea = atributos.get("femea") or {}
    cores = set(femea.get("cores") or []) - set(atributos.get("cores") or [])
    pares = {(x["parte"], x["cor"]) for x in femea.get("cores_por_parte") or []}
    pares -= {(x["parte"], x["cor"]) for x in atributos.get("cores_por_parte") or []}
    return cores, pares


def correcoes_de_cor_a_rever(
    atributos: dict[str, Any], overrides: dict[str, dict[str, Any]]
) -> list[tuple[str, list[str]]]:
    """D4 do `plano_ciclo3b.md` (§3.3): a correção de cor vale inteira para a referência.

    As correções de `atributos.cores` e `atributos.cores_por_parte` foram feitas quando a
    ficha misturava macho e fêmea. Numa espécie que agora tem `femea`, a cor (ou o par) da
    correção que a extração nova pôs só na fêmea continua na correção (a extração esquece
    cores do macho, §10.3) e só entra na lista de revisão da curadoria."""
    if not atributos.get("femea"):
        return []
    cores, pares = _so_da_femea(atributos)
    rever: list[tuple[str, list[str]]] = []
    entrada = overrides.get("atributos.cores")
    if cores and entrada and isinstance(entrada.get("valor"), list):
        achadas = [c for c in entrada["valor"] if c in cores]
        if achadas:
            rever.append(("atributos.cores", achadas))
    entrada = overrides.get("atributos.cores_por_parte")
    if pares and entrada and isinstance(entrada.get("valor"), list):
        achados = [x for x in entrada["valor"] if (x.get("parte"), x.get("cor")) in pares]
        if achados:
            rever.append(
                ("atributos.cores_por_parte", [f"{x['parte']}:{x['cor']}" for x in achados])
            )
    return rever


def montar(
    d: r.DadosEspecie,
    vocab: Vocabulario,
    bico: RegrasBico,
    regras: RegrasFusao,
    agora: datetime | None = None,
    birdalbum: tuple[str, str] | None = None,
    midia_regras: RegrasMidia | None = None,
    ficha_regras: RegrasFicha | None = None,
    silhueta: RegrasSilhueta | None = None,
) -> Ficha:
    """Ficha de uma espécie. Levanta `ValidationError` se faltar o nome em português.

    `birdalbum` é (repositório, commit) das ilustrações; sem ele, vale o do settings.
    `midia_regras` escolhe a foto; sem ele, vale o `config/regras_midia.yaml`.
    `silhueta` traz as regras da silhueta e os cortes da forma medida; sem ele, vale o `config/regras_silhueta.yaml`.
    """
    midia_regras = midia_regras or regras_midia_padrao()
    ficha_regras = ficha_regras or regras_ficha_padrao()
    silhueta = silhueta or regras_silhueta_padrao()
    if birdalbum is None:
        s = get_settings()
        birdalbum = (s.BIRDALBUM_REPO, s.BIRDALBUM_REF)
    descartes = r.Descartes()
    prov: dict[str, Prov] = {}
    doc: dict[str, Any] = {"species_id": d.species_id, "nome_cientifico": d.nome_cientifico}

    def usar(caminho: str, campo: r.Campo | None) -> Any:
        if campo is None:
            return None
        prov[caminho] = campo.prov
        return campo.valor

    nomes = {"pt": usar("nomes.pt", r.nomes_pt(d)), "en": usar("nomes.en", r.nomes_en(d))}
    doc["nomes"] = {k: v for k, v in nomes.items() if v}
    tax = r.taxonomia(d)
    doc["taxonomia"] = usar("taxonomia", tax) or {}
    doc["status_ocorrencia"] = usar("status_ocorrencia", r.status_ocorrencia(d))
    doc["iucn"] = usar("iucn", r.iucn(d, vocab))
    doc["ocorrencia"] = usar("ocorrencia", r.ocorrencia(d))
    midia = usar("midia", r.midia(d)) or {}
    foto = usar("midia.foto", r.foto(d, midia_regras))
    if foto:
        midia = {**midia, "foto": foto}
        fotos = usar("midia.fotos", r.galeria(d, foto, midia_regras))
        if fotos:
            midia = {**midia, "fotos": fotos}
    ilustracao = usar("midia.ilustracao", r.ilustracao(d, *birdalbum))
    if ilustracao:
        midia = {**midia, "ilustracao": ilustracao}
    doc["midia"] = midia or None
    perfil = {
        "massa_g": usar("perfil.massa_g", r.massa(d)),
        "dieta": usar("perfil.dieta", r.dieta(d, ficha_regras)),
    }
    doc["perfil"] = {k: v for k, v in perfil.items() if v is not None} or None

    comprimento = r.comprimento_cm(d, regras, descartes)
    por_parte = r.cores_por_parte(d, vocab, descartes)
    familia = tax.valor["familia"] if tax else None
    campos = {
        "comprimento_cm": comprimento,
        "tamanho": r.tamanho(d, comprimento, regras, vocab),
        "cores": r.cores(d, por_parte, vocab, descartes),
        "cores_por_parte": por_parte,
        "marcas": r.lista_llm(d, r.B01, "marcas", vocab, descartes),
        "femea": r.femea(d, vocab, descartes),
        "bico_tipo": r.bico_tipo(d, familia, bico),
        "bico": r.bico_medido(d, bico),
        "forma": r.forma_medida(d, comprimento, silhueta),
        "silhueta": r.silhueta(tax, silhueta),
        "cauda": r.lista_llm(d, r.B01, "cauda", vocab, descartes),
        "ambiente": r.ambiente(d, vocab, descartes),
        "onde_estava": r.onde_estava(d, vocab, descartes),
        "o_que_fazia": r.lista_llm(d, r.B02, "o_que_fazia", vocab, descartes),
        "grupo": r.grupo(d, vocab, descartes),
        "atividade": r.lista_llm(d, r.B02, "atividade", vocab, descartes),
    }
    campos, notas = r.completar_com_wikipedia(d, campos, regras, vocab, descartes)
    doc["atributos"] = {nome: usar(f"atributos.{nome}", c) for nome, c in campos.items()}
    rever: list[tuple[str, list[str]]] = []
    if d.overrides:  # a curadoria vence todas as fontes
        rever = correcoes_de_cor_a_rever(doc["atributos"], d.overrides)
        res = ov.aplicar(doc, prov, d.overrides, vocab, midia_regras, bico)
        descartes.somar(OVERRIDES, len(res.erros))
    doc["_prov"] = prov
    doc["_meta"] = Meta(built_at=agora or datetime.now(UTC))
    return Ficha(
        species=Species.model_validate(doc),
        descartes=descartes,
        curadoria_rever=rever,
        wikipedia=notas,
    )


# ---------------------------------------------------------------------------
# Gravação
# ---------------------------------------------------------------------------


def _conteudo(doc: dict[str, Any]) -> dict[str, Any]:
    """O que a comparação considera: tudo menos `_id` e `_meta`."""
    return {k: v for k, v in doc.items() if k not in ("_id", "_meta")}


def gravar(db: Database, fichas: list[Species]) -> ResultadoIngestao:
    garantir_indices(db)
    col = db[SPECIES]
    resultado = ResultadoIngestao(fonte="fuse", collection=SPECIES)
    ids = [f.species_id for f in fichas]
    existentes = {d["species_id"]: d for d in col.find({"species_id": {"$in": ids}})}
    ops: list[InsertOne | ReplaceOne] = []
    for ficha in fichas:
        doc = ficha.to_mongo()
        atual = existentes.get(ficha.species_id)
        if atual is None:
            ops.append(InsertOne(doc))
            resultado.inseridos += 1
        elif _conteudo(atual) == _conteudo(doc):
            resultado.inalterados += 1
        else:
            # Sem `_id` no doc novo, o ReplaceOne mantém o ObjectId; o dq_status sai.
            ops.append(ReplaceOne({"species_id": ficha.species_id}, doc))
            resultado.atualizados += 1
    for i in range(0, len(ops), LOTE):
        col.bulk_write(ops[i : i + LOTE], ordered=False)
    return resultado


# ---------------------------------------------------------------------------
# Execução e relatório
# ---------------------------------------------------------------------------


@dataclass
class ResultadoFuse:
    escopo: int = 0
    species: ResultadoIngestao | None = None
    com_ocorrencia: int = 0  # espécies do escopo com `species_occurrence`
    erros: list[tuple[str, str]] = field(default_factory=list)  # (species_id, erro)
    cobertura: Counter[str] = field(default_factory=Counter)
    origens: dict[str, Counter[str]] = field(default_factory=dict)  # campo -> fonte/metodo
    descartes: Counter[str] = field(default_factory=Counter)  # prompt -> itens descartados
    orfas: list[str] = field(default_factory=list)
    relatorio: Path | None = None
    curadoria_rever: int = 0  # correções de cor com cores só da fêmea na extração (D4)
    wikipedia: Counter[str] = field(default_factory=Counter)  # campo -> espécies completadas

    def linhas(self) -> list[str]:
        n = self.escopo
        out = [f"fuse: {n} espécies no escopo"]
        out.append(f"  {self.com_ocorrencia} com ocorrência (etapa `ocorrencia`)")
        if self.species:
            out.append(f"  {self.species.resumo()}")
        if self.erros:
            out.append(f"  {len(self.erros)} espécies com erro (ver o relatório)")
        if self.curadoria_rever:
            out.append(
                f"  {self.curadoria_rever} correção(ões) de cor com cores só da fêmea na extração "
                "(rever em fuse_curadoria_rever.tsv)"
            )
        if self.wikipedia:
            feitos = ", ".join(f"{c} {n}" for c, n in sorted(self.wikipedia.items()))
            out.append(f"  completado pela Wikipedia (espécies): {feitos} (ver fuse_wikipedia.tsv)")
        out.append("  cobertura:")
        for campo, qtd in self.cobertura.items():
            pct = 100 * qtd / n if n else 0.0
            origem = self.origens.get(campo)
            detalhe = (
                f" [{', '.join(f'{k} {v}' for k, v in origem.most_common())}]" if origem else ""
            )
            out.append(f"    {campo}: {qtd} ({pct:.1f}%){detalhe}")
        descartes = ", ".join(f"{p} {q}" for p, q in sorted(self.descartes.items())) or "nenhum"
        out.append(f"  itens descartados por evidência não encontrada: {descartes}")
        if self.orfas:
            out.append(f"  {len(self.orfas)} fichas em species sem espécie no registry")
        if self.relatorio:
            out.append(f"  relatório: {self.relatorio}")
        return out


def _licenca_foto(species: Species) -> str:
    foto = species.midia.foto if species.midia else None
    return foto.licenca if foto else ""


def _origem(p: Prov) -> str:
    return f"{p.fonte}/{p.metodo}" if p.metodo else p.fonte


CAMPOS_COBERTURA = (
    "nomes.en",
    "taxonomia",
    "status_ocorrencia",
    "iucn",
    "ocorrencia",
    "midia",
    "midia.foto",
    "midia.ilustracao",
    *(f"atributos.{c}" for c in Atributos.model_fields),
)


def _relatorio(
    caminho: Path, fichas: list[Ficha], erros: list[tuple[str, str]], res: ResultadoFuse
) -> None:
    for ficha in fichas:
        prov = ficha.species.prov
        for campo in CAMPOS_COBERTURA:
            if campo in prov:
                res.cobertura[campo] += 1
                if campo in CAMPOS_COM_RESERVA:
                    res.origens.setdefault(campo, Counter())[_origem(prov[campo])] += 1
            else:
                res.cobertura.setdefault(campo, 0)
        res.descartes.update(ficha.descartes.por_prompt)

    caminho.parent.mkdir(parents=True, exist_ok=True)
    with caminho.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(
            [
                "species_id",
                "n_campos",
                *CAMPOS_COM_RESERVA,
                "foto_licenca",
                "descartes_b01",
                "descartes_b02",
                "erro",
            ]
        )
        for ficha in fichas:
            prov = ficha.species.prov
            w.writerow(
                [
                    ficha.species.species_id,
                    len(prov),
                    *(_origem(prov[c]) if c in prov else "" for c in CAMPOS_COM_RESERVA),
                    _licenca_foto(ficha.species),
                    ficha.descartes.por_prompt.get(r.B01, 0),
                    ficha.descartes.por_prompt.get(r.B02, 0),
                    "",
                ]
            )
        for sid, erro in erros:
            w.writerow([sid, 0, *([""] * len(CAMPOS_COM_RESERVA)), "", 0, 0, erro])


COLUNAS_REVISAO = ("revisado", "observacao")


def _revisoes_anteriores(caminho: Path) -> dict[tuple[str, ...], list[str]]:
    """As colunas de revisão já preenchidas no relatório, pela linha (espécie, campo, cores)."""
    if not caminho.exists():
        return {}
    with caminho.open(encoding="utf-8", newline="") as fh:
        linhas = list(csv.DictReader(fh, delimiter="\t"))
    return {
        (r["species_id"], r["caminho"], r["so_da_femea_na_extracao"]): [
            r.get(c) or "" for c in COLUNAS_REVISAO
        ]
        for r in linhas
        if any(r.get(c) for c in COLUNAS_REVISAO)
    }


def _relatorio_curadoria(caminho: Path, fichas: list[Ficha]) -> int:
    """As correções de cor com cores que a extração pôs só na fêmea, para rever (D4).

    A decisão da revisão (`revisado`, `observacao`) continua na linha que não mudou; uma linha
    com outras cores volta sem decisão."""
    anteriores = _revisoes_anteriores(caminho)
    linhas = [
        (f.species.species_id, campo, ", ".join(cores))
        for f in fichas
        for campo, cores in f.curadoria_rever
    ]
    caminho.parent.mkdir(parents=True, exist_ok=True)
    with caminho.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(["species_id", "caminho", "so_da_femea_na_extracao", *COLUNAS_REVISAO])
        for linha in linhas:
            w.writerow([*linha, *anteriores.get(linha, ["", ""])])
    return len(linhas)


def _relatorio_wikipedia(caminho: Path, fichas: list[Ficha]) -> Counter[str]:
    """O que a Wikipedia completou, confirmou e o que ficou de fora, por espécie e campo."""
    completados: Counter[str] = Counter()
    caminho.parent.mkdir(parents=True, exist_ok=True)
    with caminho.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(["species_id", "campo", "acao", "valores"])
        for f in fichas:
            for n in f.wikipedia:
                w.writerow([f.species.species_id, n.campo, n.acao, "; ".join(n.valores)])
                if n.acao == r.COMPLETOU:
                    completados[n.campo] += 1
    return completados


def executar(
    db: Database,
    piloto: bool = False,
    settings: Settings | None = None,
    vocab: Vocabulario | None = None,
    bico: RegrasBico | None = None,
    regras: RegrasFusao | None = None,
    midia_regras: RegrasMidia | None = None,
    ficha_regras: RegrasFicha | None = None,
) -> ResultadoFuse:
    settings = settings or get_settings()
    midia_regras = midia_regras or regras_midia_padrao()
    ficha_regras = ficha_regras or regras_ficha_padrao()
    vocab = vocab or vocabulario_padrao()
    bico = bico or regras_bico_padrao()
    regras = regras or regras_fusao_padrao()

    ids = escopo(db, piloto)
    if not ids:
        raise ValueError("nenhuma espécie no escopo: rode `resolve` antes")
    res = ResultadoFuse(escopo=len(ids))

    por_especie = {
        d["species_id"]: d
        for d in db[SPECIES_OCCURRENCE].find({"species_id": {"$in": ids}}, {"_id": 0})
    }
    res.com_ocorrencia = len(por_especie)

    agora = datetime.now(UTC)
    birdalbum = (settings.BIRDALBUM_REPO, settings.BIRDALBUM_REF)
    fichas: list[Ficha] = []
    for d in carregar(db, ids, por_especie):
        try:
            fichas.append(
                montar(d, vocab, bico, regras, agora, birdalbum, midia_regras, ficha_regras)
            )
        except ValidationError as e:
            res.erros.append((d.species_id, str(e).replace("\n", " ")))
    res.species = gravar(db, [f.species for f in fichas])

    registrados = {d["species_id"] for d in db[SPECIES_REGISTRY].find({}, {"species_id": 1})}
    res.orfas = sorted(
        d["species_id"]
        for d in db[SPECIES].find({}, {"species_id": 1})
        if d["species_id"] not in registrados
    )
    res.relatorio = settings.REPORTS_DIR / "fuse.tsv"
    _relatorio(res.relatorio, fichas, res.erros, res)
    res.curadoria_rever = _relatorio_curadoria(
        settings.REPORTS_DIR / "fuse_curadoria_rever.tsv", fichas
    )
    res.wikipedia = _relatorio_wikipedia(settings.REPORTS_DIR / "fuse_wikipedia.tsv", fichas)
    log.info(res.species.resumo())
    return res
