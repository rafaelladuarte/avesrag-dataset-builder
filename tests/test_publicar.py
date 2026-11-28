"""Publicação da base para o beta (`publicar`, plano_ciclo3.md §3.1): só o que pode subir."""

import pytest
from typer.testing import CliRunner

from avesrag_builder.cli import app
from avesrag_builder.db.publicar import (
    COLECOES_PUBLICAS,
    PublicacaoRecusada,
    copiar,
    mesmo_banco,
)

runner = CliRunner()


def test_so_sobem_as_fichas_e_os_documentos_de_busca():
    # P5: nada das raw_*, da extração nem da curadoria
    assert COLECOES_PUBLICAS == ("species", "species_retrieval_docs")


@pytest.mark.parametrize(
    "nome", ["raw_wikiaves", "species_extractions", "raw_texto_manual", "species_overrides"]
)
def test_copiar_recusa_collection_que_nao_e_publica(nome):
    with pytest.raises(PublicacaoRecusada, match="não é uma collection pública"):
        copiar(None, None, nome)


def test_mesmo_banco():
    assert mesmo_banco("mongodb://a:1/", "x", "mongodb://a:1", "x")
    assert not mesmo_banco("mongodb://a:1", "x", "mongodb://a:1", "y")
    assert not mesmo_banco("mongodb://a:1", "x", "mongodb+srv://b", "x")


def test_cli_recusa_publicar_no_proprio_banco(monkeypatch):
    monkeypatch.setenv("MONGODB_URI", "mongodb://localhost:27999/")
    monkeypatch.setenv("MONGODB_DATABASE", "avesrag")
    r = runner.invoke(app, ["publicar", "--uri", "mongodb://localhost:27999"])
    assert r.exit_code == 2
    assert "próprio banco" in r.output


def test_cli_exige_a_uri(monkeypatch):
    monkeypatch.delenv("AVESRAG_PUBLICAR_URI", raising=False)
    r = runner.invoke(app, ["publicar"])
    assert r.exit_code != 0
