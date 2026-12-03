"""Testes para config/regras_silhueta.yaml e avesrag_builder.core.regras_silhueta."""

import textwrap

import pytest

from avesrag_builder.core.regras_silhueta import (
    carregar_regras_silhueta,
    regras_silhueta_padrao,
)
from avesrag_builder.core.vocabulario import VocabularioInvalido

MINIMO = """
versao: "t"
padrao: passarinho
valores:
  passarinho: { rotulo: passarinho, descricao: "x" }
  garca: { rotulo: garça, descricao: "x" }
  pato: { rotulo: pato, descricao: "x" }
medidas:
  cauda: { cortes: [32, 44], valores: [curta, media, longa], margem: 1.5 }
"""


def _carregar(tmp_path, extra: str = "", base: str = MINIMO):
    path = tmp_path / "regras_silhueta.yaml"
    path.write_text(textwrap.dedent(base) + textwrap.dedent(extra), encoding="utf-8")
    return carregar_regras_silhueta(path)


def _erros(tmp_path, extra: str = "", base: str = MINIMO) -> str:
    with pytest.raises(VocabularioInvalido) as exc:
        _carregar(tmp_path, extra, base)
    return str(exc.value)


class TestArquivoReal:
    def test_carrega(self):
        regras = regras_silhueta_padrao()
        assert regras.versao
        assert regras.arquivo.padrao in regras.valores()

    def test_exemplos(self):
        r = regras_silhueta_padrao()
        assert r.silhuetas("Apodiformes", "Trochilidae") == ["beija_flor"]
        assert r.silhuetas("Apodiformes", "Apodidae") == ["andorinha"]
        assert r.silhuetas("Passeriformes", "Hirundinidae") == ["andorinha"]
        assert r.silhuetas("Passeriformes", "Tyrannidae") == ["passarinho"]
        assert r.silhuetas("Pelecaniformes", "Ardeidae") == ["garca"]
        assert r.rotulo("beija_flor") == "beija-flor"


class TestPrecedencia:
    def test_genero_familia_ordem_padrao(self, tmp_path):
        r = _carregar(
            tmp_path,
            """
            por_ordem: { Pelecaniformes: garca }
            por_familia: { Anhingidae: pato }
            por_genero: { Tigrisoma: [garca, pato] }
            """,
        )
        assert r.silhuetas("Pelecaniformes", "Ardeidae", "Tigrisoma") == ["garca", "pato"]
        assert r.silhuetas("Pelecaniformes", "Anhingidae", "Anhinga") == ["pato"]
        assert r.silhuetas("Pelecaniformes", "Ardeidae", "Ardea") == ["garca"]
        assert r.silhuetas("Passeriformes", "Tyrannidae", "Pitangus") == ["passarinho"]
        assert r.silhuetas(None) == ["passarinho"]

    def test_da_taxonomia(self, tmp_path):
        r = _carregar(tmp_path, "por_familia: { Ardeidae: garca }\n")
        assert r.da_taxonomia({"ordem": "X", "familia": "Ardeidae", "genero": "Y"}) == ["garca"]
        assert r.da_taxonomia(None) == ["passarinho"]


class TestValidacao:
    def test_alvo_desconhecido(self, tmp_path):
        assert "por_familia.Ardeidae: 'coruja' não está em valores" in _erros(
            tmp_path, "por_familia: { Ardeidae: coruja }\n"
        )

    def test_padrao_desconhecido(self, tmp_path):
        base = MINIMO.replace("padrao: passarinho", "padrao: coruja")
        assert "padrao: 'coruja'" in _erros(tmp_path, base=base)

    def test_mais_de_duas(self, tmp_path):
        assert "use de 1 a 2" in _erros(tmp_path, "por_ordem: { X: [garca, pato, passarinho] }\n")

    def test_repetida(self, tmp_path):
        assert "repetida" in _erros(tmp_path, "por_ordem: { X: [garca, garca] }\n")

    def test_valor_com_acento(self, tmp_path):
        base = MINIMO.replace("medidas:", '  garça: { rotulo: garça, descricao: "x" }\nmedidas:')
        assert "valores.garça" in _erros(tmp_path, base=base)

    def test_campo_desconhecido(self, tmp_path):
        assert "por_especie" in _erros(tmp_path, "por_especie: {}\n")

    def test_chave_duplicada(self, tmp_path):
        assert "duplicada" in _erros(tmp_path, "por_ordem:\n  X: garca\n  X: pato\n")


class TestMedidas:
    def test_classes_e_margem(self, tmp_path):
        r = _carregar(tmp_path)
        assert r.classe_medida("cauda", 20) == ["curta"]
        assert r.classe_medida("cauda", 38) == ["media"]
        assert r.classe_medida("cauda", 50) == ["longa"]
        assert r.classe_medida("cauda", 31) == ["curta", "media"]
        assert r.classe_medida("cauda", 44.5) == ["media", "longa"]

    def test_arquivo_real(self):
        r = regras_silhueta_padrao()
        assert r.classe_medida("cauda", 17) == ["curta"]  # garça-branca-grande
        assert r.classe_medida("cauda", 55) == ["longa"]  # anu-branco

    def test_valores_e_cortes(self, tmp_path):
        base = MINIMO.replace("valores: [curta, media, longa]", "valores: [curta, longa]")
        assert "um valor a mais que os cortes" in _erros(tmp_path, base=base)

    def test_cortes_fora_de_ordem(self, tmp_path):
        base = MINIMO.replace("cortes: [32, 44]", "cortes: [44, 32]")
        assert "crescentes" in _erros(tmp_path, base=base)
