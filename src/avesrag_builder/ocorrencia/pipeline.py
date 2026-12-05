"""Etapa `ocorrencia`: raw_gbif_ebird + raw_ibge_regioes + raw_ibge + registry -> species_occurrence.

1. Os municípios do IBGE com a região imediata e o bioma predominante.
2. O casamento dos lugares do eBird (UF e município) com o geocódigo, medido em listas
   (M2 do plano_mapa.md), com os que não casaram em `reports/ocorrencia/`.
3. O nome de cada espécie do escopo no GBIF: o nome científico do registry, senão o do
   eBird (`chaves.ebird` -> taxonomia do eBird), senão a ponte de config/ocorrencia.yaml.
4. A frequência por município, região, bioma e mês (`ocorrencia/calculo.py`).
5. Grava só o que mudou (sem o `atualizado_em`) e apaga a ocorrência das espécies do
   escopo que ficaram sem nome no GBIF, para a ficha não mostrar um mapa velho.

Sem chamadas externas. O `fuse` copia o resultado (menos os municípios) para a ficha.
"""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pymongo import DeleteOne, InsertOne, ReplaceOne
from pymongo.database import Database

from avesrag_builder.core.escopo import escopo_padrao
from avesrag_builder.core.logging import get_logger
from avesrag_builder.core.models import FonteOcorrencia, PonteGbif, SpeciesOccurrence
from avesrag_builder.core.regras_ocorrencia import RegrasOcorrencia, regras_ocorrencia_padrao
from avesrag_builder.core.settings import Settings, get_settings
from avesrag_builder.db.collections import (
    RAW_EBIRD,
    RAW_GBIF_EBIRD,
    RAW_IBGE,
    RAW_IBGE_REGIOES,
    SPECIES_OCCURRENCE,
    SPECIES_REGISTRY,
    garantir_indices,
)
from avesrag_builder.fuse.species import escopo
from avesrag_builder.ingest.base import ResultadoIngestao
from avesrag_builder.ingest.gbif_ebird import ID_LISTAS, PREFIXO_ESPECIE
from avesrag_builder.ocorrencia.calculo import (
    Casamento,
    Municipio,
    casar_lugares,
    contar,
    ocorrencia_da_especie,
)

log = get_logger(__name__)

LOTE = 200


class FonteVazia(ValueError):
    """Falta uma das collections de entrada: rode o `ingest` antes."""


@dataclass
class ResultadoOcorrencia:
    escopo: int = 0
    listas_total: int = 0
    listas_casadas: int = 0
    tipos_casamento: Counter[str] = field(default_factory=Counter)
    pontes: Counter[str] = field(default_factory=Counter)
    sem_gbif: list[tuple[str, str]] = field(default_factory=list)  # (species_id, nome)
    gravacao: ResultadoIngestao | None = None
    apagados: int = 0
    relatorios: Path | None = None

    @property
    def pct_casado(self) -> float:
        return 100 * self.listas_casadas / self.listas_total if self.listas_total else 0.0

    def linhas(self) -> list[str]:
        tipos = ", ".join(f"{t} {n}" for t, n in sorted(self.tipos_casamento.items()))
        pontes = ", ".join(f"{p} {n}" for p, n in sorted(self.pontes.items()))
        out = [
            f"ocorrencia: {self.escopo} espécies no escopo; "
            f"{sum(self.pontes.values())} com dados do GBIF ({pontes or 'nenhuma'}), "
            f"{len(self.sem_gbif)} sem nome no GBIF",
            f"  listas casadas com um município do IBGE: {self.listas_casadas} de "
            f"{self.listas_total} ({self.pct_casado:.2f}%); lugares: {tipos}",
        ]
        if self.gravacao:
            out.append(f"  {self.gravacao.resumo()}; {self.apagados} apagados")
        if self.sem_gbif:
            exemplos = ", ".join(n for _, n in self.sem_gbif[:5])
            out.append(f"  sem nome no GBIF (ex.): {exemplos}")
        if self.relatorios:
            out.append(f"  relatórios em {self.relatorios}")
        return out


# ---------------------------------------------------------------------------
# Leitura
# ---------------------------------------------------------------------------


def carregar_municipios(db: Database) -> dict[str, Municipio]:
    ibge = {d["_id"]: d["dados"] for d in db[RAW_IBGE].find()}
    out = {}
    for d in db[RAW_IBGE_REGIOES].find():
        m = d["dados"]
        planilha = ibge.get(d["_id"]) or {}
        outro = planilha.get("Nome do município")
        out[d["_id"]] = Municipio(
            geocodigo=d["_id"],
            nome=m["municipio-nome"],
            uf=m["UF-sigla"],
            uf_nome=m["UF-nome"],
            regiao=str(m["regiao-imediata-id"]),
            regiao_nome=m["regiao-imediata-nome"],
            bioma=planilha.get("Bioma predominante") or None,
            outros_nomes=(outro,) if outro and outro != m["municipio-nome"] else (),
        )
    if not out:
        raise FonteVazia(f"{RAW_IBGE_REGIOES} vazia: rode `ingest ibge_regioes`")
    return out


