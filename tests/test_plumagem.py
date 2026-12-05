"""Plumagem por sexo (B19, plano_ciclo3b.md §3.1 e §3.3): fusão, curadoria, validação e filtros."""

import pytest

from avesrag_builder.core.regras_fusao import regras_fusao_padrao
from avesrag_builder.core.vocabulario import regras_bico_padrao, vocabulario_padrao
from avesrag_builder.docs.montar import CHAVES_FILTRO, filtros
from avesrag_builder.fuse import regras as r
from avesrag_builder.fuse.species import correcoes_de_cor_a_rever, montar
from avesrag_builder.validate import regras as v
from avesrag_builder.validate.regras import campos_preenchidos
from tests.test_fuse_regras import b01, bem_te_vi, extracao, item


@pytest.fixture(scope="module")
def vocab():
    return vocabulario_padrao()


@pytest.fixture(scope="module")
def bico():
    return regras_bico_padrao()


@pytest.fixture(scope="module")
def regras():
    return regras_fusao_padrao()


def tiziu(**femea):
    """Macho preto; fêmea marrom com a barriga clara e listrada (saída do b01 3.0)."""
    saida = b01(
        comprimento_cm={"min": 10, "max": 11, "evidencia": "mede 11 cm"},
        cores=[item("preto")],
        cores_por_parte=[{"parte": "cabeca", "cor": "preto", "evidencia": "macho preto"}],
        marcas=None,
        femea_cores=[item("marrom")],
        femea_cores_por_parte=[
            {"parte": "barriga", "cor": "bege", "evidencia": "fêmea de barriga clara"}
        ],
        femea_marcas=[item("listrado")],
    )
    saida.update(femea)
    return bem_te_vi(extracoes={r.B01: extracao(r.B01, saida, versao="3.0")})


class TestFusao:
    def test_femea_separada_da_referencia(self, vocab):
        campo = r.femea(tiziu(), vocab, r.Descartes())
        assert campo.valor == {
            "cores": ["marrom", "bege"],  # toda cor dos pares entra em cores
            "cores_por_parte": [{"parte": "barriga", "cor": "bege"}],
            "marcas": ["listrado"],
        }
        assert campo.prov.ref == "b01_aparencia@3.0"
        referencia = r.cores(tiziu(), None, vocab, r.Descartes())
        assert referencia.valor == ["preto"]  # o marrom da fêmea não vai para a referência

    def test_sem_femea_no_texto(self, vocab):
        d = tiziu(femea_cores=None, femea_cores_por_parte=None, femea_marcas=None)
        assert r.femea(d, vocab, r.Descartes()) is None

    def test_extracao_antiga_sem_os_campos(self, vocab):
        assert r.femea(bem_te_vi(), vocab, r.Descartes()) is None  # b01 2.0

    def test_evidencia_nao_encontrada_cai_tambem_na_femea(self, vocab):
        d = tiziu(femea_cores_por_parte=None, femea_marcas=None)
        d.extracoes[r.B01]["validacao"]["evidencias_nao_encontradas"] = ["texto com marrom"]
        descartes = r.Descartes()
        assert r.femea(d, vocab, descartes) is None
        assert descartes.total == 1

    def test_montar_grava_a_femea_com_prov(self, vocab, bico, regras):
        doc = montar(tiziu(), vocab, bico, regras).species.to_mongo()
        assert doc["atributos"]["cores"] == ["preto"]
        assert doc["atributos"]["femea"]["marcas"] == ["listrado"]
        assert doc["_prov"]["atributos.femea"]["ref"] == "b01_aparencia@3.0"
        assert set(doc["_prov"]) == campos_preenchidos(doc)


