"""Testes de `config/escopo.yaml` e `config/sinonimos.yaml` (ciclo 3b, B23 e B1)."""

import pytest

from avesrag_builder.core.escopo import (
    carregar_escopo,
    carregar_sinonimos,
    escopo_padrao,
    geocodigos_do_piloto,
    sinonimos_padrao,
)
from avesrag_builder.core.settings import Settings
from avesrag_builder.core.vocabulario import VocabularioInvalido
from avesrag_builder.ingest.wikiaves import selecionar_piloto


def test_escopo_do_repositorio_e_o_triangulo():
    e = escopo_padrao()
    assert e.nome == "Triângulo Mineiro" and len(e.geocodigos) == 35
    assert "3170206" in e.geocodigos  # Uberlândia
    assert {m.microrregiao for m in e.municipios} == {
        "Uberlândia",
        "Uberaba",
        "Frutal",
        "Ituiutaba",
    }


def test_geocodigos_dados_valem_por_cima_do_arquivo():
    assert geocodigos_do_piloto(["1234567"]) == ["1234567"]
    assert len(geocodigos_do_piloto()) == 35


def test_escopo_pelo_settings(tmp_path):
    caminho = tmp_path / "escopo.yaml"
    caminho.write_text(
        'versao: "1"\nnome: X\nuf: MG\nmunicipios:\n'
        '  - {geocodigo: "3170206", nome: Uberlândia, microrregiao: Uberlândia}\n',
        encoding="utf-8",
    )
    assert escopo_padrao(Settings(_env_file=None, ESCOPO_YAML=caminho)).geocodigos == ["3170206"]


@pytest.mark.parametrize(
    "municipios, erro",
    [
        ('  - {geocodigo: "317020", nome: X, microrregiao: Y}\n', "geocodigo"),
        (
            '  - {geocodigo: "3170206", nome: X, microrregiao: Y}\n'
            '  - {geocodigo: "3170206", nome: Z, microrregiao: Y}\n',
            "repetido",
        ),
    ],
)
def test_escopo_invalido(tmp_path, municipios, erro):
    caminho = tmp_path / "escopo.yaml"
    caminho.write_text(f'versao: "1"\nnome: X\nuf: MG\nmunicipios:\n{municipios}', "utf-8")
    with pytest.raises(VocabularioInvalido, match=erro):
        carregar_escopo(caminho)


def test_sinonimos_do_repositorio():
    s = sinonimos_padrao()
    w = s.wikiaves_para_ebird()
    assert w["Geothlypis aequinoctialis"] == "Geothlypis velata"
    assert w["Urubitinga coronata"] == "Buteogallus coronatus"
    assert s.ebird_para_wikiaves()["Bubo nacurutu"] == {"Bubo virginianus"}


def test_sinonimo_repetido_e_recusado(tmp_path):
    caminho = tmp_path / "s.yaml"
    caminho.write_text(
        'versao: "1"\nebird:\n'
        "  - {ebird: Aaa bbb, wikiaves: Ccc ddd}\n"
        "  - {ebird: Aaa bbb, wikiaves: Eee fff}\n",
        encoding="utf-8",
    )
    with pytest.raises(VocabularioInvalido, match="mais de uma linha"):
        carregar_sinonimos(caminho)


def test_pagina_do_wikiaves_pelo_sinonimo():
    escolhidas, sem = selecionar_piloto(
        ["Geothlypis velata"],
        {"Geothlypis aequinoctialis", "Geothlypis agilis"},
        [("sinonimo", sinonimos_padrao().ebird_para_wikiaves())],
    )
    assert escolhidas == {"Geothlypis aequinoctialis": "sinonimo:Geothlypis velata"}
    assert sem == []