def nomes_candidatos(
    registros: list[dict[str, Any]], nome_ebird: dict[str, str], pontes: dict[str, str]
) -> dict[str, list[tuple[str, PonteGbif]]]:
    """species_id -> nomes a tentar no GBIF, na ordem: o do registry, o do eBird, a ponte."""
    out = {}
    for reg in registros:
        nome = reg["nome_cientifico"]
        candidatos: list[tuple[str, PonteGbif]] = [(nome, "nome")]
        ebird = nome_ebird.get((reg.get("chaves") or {}).get("ebird") or "")
        if ebird and ebird != nome:
            candidatos.append((ebird, "ebird"))
        if nome in pontes:
            candidatos.append((pontes[nome], "manual"))
        out[reg["species_id"]] = candidatos
    return out


def fonte(regras: RegrasOcorrencia) -> FonteOcorrencia:
    f = regras.fonte
    inicio, fim = f.periodo
    return FonteOcorrencia(
        conjunto=f.conjunto,
        doi=f.doi,
        downloads=[f.downloads.especies.doi, f.downloads.listas.doi],
        licenca=f.licenca,
        periodo=f"{inicio}-{fim}",
        versao_regras=regras.versao,
    )


# ---------------------------------------------------------------------------
# Gravação e relatórios
# ---------------------------------------------------------------------------


def _sem_data(doc: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in doc.items() if k not in ("_id", "atualizado_em")}


def gravar(
    db: Database, ocorrencias: list[SpeciesOccurrence], sem_dado: list[str]
) -> tuple[ResultadoIngestao, int]:
    garantir_indices(db)
    col = db[SPECIES_OCCURRENCE]
    resultado = ResultadoIngestao(fonte="ocorrencia", collection=SPECIES_OCCURRENCE)
    ids = [o.species_id for o in ocorrencias]
    existentes = {d["species_id"]: d for d in col.find({"species_id": {"$in": ids}})}
    ops: list[InsertOne | ReplaceOne | DeleteOne] = []
    for occ in ocorrencias:
        doc = occ.to_mongo()
        atual = existentes.get(occ.species_id)
        if atual is None:
            ops.append(InsertOne(doc))
            resultado.inseridos += 1
        elif _sem_data(atual) == _sem_data(doc):
            resultado.inalterados += 1
        else:
            ops.append(ReplaceOne({"species_id": occ.species_id}, doc))
            resultado.atualizados += 1
    apagar = [
        d["species_id"] for d in col.find({"species_id": {"$in": sem_dado}}, {"species_id": 1})
    ]
    ops.extend(DeleteOne({"species_id": sid}) for sid in apagar)
    for i in range(0, len(ops), LOTE):
        col.bulk_write(ops[i : i + LOTE], ordered=False)
    return resultado, len(apagar)


