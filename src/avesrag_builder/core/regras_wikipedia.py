"""Leitura e validação de `config/wikipedia.yaml` (planos/plano_wikipedia.md).

Diz a que grupo pertence cada seção de um artigo da Wikipedia em inglês e quais seções
não se traduzem. O arquivo se valida ao carregar, no padrão dos outros `config/*.yaml`.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from avesrag_builder.core.settings import get_settings
from avesrag_builder.core.vocabulario import VocabularioInvalido, _erros_pydantic, _ler_yaml

INTRODUCAO = "introducao"
OUTROS = "outros"
NAO_TRADUZIR = "nao_traduzir"


def normalizar_titulo(titulo: str) -> str:
    return " ".join(titulo.split()).casefold()


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ParametrosTraducao(_Base):
    caracteres_por_parte: int = Field(ge=1000)
    caracteres_para_conferir: int = Field(ge=1)
    razao_minima: float = Field(gt=0)
    razao_maxima: float = Field(gt=0)

    @model_validator(mode="after")
    def _faixa(self) -> ParametrosTraducao:
        if self.razao_minima >= self.razao_maxima:
            raise ValueError("razao_minima precisa ser menor que razao_maxima")
        return self


class TermoGlossario(_Base):
    en: str = Field(min_length=1)
    pt: str = Field(min_length=1)
    atributo: str | None = None  # atributo do vocabulário ou "parte" (cores_por_parte)


class RegrasWikipediaArquivo(_Base):
    versao: str = Field(min_length=1)
    grupos: dict[str, list[str]] = Field(min_length=1)
    nao_traduzir: list[str] = Field(default_factory=list)
    traducao: ParametrosTraducao
    glossario: list[TermoGlossario] = Field(default_factory=list)

    @model_validator(mode="after")
    def _titulos_sem_repeticao(self) -> RegrasWikipediaArquivo:
        reservados = {INTRODUCAO, OUTROS, NAO_TRADUZIR}
        if invalidos := reservados & set(self.grupos):
            raise ValueError(f"nome de grupo reservado: {', '.join(sorted(invalidos))}")
        vistos: dict[str, str] = {}
        for grupo, titulos in [*self.grupos.items(), (NAO_TRADUZIR, self.nao_traduzir)]:
            for titulo in titulos:
                chave = normalizar_titulo(titulo)
                if not chave:
                    raise ValueError(f"título vazio em {grupo}")
                if chave in vistos:
                    raise ValueError(f"título '{titulo}' em {vistos[chave]} e em {grupo}")
                vistos[chave] = grupo
        termos = [normalizar_titulo(t.en) for t in self.glossario]
        if repetidos := sorted({t for t in termos if termos.count(t) > 1}):
            raise ValueError(f"glossario: termo repetido: {', '.join(repetidos)}")
        return self


class RegrasWikipedia:
    def __init__(self, arquivo: RegrasWikipediaArquivo, path: Path | None = None):
        self.arquivo = arquivo
        self.path = path
        self._grupo = {
            normalizar_titulo(t): g for g, titulos in arquivo.grupos.items() for t in titulos
        }
        self._grupo |= {normalizar_titulo(t): NAO_TRADUZIR for t in arquivo.nao_traduzir}

    @property
    def versao(self) -> str:
        return self.arquivo.versao

    @property
    def traducao(self) -> ParametrosTraducao:
        return self.arquivo.traducao

    def glossario_para_prompt(self) -> str:
        """Uma linha por termo, "inglês -> português", para o system do b05."""
        return "\n".join(f"- {t.en} -> {t.pt}" for t in self.arquivo.glossario)

    def grupo_do_titulo(self, titulo: str | None) -> str | None:
        """O grupo de um título; None quando ele não está no arquivo."""
        if titulo is None:
            return INTRODUCAO
        return self._grupo.get(normalizar_titulo(titulo))

    def grupos_das_secoes(self, secoes: Sequence[dict[str, Any]]) -> list[str]:
        """O grupo de cada seção, na ordem. Uma subseção sem título conhecido herda o grupo
        da seção de cima (`pai`); uma seção de nível 2 sem título conhecido é `outros`."""
        grupos: list[str] = []
        por_titulo: dict[str, str] = {}
        for secao in secoes:
            grupo = self.grupo_do_titulo(secao.get("titulo"))
            if grupo is None:
                pai = secao.get("pai")
                grupo = por_titulo.get(pai, OUTROS) if pai else OUTROS
            if secao.get("titulo") is not None:
                por_titulo[secao["titulo"]] = grupo
            grupos.append(grupo)
        return grupos


def carregar_regras_wikipedia(path: Path) -> RegrasWikipedia:
    bruto = _ler_yaml(path)
    try:
        return RegrasWikipedia(RegrasWikipediaArquivo.model_validate(bruto), path)
    except ValidationError as e:
        raise VocabularioInvalido(path, _erros_pydantic(e)) from e


@lru_cache
def regras_wikipedia_padrao() -> RegrasWikipedia:
    return carregar_regras_wikipedia(get_settings().CONFIG_DIR / "wikipedia.yaml")
