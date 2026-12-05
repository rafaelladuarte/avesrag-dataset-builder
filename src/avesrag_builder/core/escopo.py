"""Leitura e validação de `config/escopo.yaml` e `config/sinonimos.yaml` (ciclo 3b, B23 e B1).

O escopo é a lista de municípios do IBGE cujas listas do eBird definem as espécies do piloto
(D5; era o `PILOTO_MUNICIPIO_IBGE`, um município só). Os sinônimos ligam o nome científico
do eBird ao do WikiAves quando nenhuma ponte casa os dois. Os dois arquivos se validam ao
carregar, no padrão dos outros `config/*.yaml`.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from avesrag_builder.core.settings import Settings, get_settings
from avesrag_builder.core.vocabulario import VocabularioInvalido, _erros_pydantic, _ler_yaml


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Municipio(_Base):
    geocodigo: str = Field(pattern=r"^\d{7}$")
    nome: str = Field(min_length=1)
    microrregiao: str = Field(min_length=1)


class Escopo(_Base):
    versao: str = Field(min_length=1)
    nome: str = Field(min_length=1)
    uf: str = Field(pattern=r"^[A-Z]{2}$")
    municipios: list[Municipio] = Field(min_length=1)

    @model_validator(mode="after")
    def _sem_repeticao(self) -> Escopo:
        vistos: set[str] = set()
        for m in self.municipios:
            if m.geocodigo in vistos:
                raise ValueError(f"geocódigo repetido: {m.geocodigo}")
            vistos.add(m.geocodigo)
        return self

    @property
    def geocodigos(self) -> list[str]:
        return [m.geocodigo for m in self.municipios]


class Sinonimo(_Base):
    ebird: str = Field(min_length=3)
    wikiaves: str = Field(min_length=3)
    nota: str = ""


class Sinonimos(_Base):
    versao: str = Field(min_length=1)
    ebird: list[Sinonimo] = Field(default_factory=list)

    @model_validator(mode="after")
    def _um_para_um(self) -> Sinonimos:
        for lado in ("ebird", "wikiaves"):
            nomes = [getattr(s, lado) for s in self.ebird]
            repetidos = sorted({n for n in nomes if nomes.count(n) > 1})
            if repetidos:
                raise ValueError(f"nome do {lado} em mais de uma linha: {repetidos}")
        return self

    def wikiaves_para_ebird(self) -> dict[str, str]:
        return {s.wikiaves: s.ebird for s in self.ebird}

    def ebird_para_wikiaves(self) -> dict[str, set[str]]:
        """No formato das pontes do `ingest wikiaves` (nome eBird -> nomes WikiAves)."""
        return {s.ebird: {s.wikiaves} for s in self.ebird}


def carregar_escopo(path: Path) -> Escopo:
    bruto = _ler_yaml(path)
    try:
        return Escopo.model_validate(bruto)
    except ValidationError as e:
        raise VocabularioInvalido(path, _erros_pydantic(e)) from e


def carregar_sinonimos(path: Path) -> Sinonimos:
    bruto = _ler_yaml(path)
    try:
        return Sinonimos.model_validate(bruto)
    except ValidationError as e:
        raise VocabularioInvalido(path, _erros_pydantic(e)) from e


@lru_cache
def _escopo_em(path: Path) -> Escopo:
    return carregar_escopo(path)


def escopo_padrao(settings: Settings | None = None) -> Escopo:
    """O escopo do `ESCOPO_YAML` dos settings dados (ou dos globais)."""
    return _escopo_em((settings or get_settings()).ESCOPO_YAML)


def geocodigos_do_piloto(geocodigos: Sequence[str] | None = None) -> list[str]:
    """Os geocódigos dados ou, sem eles, os do `config/escopo.yaml`."""
    return list(geocodigos) if geocodigos else escopo_padrao().geocodigos


@lru_cache
def sinonimos_padrao() -> Sinonimos:
    return carregar_sinonimos(get_settings().CONFIG_DIR / "sinonimos.yaml")