def _relatorios(
    pasta: Path,
    casamento: Casamento,
    listas_por_lugar: Counter,
    res: ResultadoOcorrencia,
    ocorrencias: list[SpeciesOccurrence],
    regras: RegrasOcorrencia,
) -> None:
    pasta.mkdir(parents=True, exist_ok=True)
    with open(pasta / "lugares_sem_casamento.tsv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["uf", "municipio_ebird", "tipo", "geocodigo", "listas"])
        for lugar, tipo in sorted(casamento.tipo.items(), key=lambda x: -listas_por_lugar[x[0]]):
            if tipo != "exato":
                w.writerow(
                    [*lugar, tipo, casamento.geocodigo[lugar] or "", listas_por_lugar[lugar]]
                )
    with open(pasta / "especies_sem_gbif.tsv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["species_id", "nome_cientifico"])
        w.writerows(res.sem_gbif)
    faixas = _faixas(ocorrencias, regras)
    with open(pasta / "especies.tsv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(
            ["species_id", "nome_gbif", "ponte", "listas", "frequencia_brasil", "municipios"]
            + ["regioes_" + nome for nome in faixas]
            + ["biomas", "mais_frequente"]
        )
        for o in ocorrencias:
            contagem = Counter(r.faixa for r in o.regioes.values())
            w.writerow(
                [
                    o.species_id,
                    o.nome_gbif,
                    o.ponte,
                    o.brasil.listas,
                    round(o.brasil.listas / o.brasil.total, 4) if o.brasil.total else 0,
                    o.n_municipios,
                    *(contagem.get(nome, 0) for nome in faixas),
                    ", ".join(o.biomas),
                    "; ".join(f"{d.nome} ({d.uf}) {d.frequencia:.0%}" for d in o.mais_frequente),
                ]
            )


def _faixas(ocorrencias: list[SpeciesOccurrence], regras: RegrasOcorrencia) -> list[str]:
    vistas = {r.faixa for o in ocorrencias for r in o.regioes.values()}
    ordem = regras.nomes_faixas
    return [f for f in ordem if f in vistas] + sorted(vistas - set(ordem))


# ---------------------------------------------------------------------------
# Execução
# ---------------------------------------------------------------------------


def executar(
    db: Database,
    piloto: bool = False,
    settings: Settings | None = None,
    regras: RegrasOcorrencia | None = None,
) -> ResultadoOcorrencia:
    settings = settings or get_settings()
    regras = regras or regras_ocorrencia_padrao()
    ids = escopo(db, piloto)
    if not ids:
        raise FonteVazia("nenhuma espécie no escopo: rode `resolve` antes")
    res = ResultadoOcorrencia(escopo=len(ids))

    municipios = carregar_municipios(db)
    escopo_geo = escopo_padrao(settings).geocodigos
    sem_regiao = [g for g in escopo_geo if g not in municipios]
    if sem_regiao:
        raise FonteVazia(f"municípios do config/escopo.yaml sem região imediata: {sem_regiao}")
    regioes_piloto = frozenset(municipios[g].regiao for g in escopo_geo)
    doc_listas = db[RAW_GBIF_EBIRD].find_one({"_id": ID_LISTAS})
    if doc_listas is None:
        raise FonteVazia(f"{RAW_GBIF_EBIRD} sem o total de listas: rode `ingest gbif_ebird`")
    linhas_total = doc_listas["dados"]["linhas"]

    listas_por_lugar: Counter = Counter()
    for uf, county, _gid, _mes, n in linhas_total:
        listas_por_lugar[(uf, county)] += n
    casamento = casar_lugares(listas_por_lugar, municipios.values())
    total = contar(linhas_total, casamento)
    res.listas_total = sum(listas_por_lugar.values())
    res.listas_casadas = sum(total.values())
    res.tipos_casamento = Counter(t.split(":")[0] for t in casamento.tipo.values())

    registros = list(db[SPECIES_REGISTRY].find({"species_id": {"$in": ids}}))
    codigos = [(r.get("chaves") or {}).get("ebird") for r in registros]
    nome_ebird = {
        d["_id"].removeprefix("taxon:"): d["dados"].get("sciName")
        for d in db[RAW_EBIRD].find(
            {"_id": {"$in": [f"taxon:{c}" for c in codigos if c]}}, {"dados.sciName": 1}
        )
    }
    candidatos = nomes_candidatos(registros, nome_ebird, regras.pontes_nomes)
    todos = {f"{PREFIXO_ESPECIE}{n}" for cs in candidatos.values() for n, _ in cs}
    existentes = {
        d["_id"] for d in db[RAW_GBIF_EBIRD].find({"_id": {"$in": sorted(todos)}}, {"_id": 1})
    }
    nome_registry = {r["species_id"]: r["nome_cientifico"] for r in registros}

    agora = datetime.now(UTC)
    f = fonte(regras)
    ocorrencias: list[SpeciesOccurrence] = []
    for sid in sorted(candidatos):
        escolhido = next(
            ((n, p) for n, p in candidatos[sid] if f"{PREFIXO_ESPECIE}{n}" in existentes), None
        )
        if escolhido is None:
            res.sem_gbif.append((sid, nome_registry[sid]))
            continue
        nome, ponte = escolhido
        dados = db[RAW_GBIF_EBIRD].find_one({"_id": f"{PREFIXO_ESPECIE}{nome}"})["dados"]
        ocorrencias.append(
            ocorrencia_da_especie(
                sid,
                nome,
                ponte,
                contar(dados["linhas"], casamento),
                total,
                municipios,
                regioes_piloto,
                regras,
                f,
                agora,
            )
        )
        res.pontes[ponte] += 1

    res.gravacao, res.apagados = gravar(db, ocorrencias, [s for s, _ in res.sem_gbif])
    res.relatorios = settings.REPORTS_DIR / "ocorrencia"
    _relatorios(res.relatorios, casamento, listas_por_lugar, res, ocorrencias, regras)
    for linha in res.linhas():
        log.info(linha)
    return res
