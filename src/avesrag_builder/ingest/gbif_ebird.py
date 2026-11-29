"""eBird pelo GBIF (consultas SQL) -> raw_gbif_ebird.

Lê os dois downloads de `GBIF_DIR` (data/raw/gbif/, fora do git), achados pela chave de
cada um em `config/ocorrencia.yaml`: um zip com um TSV, como o GBIF entrega. Sem rede.

- `especie:<nome científico do GBIF>`: as linhas da consulta 1 dessa espécie
  (listas distintas com ela, por UF, município do eBird, `level2gid` do GADM e mês);
- `listas`: as linhas da consulta 2 (o total de listas distintas, o denominador).

As linhas ficam como vieram, em tabela (`colunas` e `linhas`, ordenadas), para caber no
documento: a espécie mais vista (o bem-te-vi) tem ~45 mil linhas. Um download novo (outra
chave no YAML) regrava só as espécies cujas linhas mudaram.
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import pandas as pd
from pymongo.database import Database

from avesrag_builder.core.logging import get_logger
from avesrag_builder.core.regras_ocorrencia import RegrasOcorrencia, regras_ocorrencia_padrao
from avesrag_builder.core.settings import Settings, get_settings
from avesrag_builder.db.collections import RAW_GBIF_EBIRD
from avesrag_builder.ingest.base import Registro, ResultadoIngestao, gravar_envelopes

log = get_logger(__name__)

FONTE = "gbif_ebird"
PREFIXO_ESPECIE = "especie:"
ID_LISTAS = "listas"

COLUNAS_LUGAR = ["stateprovince", "county", "level2gid", "month", "listas"]
COLUNAS_ESPECIE = ["specieskey", "species", *COLUNAS_LUGAR]


class DownloadAusente(FileNotFoundError):
    """O arquivo do download citado em config/ocorrencia.yaml não está em GBIF_DIR."""


def localizar(pasta: Path, chave: str) -> Path:
    """O zip do download: o nome do arquivo contém a chave (ex.: consulta-1-<chave>.zip)."""
    achados = sorted(pasta.glob(f"*{chave}*.zip"))
    if not achados:
        raise DownloadAusente(
            f"nenhum zip com a chave {chave} em {pasta}: baixe o download do GBIF para lá"
        )
    if len(achados) > 1:
        raise DownloadAusente(f"mais de um zip com a chave {chave} em {pasta}: {achados}")
    return achados[0]


def ler_tsv(caminho: Path, colunas: list[str]) -> pd.DataFrame:
    """O TSV de dentro do zip, com as colunas conferidas; `month` e `listas` como inteiros."""
    with zipfile.ZipFile(caminho) as z:
        nomes = [n for n in z.namelist() if n.endswith(".csv") or n.endswith(".tsv")]
        if len(nomes) != 1:
            raise ValueError(f"{caminho}: esperava um TSV dentro do zip, achei {z.namelist()}")
        with z.open(nomes[0]) as f:
            df = pd.read_csv(f, sep="\t", dtype=str, keep_default_na=False)
    if list(df.columns) != colunas:
        raise ValueError(f"{caminho}: colunas {list(df.columns)}, esperava {colunas}")
    df["month"] = df["month"].astype(int)
    df["listas"] = df["listas"].astype(int)
    return df


def _linhas(df: pd.DataFrame) -> list[list[Any]]:
    ordenado = df[COLUNAS_LUGAR].sort_values(COLUNAS_LUGAR[:4], kind="mergesort")
    return [
        [str(a), str(b), str(c), int(m), int(n)] for a, b, c, m, n in ordenado.itertuples(False)
    ]


def registros_especies(df: pd.DataFrame, download: str) -> list[Registro]:
    registros = []
    for (chave, nome), grupo in df.groupby(["specieskey", "species"], sort=True):
        dados = {
            "specieskey": chave,
            "species": nome,
            "download": download,
            "colunas": COLUNAS_LUGAR,
            "linhas": _linhas(grupo),
        }
        registros.append((f"{PREFIXO_ESPECIE}{nome}", dados))
    return registros


def registro_listas(df: pd.DataFrame, download: str) -> Registro:
    dados = {"download": download, "colunas": COLUNAS_LUGAR, "linhas": _linhas(df)}
    return ID_LISTAS, dados


def ingerir(
    db: Database,
    settings: Settings | None = None,
    regras: RegrasOcorrencia | None = None,
) -> list[ResultadoIngestao]:
    settings = settings or get_settings()
    regras = regras or regras_ocorrencia_padrao()
    downloads = regras.fonte.downloads
    col = db[RAW_GBIF_EBIRD]

    caminho = localizar(settings.GBIF_DIR, downloads.listas.chave)
    log.info(f"Lendo {caminho.name}…")
    listas = gravar_envelopes(
        col,
        [registro_listas(ler_tsv(caminho, COLUNAS_LUGAR), downloads.listas.chave)],
        f"{FONTE} (listas)",
    )

    caminho = localizar(settings.GBIF_DIR, downloads.especies.chave)
    log.info(f"Lendo {caminho.name} (milhões de linhas, leva um minuto)…")
    df = ler_tsv(caminho, COLUNAS_ESPECIE)
    especies = gravar_envelopes(
        col,
        registros_especies(df, downloads.especies.chave),
        f"{FONTE} (espécies)",
        completo=True,
        prefixo_completo=PREFIXO_ESPECIE,
    )
    return [listas, especies]