class TestCuradoria:
    def _correcao(self, valor):
        return {"valor": valor, "convite": "c", "em": "2026-11-28T00:00:00"}

    def test_cor_so_da_femea_fica_e_entra_na_lista(self):
        atributos = {"cores": ["preto"], "femea": {"cores": ["marrom"]}}
        correcoes = {"atributos.cores": self._correcao(["preto", "marrom"])}
        assert correcoes_de_cor_a_rever(atributos, correcoes) == [("atributos.cores", ["marrom"])]
        assert correcoes["atributos.cores"]["valor"] == ["preto", "marrom"]  # não muda

    def test_par_so_da_femea_entra_na_lista(self):
        atributos = {
            "cores_por_parte": [{"parte": "cabeca", "cor": "preto"}],
            "femea": {"cores_por_parte": [{"parte": "barriga", "cor": "bege"}]},
        }
        valor = [{"parte": "cabeca", "cor": "preto"}, {"parte": "barriga", "cor": "bege"}]
        correcoes = {"atributos.cores_por_parte": self._correcao(valor)}
        rever = correcoes_de_cor_a_rever(atributos, correcoes)
        assert rever == [("atributos.cores_por_parte", ["barriga:bege"])]

    def test_referencia_vazia_na_extracao(self):
        # fim-fim (04/12): a extração descreveu só a fêmea; a correção do macho fica
        atributos = {"femea": {"cores": ["verde", "amarelo"]}}
        correcoes = {"atributos.cores": self._correcao(["preto", "amarelo"])}
        assert correcoes_de_cor_a_rever(atributos, correcoes) == [("atributos.cores", ["amarelo"])]

    def test_sem_femea_nada_a_rever(self):
        correcoes = {"atributos.cores": self._correcao(["preto", "marrom"])}
        assert correcoes_de_cor_a_rever({"cores": ["preto"]}, correcoes) == []

    def test_cor_que_a_referencia_tambem_tem_nao_entra(self):
        atributos = {"cores": ["preto", "marrom"], "femea": {"cores": ["marrom"]}}
        correcoes = {"atributos.cores": self._correcao(["preto", "marrom"])}
        assert correcoes_de_cor_a_rever(atributos, correcoes) == []

    def test_montar_aplica_inteira_e_lista(self, vocab, bico, regras):
        d = tiziu()
        d.overrides = {"atributos.cores": self._correcao(["preto", "marrom"])}
        ficha = montar(d, vocab, bico, regras)
        assert ficha.species.to_mongo()["atributos"]["cores"] == ["preto", "marrom"]
        assert ficha.curadoria_rever == [("atributos.cores", ["marrom"])]


class TestValidacao:
    def test_femea_passa_pelo_vocabulario(self, vocab, bico, regras):
        doc = montar(tiziu(), vocab, bico, regras).species.to_mongo()
        assert v._categoricos(doc, vocab) == []
        doc["atributos"]["femea"]["cores"] = ["dourado"]
        doc["atributos"]["femea"]["cores_por_parte"] = [{"parte": "rabo", "cor": "bege"}]
        assert v._categoricos(doc, vocab) == [
            "atributos.femea.cores: 'dourado' não está no vocabulário",
            "atributos.femea.cores_por_parte: parte 'rabo' fora do vocabulário",
        ]


class TestFiltros:
    def test_femea_nao_e_chave_de_filtro(self):
        assert "femea" not in CHAVES_FILTRO

    def test_cores_e_marcas_sao_a_uniao_das_plumagens(self):
        ficha = {
            "atributos": {
                "cores": ["preto"],
                "marcas": ["mascara"],
                "femea": {"cores": ["marrom", "preto"], "marcas": ["listrado"]},
            }
        }
        f = filtros(ficha)
        assert f["cores"] == ["preto", "marrom"]
        assert f["marcas"] == ["mascara", "listrado"]
        assert "femea" not in f

    def test_so_a_femea_tem_marca(self):
        f = filtros({"atributos": {"cores": ["preto"], "femea": {"marcas": ["listrado"]}}})
        assert f == {"cores": ["preto"], "marcas": ["listrado"]}


def test_relatorio_da_curadoria_mantem_a_decisao_da_linha_igual(tmp_path):
    from types import SimpleNamespace

    from avesrag_builder.fuse.species import _relatorio_curadoria

    arquivo = tmp_path / "fuse_curadoria_rever.tsv"
    arquivo.write_text(
        "species_id\tcaminho\tso_da_femea_na_extracao\trevisado\tobservacao\n"
        "sp_a\tatributos.cores\tmarrom\tmanter\tconferido\n"
        "sp_b\tatributos.cores\tbege\ttirar\t\n",
        encoding="utf-8",
    )

    def ficha(sid, cores):
        return SimpleNamespace(
            species=SimpleNamespace(species_id=sid), curadoria_rever=[("atributos.cores", cores)]
        )

    assert _relatorio_curadoria(arquivo, [ficha("sp_a", ["marrom"]), ficha("sp_b", ["preto"])]) == 2
    linhas = arquivo.read_text(encoding="utf-8").splitlines()
    assert linhas[1] == "sp_a\tatributos.cores\tmarrom\tmanter\tconferido"
    assert linhas[2] == "sp_b\tatributos.cores\tpreto\t\t"
