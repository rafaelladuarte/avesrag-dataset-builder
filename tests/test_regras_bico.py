"""Testes para config/regras_bico.yaml e avesrag_builder.core.vocabulario.RegrasBico."""

import textwrap

import pandas as pd
import pytest

from avesrag_builder.core.settings import get_settings
from avesrag_builder.core.vocabulario import (
    VocabularioInvalido,
    carregar_regras_bico,
    regras_bico_padrao,
    vocabulario_padrao,
)


@pytest.fixture(scope="module")
def regras():
    return regras_bico_padrao()


def _yaml_real() -> str:
    return (get_settings().CONFIG_DIR / "regras_bico.yaml").read_text(encoding="utf-8")


def _erros(tmp_path, conteudo: str) -> str:
    path = tmp_path / "regras_bico.yaml"
    path.write_text(textwrap.dedent(conteudo), encoding="utf-8")
    with pytest.raises(VocabularioInvalido) as exc:
        carregar_regras_bico(path, vocabulario_padrao())
    return str(exc.value)


class TestArquivoReal:
    def test_carrega(self, regras):
        assert regras.versao

    def test_todo_tipo_tem_perfil(self, regras):
        tipos = set(vocabulario_padrao().valores("bico_tipo"))
        assert set(regras.arquivo.perfil_visual) == tipos

    @pytest.mark.parametrize(
        "familia, tipo",
        [
            ("Columbidae", "generalista"),  # pombas
            ("Psittacidae", "quebrador"),  # papagaios
            ("Accipitridae", "raptorial"),  # gaviões
            ("Trochilidae", "nectarivoro"),
            ("Picidae", "insetos_em_troncos"),
            ("Ramphastidae", "frugivoro"),
            ("Cathartidae", "carniceiro"),
            ("Anatidae", "filtrador"),
            ("Tytonidae", "raptorial"),
            ("Pandionidae", "raptorial"),
            ("Scolopacidae", "limicola_sondador"),
            ("Threskiornithidae", "limicola_sondador"),
            ("Rallidae", "generalista"),
            ("Caprimulgidae", "insetivoro"),
        ],
    )
    def test_regra_por_familia(self, regras, familia, tipo):
        assert regras.tipo_por_familia(familia) == tipo

    @pytest.mark.parametrize(
        "dimensao, razao, valor",
        [
            ("comprimento", 5.49, "curto"),
            ("comprimento", 5.5, "medio"),  # o corte pertence à faixa de cima
            ("comprimento", 11.9, "longo"),
            ("comprimento", 30.0, "muito_longo"),
            ("espessura", 1.0, "fino"),
            ("espessura", 2.29, "intermediario"),
            ("espessura", 4.5, "muito_grosso"),
        ],
    )
    def test_classe_medida(self, regras, dimensao, razao, valor):
        assert regras.classe_medida(dimensao, razao) == valor

    def test_familia_sem_regra(self, regras):
        assert regras.tipo_por_familia("Tyrannidae") is None

    @pytest.mark.parametrize(
        "nicho, tipo",
        [
            ("Nectarivore", "nectarivoro"),
            ("Vertivore", "raptorial"),
            ("Scavenger", "carniceiro"),
            ("Granivore", "granivoro"),
            ("Frugivore", "frugivoro"),
            ("Invertivore", "insetivoro"),
            ("Omnivore", "generalista"),
            ("Herbivore aquatic", "filtrador"),
            ("Aquatic predator", "pescador"),
            ("Herbivore terrestrial", "granivoro"),
        ],
    )
    def test_dieta_da_especificacao(self, regras, nicho, tipo):
        assert regras.tipo_por_dieta("avonet.trophic_niche", nicho) == tipo

    def test_perfil(self, regras):
        perfil = regras.perfil("quebrador")
        assert perfil.curvatura == ["gancho"]
        assert perfil.espessura == ["muito_grosso"]


