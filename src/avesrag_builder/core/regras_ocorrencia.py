"""Leitura e validação de `config/ocorrencia.yaml` (planos/plano_mapa.md).

A fonte (os downloads do GBIF e os DOIs), os mínimos de listas, as faixas da legenda, a
regra dos biomas e as pontes de nomes para o GBIF. O arquivo se valida ao carregar, no
padrão dos outros `config/*.yaml`.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from avesrag_builder.core.settings import get_settings
from avesrag_builder.core.vocabulario import VocabularioInvalido, _erros_pydantic, _ler_yaml

SEM_REGISTRO = "sem_registro"
SEM_DADOS = "sem_dados"


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Download(_Base):
    chave: str = Field(min_length=1)
    doi: str = Field(min_length=1)
    consulta: str = Field(min_length=1)


class Downloads(_Base):
    especies: Download
    listas: Download


class Fonte(_Base):
    conjunto: str = Field(min_length=1)
    doi: str = Field(min_length=1)
    licenca: str = Field(min_length=1)
    periodo: tuple[int, int]
    downloads: Downloads


class MinimoListas(_Base):
    regiao: int = Field(ge=1)
    municipio: int = Field(ge=1)


class Faixa(_Base):
    nome: str = Field(min_length=1)
    minimo: float = Field(ge=0, le=1)


class RegraBiomas(_Base):
    listas_minimas: int = Field(ge=1)
    frequencia_minima: float = Field(ge=0, le=1)
    relativa_minima: float = Field(ge=0, le=1)


class Ponte(_Base):
    gbif: str = Field(min_length=1)
    motivo: str = Field(min_length=1)


class RegrasOcorrenciaArquivo(_Base):
    versao: str
    fonte: Fonte
    minimo_listas: MinimoListas
    faixas: list[Faixa] = Field(min_length=1)
    biomas: RegraBiomas
    destaques: int = Field(ge=1)
    pontes_nomes: dict[str, Ponte] = Field(default_factory=dict)


class RegrasOcorrencia:
    def __init__(self, arquivo: RegrasOcorrenciaArquivo, origem: Path | str = "<memória>"):
        erros = []
        inicio, fim = arquivo.fonte.periodo
        if inicio > fim:
            erros.append(f"fonte.periodo: {inicio} depois de {fim}")
        nomes = [f.nome for f in arquivo.faixas]
        if len(set(nomes)) != len(nomes):
            erros.append("faixas: nome repetido")
        for nome in (SEM_REGISTRO, SEM_DADOS):
            if nome in nomes:
                erros.append(f"faixas: {nome!r} é reservado (a etapa o atribui sozinha)")
        minimos = [f.minimo for f in arquivo.faixas]
        if minimos != sorted(minimos, reverse=True) or len(set(minimos)) != len(minimos):
            erros.append("faixas: os mínimos devem cair estritamente, da maior para a menor")
        elif minimos[-1] != 0:
            erros.append("faixas: a última deve ter mínimo 0 (qualquer frequência acima de zero)")
        if erros:
            raise VocabularioInvalido(origem, erros)
        self.arquivo = arquivo
        self.versao = arquivo.versao
        self.origem = str(origem)

    @property
    def fonte(self) -> Fonte:
        return self.arquivo.fonte

    @property
    def minimo_listas(self) -> MinimoListas:
        return self.arquivo.minimo_listas

    @property
    def biomas(self) -> RegraBiomas:
        return self.arquivo.biomas

    @property
    def destaques(self) -> int:
        return self.arquivo.destaques

    @property
    def pontes_nomes(self) -> dict[str, str]:
        return {nome: p.gbif for nome, p in self.arquivo.pontes_nomes.items()}

    @property
    def nomes_faixas(self) -> list[str]:
        """As faixas da legenda, da mais frequente para "sem_dados"."""
        return [f.nome for f in self.arquivo.faixas] + [SEM_REGISTRO, SEM_DADOS]

    def faixa(self, listas: int, total: int, minimo: int) -> str:
        """A faixa de uma região: `sem_dados` abaixo do mínimo de listas, senão pela frequência."""
        if total < minimo:
            return SEM_DADOS
        if listas <= 0:
            return SEM_REGISTRO
        frequencia = listas / total
        for f in self.arquivo.faixas:
            if frequencia >= f.minimo:
                return f.nome
        return self.arquivo.faixas[-1].nome  # inalcançável: a última tem mínimo 0


def carregar_regras_ocorrencia(path: Path) -> RegrasOcorrencia:
    bruto = _ler_yaml(path)
    try:
        return RegrasOcorrencia(RegrasOcorrenciaArquivo.model_validate(bruto), path)
    except ValidationError as e:
        raise VocabularioInvalido(path, _erros_pydantic(e)) from e


@lru_cache
def regras_ocorrencia_padrao() -> RegrasOcorrencia:
    return carregar_regras_ocorrencia(get_settings().CONFIG_DIR / "ocorrencia.yaml")
