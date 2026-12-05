"""O cálculo da etapa `ocorrencia`, em funções puras (sem banco).

1. `casar_lugares`: o lugar do eBird (UF por extenso e o nome do município, `county`)
   vira o geocódigo do IBGE: nome normalizado exato na UF, senão fuzzy, como no
   `ingest/ebird.py`.
2. `contar`: as linhas de uma consulta viram listas por (geocódigo, mês).
3. `ocorrencia_da_especie`: as contagens da espécie e o total de listas viram a
   frequência por município, por região imediata (a soma das listas dos municípios, e
   não a média das frequências), por bioma e por mês, com as faixas da legenda.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime

from avesrag_builder.core.models import (
    Contagem,
    Destaque,
    FonteOcorrencia,
    Meses,
    MunicipioOcorrencia,
    PonteGbif,
    RegiaoOcorrencia,
    SpeciesOccurrence,
)
from avesrag_builder.core.regras_ocorrencia import SEM_DADOS, RegrasOcorrencia
from avesrag_builder.core.texto import normalizar_termo
from avesrag_builder.ingest.ebird import casar_municipio

CASAS_FREQUENCIA = 4
Z_95 = 1.959964
MESES = range(1, 13)

Lugar = tuple[str, str]  # (stateprovince, county), como o eBird os escreve
Tabela = dict[tuple[str, int], int]  # (geocódigo, mês) -> listas


@dataclass(frozen=True)
class Municipio:
    geocodigo: str
    nome: str
    uf: str  # sigla
    uf_nome: str
    regiao: str  # código da região imediata
    regiao_nome: str
    bioma: str | None = None  # predominante, da planilha do IBGE
    # Outras grafias do nome (a planilha dos biomas escreve "Açu", a API de localidades
    # "Assú"); o casamento aceita qualquer uma.
    outros_nomes: tuple[str, ...] = ()


@dataclass
class Casamento:
    """O geocódigo de cada lugar do eBird (None sem casamento) e como casou."""

    geocodigo: dict[Lugar, str | None] = field(default_factory=dict)
    tipo: dict[Lugar, str] = field(default_factory=dict)  # exato, fuzzy:NN, sem_uf, sem_match


def casar_lugares(lugares: Iterable[Lugar], municipios: Iterable[Municipio]) -> Casamento:
    por_uf: dict[str, list[dict[str, str]]] = defaultdict(list)
    for m in municipios:
        for nome in (m.nome, *m.outros_nomes):
            por_uf[normalizar_termo(m.uf_nome)].append({"code": m.geocodigo, "name": nome})
    res = Casamento()
    for lugar in sorted(set(lugares)):
        uf, county = lugar
        candidatos = por_uf.get(normalizar_termo(uf))
        if not candidatos:
            res.geocodigo[lugar], res.tipo[lugar] = None, "sem_uf"
            continue
        c = casar_municipio({"nome": county}, candidatos)
        res.geocodigo[lugar], res.tipo[lugar] = c["ebird_code"], c["match_type"]
    return res


def contar(linhas: Iterable[list], casamento: Casamento) -> Tabela:
    """Linhas [stateprovince, county, level2gid, mês, listas] -> listas por (geocódigo, mês).

    Uma lista do eBird tem um só município e um só mês, então somar as linhas (inclusive as
    de `level2gid` diferentes) não conta a mesma lista duas vezes. Lugares sem casamento
    ficam de fora.
    """
    tabela: Tabela = defaultdict(int)
    for uf, county, _gid, mes, listas in linhas:
        geo = casamento.geocodigo.get((uf, county))
        if geo is not None:
            tabela[(geo, int(mes))] += int(listas)
    return dict(tabela)


def _somar(tabela: Tabela, chave) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for (geo, mes), n in tabela.items():
        k = chave(geo, mes)
        if k is not None:
            out[k] += n
    return out


def _lugar(
    regras: RegrasOcorrencia, listas: int, total: int, minimo: int, **extra
) -> RegiaoOcorrencia | MunicipioOcorrencia:
    modelo = MunicipioOcorrencia if "geocodigo" in extra else RegiaoOcorrencia
    return modelo(
        listas=listas,
        total=total,
        frequencia=round(listas / total, CASAS_FREQUENCIA) if total else 0.0,
        faixa=regras.faixa(listas, total, minimo),
        **extra,
    )


def wilson_inferior(listas: int, total: int, z: float = Z_95) -> float:
    """O limite inferior do intervalo de Wilson da frequência.

    Ordena o "Mais frequente em" sem que uma região de 60 listas com 80% passe à frente de
    uma de 5.000 com 75%: a amostra pequena tem o intervalo largo e o limite mais baixo.
    """
    if total <= 0:
        return 0.0
    p = listas / total
    denominador = 1 + z * z / total
    centro = p + z * z / (2 * total)
    margem = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return (centro - margem) / denominador


def biomas(
    esp_por_bioma: dict[str, int], total_por_bioma: dict[str, int], regras: RegrasOcorrencia
) -> list[str]:
    """Os biomas com listas suficientes onde a espécie passa do mínimo de frequência,
    absoluto e relativo ao bioma onde ela é mais frequente."""
    regra = regras.biomas
    freq = {
        b: esp_por_bioma.get(b, 0) / total
        for b, total in total_por_bioma.items()
        if total >= regra.listas_minimas
    }
    if not freq:
        return []
    corte = max(regra.frequencia_minima, regra.relativa_minima * max(freq.values()))
    return sorted(b for b, f in freq.items() if f > 0 and f >= corte)


def ocorrencia_da_especie(
    species_id: str,
    nome_gbif: str,
    ponte: PonteGbif,
    especie: Tabela,
    total: Tabela,
    municipios: dict[str, Municipio],
    regioes_piloto: Collection[str],
    regras: RegrasOcorrencia,
    fonte: FonteOcorrencia,
    agora: datetime,
) -> SpeciesOccurrence:
    def regiao(geo: str, _mes: int) -> str | None:
        m = municipios.get(geo)
        return m.regiao if m else None

    def bioma(geo: str, _mes: int) -> str | None:
        m = municipios.get(geo)
        return m.bioma if m else None

    def no_piloto(geo: str, mes: int) -> int | None:
        return mes if regiao(geo, mes) in regioes_piloto else None

    minimo = regras.minimo_listas

    esp_mun, tot_mun = _somar(especie, lambda g, _m: g), _somar(total, lambda g, _m: g)
    lista_municipios = [
        _lugar(regras, n, tot_mun.get(geo, 0), minimo.municipio, geocodigo=geo)
        for geo, n in sorted(esp_mun.items())
        if n > 0
    ]

    esp_reg, tot_reg = _somar(especie, regiao), _somar(total, regiao)
    regioes = {
        cod: _lugar(regras, esp_reg.get(cod, 0), tot, minimo.regiao)
        for cod, tot in sorted(tot_reg.items())
        if tot > 0
    }

    nomes_regiao = {m.regiao: m for m in municipios.values()}
    com_dado = [(cod, r) for cod, r in regioes.items() if r.faixa != SEM_DADOS and r.listas > 0]
    com_dado.sort(key=lambda x: (-wilson_inferior(x[1].listas, x[1].total), x[0]))
    mais_frequente = [
        Destaque(
            codigo=cod,
            nome=nomes_regiao[cod].regiao_nome,
            uf=nomes_regiao[cod].uf,
            frequencia=r.frequencia,
        )
        for cod, r in com_dado[: regras.destaques]
    ]

    def por_mes(tabela: Tabela, chave) -> list[int]:
        somado = _somar(tabela, chave)
        return [somado.get(m, 0) for m in MESES]

    def mes_brasil(g: str, m: int) -> int | None:
        return m if g in municipios else None

    meses = Meses(
        brasil=[
            Contagem(listas=e, total=t)
            for e, t in zip(por_mes(especie, mes_brasil), por_mes(total, mes_brasil), strict=True)
        ],
        piloto=[
            Contagem(listas=e, total=t)
            for e, t in zip(por_mes(especie, no_piloto), por_mes(total, no_piloto), strict=True)
        ],
    )
    brasil = Contagem(
        listas=sum(c.listas for c in meses.brasil), total=sum(c.total for c in meses.brasil)
    )

    return SpeciesOccurrence(
        species_id=species_id,
        nome_gbif=nome_gbif,
        ponte=ponte,
        municipios=lista_municipios,
        biomas=biomas(_somar(especie, bioma), _somar(total, bioma), regras),
        brasil=brasil,
        regioes=regioes,
        mais_frequente=mais_frequente,
        meses=meses,
        fonte=fonte,
        atualizado_em=agora,
    )