class TestValidacao:
    def test_familia_com_tipo_inexistente(self, tmp_path):
        conteudo = _yaml_real().replace("Psittacidae: quebrador", "Psittacidae: papagaio")
        assert "por_familia.Psittacidae: 'papagaio' não é valor de bico_tipo" in _erros(
            tmp_path, conteudo
        )

    def test_dieta_com_tipo_inexistente(self, tmp_path):
        conteudo = _yaml_real().replace("Granivore: granivoro", "Granivore: sementes")
        assert "por_dieta.avonet.trophic_niche.Granivore" in _erros(tmp_path, conteudo)

    def test_tipo_sem_perfil(self, tmp_path):
        linhas = _yaml_real().splitlines()
        i = linhas.index("  insetivoro:")
        del linhas[i : i + 2]
        assert "falta o perfil de 'insetivoro'" in _erros(tmp_path, "\n".join(linhas))

    def test_perfil_de_tipo_inexistente(self, tmp_path):
        conteudo = (
            _yaml_real()
            + "  martelo:\n    { comprimento: [curto], espessura: [fino], curvatura: [reto] }\n"
        )
        assert "perfil_visual.martelo: não é valor de bico_tipo" in _erros(tmp_path, conteudo)

    def test_dimensao_com_valor_inexistente(self, tmp_path):
        conteudo = _yaml_real().replace("espessura: [muito_grosso]", "espessura: [enorme]")
        assert "perfil_visual.quebrador.espessura: 'enorme'" in _erros(tmp_path, conteudo)


@pytest.mark.slow
def test_todo_nicho_trofico_do_avonet_esta_no_yaml(regras):
    avonet = pd.read_excel(
        get_settings().AVONET_XLSX, sheet_name="AVONET1_BirdLife", usecols=["Trophic.Niche"]
    )
    na_fonte = set(avonet["Trophic.Niche"].dropna().unique())
    no_yaml = set(regras.arquivo.por_dieta["avonet.trophic_niche"].valores)
    assert na_fonte <= no_yaml, f"faltam no YAML: {sorted(na_fonte - no_yaml)}"


class TestDietaBirdbase:
    @pytest.mark.parametrize(
        "dieta, tipo",
        [
            ("Invertebrate", "insetivoro"),
            ("Omnivore", "generalista"),
            ("Seed", "granivoro"),
            ("Vertebrate", "raptorial"),
            ("Fish", "pescador"),
            ("No Information", None),
        ],
    )
    def test_dieta_principal(self, regras, dieta, tipo):
        assert regras.tipo_por_dieta("birdbase.primary_diet", dieta) == tipo


@pytest.mark.slow
def test_toda_dieta_principal_do_birdbase_esta_no_yaml(regras):
    birdbase = pd.read_excel(
        get_settings().BIRDBASE_XLSX, sheet_name="Data", header=1, usecols=["Primary Diet"]
    )
    na_fonte = set(birdbase["Primary Diet"].dropna().unique())
    no_yaml = set(regras.arquivo.por_dieta["birdbase.primary_diet"].valores)
    assert na_fonte <= no_yaml, f"faltam no YAML: {sorted(na_fonte - no_yaml)}"


class TestMedidas:
    def test_valor_fora_das_dimensoes(self, tmp_path):
        yaml = _yaml_real().replace(
            "valores: [curto, medio, longo, muito_longo]", "valores: [curto, medio, longo, gigante]"
        )
        assert "gigante" in _erros(tmp_path, yaml)

    def test_cortes_fora_de_ordem(self, tmp_path):
        yaml = _yaml_real().replace("cortes: [5.5, 8.0, 12.0]", "cortes: [8.0, 5.5, 12.0]")
        assert "crescentes" in _erros(tmp_path, yaml)

    def test_equivalentes(self, regras):
        assert regras.equivalentes("comprimento", "muito_longo") == ["longo", "muito_longo"]
        assert regras.equivalentes("comprimento", "longo") == ["longo", "muito_longo"]
        assert regras.equivalentes("comprimento", "medio") == ["medio"]
        assert regras.equivalentes("espessura", "grosso") == ["grosso", "muito_grosso"]

    def test_equivalente_fora_dos_valores(self, tmp_path):
        yaml = _yaml_real().replace(
            "equivalentes: [[longo, muito_longo]]", "equivalentes: [[longo, gigante]]"
        )
        assert "equivalentes" in _erros(tmp_path, yaml)

    def test_valor_em_dois_grupos(self, tmp_path):
        yaml = _yaml_real().replace(
            "equivalentes: [[longo, muito_longo]]", "equivalentes: [[curto, medio], [medio, longo]]"
        )
        assert "dois grupos" in _erros(tmp_path, yaml)

    def test_falta_um_valor(self, tmp_path):
        yaml = _yaml_real().replace("cortes: [1.7, 2.3, 4.5]", "cortes: [1.7, 2.3]")
        assert "um valor a mais" in _erros(tmp_path, yaml)
