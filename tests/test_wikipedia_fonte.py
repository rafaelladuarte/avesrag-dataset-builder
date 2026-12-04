"""A Wikipedia como segunda fonte do b01 (plano_ciclo3b.md §3.2): prompt, tarefas e fusão."""

import pytest

from avesrag_builder.core.models import Extraction, id_extracao, rotulo_extracao
from avesrag_builder.core.regras_fusao import regras_fusao_padrao
from avesrag_builder.core.settings import get_settings
from avesrag_builder.core.vocabulario import regras_bico_padrao, vocabulario_padrao
from avesrag_builder.extract.contratos import SCHEMAS
from avesrag_builder.extract.fontes import texto_do_artigo
from avesrag_builder.extract.pipeline import montar_tarefa
from avesrag_builder.fuse import regras as r
from avesrag_builder.fuse.species import montar
from avesrag_builder.llm.prompts import PromptInvalido, carregar_prompt, carregar_prompts
from tests.test_fuse_regras import b01, bem_te_vi, extracao, item

WP = "b01_aparencia@wikipedia_en"


@pytest.fixture(scope="module")
def vocab():
    return vocabulario_padrao()


@pytest.fixture(scope="module")
def regras():
    return regras_fusao_padrao()


@pytest.fixture(scope="module")
def prompt_b01(vocab):
    pasta = get_settings().CONFIG_DIR / "prompts"
    return carregar_prompts(pasta, vocab, SCHEMAS)[0]


def par(parte, cor):
    return {"parte": parte, "cor": cor, "evidencia": f"{parte} {cor}"}


def com_fontes(wikiaves=None, wikipedia=None):
    extracoes = {}
    if wikiaves is not None:
        extracoes[r.B01] = extracao(r.B01, b01(**wikiaves), versao="3.0")
    if wikipedia is not None:
        extracoes[WP] = extracao(r.B01, b01(**wikipedia), versao="3.0")
    return bem_te_vi(extracoes=extracoes)


def campos_do_wikiaves(d, vocab, regras):
    desc = r.Descartes()
    pp = r.cores_por_parte(d, vocab, desc)
    comp = r.comprimento_cm(d, regras, desc)
    return {
        "comprimento_cm": comp,
        "tamanho": r.tamanho(d, comp, regras, vocab),
        "cores": r.cores(d, pp, vocab, desc),
        "cores_por_parte": pp,
        "marcas": r.lista_llm(d, r.B01, "marcas", vocab, desc),
        "cauda": r.lista_llm(d, r.B01, "cauda", vocab, desc),
        "femea": r.femea(d, vocab, desc),
    }


def completar(d, vocab, regras):
    return r.completar_com_wikipedia(
        d, campos_do_wikiaves(d, vocab, regras), regras, vocab, r.Descartes()
    )


class TestIds:
    def test_wikiaves_mantem_o_id_de_sempre(self):
        assert id_extracao("sp_a_b", "b01_aparencia") == "sp_a_b:b01_aparencia"
        assert rotulo_extracao("b01_aparencia") == "b01_aparencia"

    def test_outra_fonte_leva_a_fonte_no_id(self):
        assert id_extracao("sp_a_b", "b01_aparencia", "wikipedia_en") == (
            "sp_a_b:b01_aparencia:wikipedia_en"
        )
        assert rotulo_extracao("b01_aparencia", "wikipedia_en") == WP

    def test_modelo_confere_o_id(self):
        base = {
            "species_id": "sp_a_b",
            "prompt": "b01_aparencia",
            "versao": "3.0",
            "modelo": "m",
            "input_hash": "h",
            "saida": {},
            "validacao": {"ok": True},
            "criado_em": "2026-12-04T00:00:00Z",
        }
        e = Extraction.model_validate(
            {**base, "_id": "sp_a_b:b01_aparencia:wikipedia_en", "fonte": "wikipedia_en"}
        )
        assert e.rotulo == WP
        with pytest.raises(ValueError):
            Extraction.model_validate(
                {**base, "_id": "sp_a_b:b01_aparencia", "fonte": "wikipedia_en"}
            )


class TestPrompt:
    def test_troca_so_a_fonte(self, prompt_b01, vocab):
        wa = prompt_b01.render_system(vocab)
        wp = prompt_b01.render_system(vocab, fonte="wikipedia_en")
        assert "enciclopédia WikiAves" in wa and "WikiAves" not in wp
        assert "um texto em inglês da Wikipedia" in wp
        assert wa.split("O resultado", 1)[1] == wp.split("O resultado", 1)[1]

    def test_wikiaves_igual_sem_fonte(self, prompt_b01, vocab):
        assert prompt_b01.render_system(vocab) == prompt_b01.render_system(vocab, fonte="wikiaves")

    def test_descricao_tem_de_estar_no_system(self, tmp_path, vocab):
        yaml = (
            "id: x\nversao: '1'\nschema: B02Comportamento\nvocabulario: []\n"
            "campos: [caracteristicas]\ndescricao_fonte: um texto do WikiAves\n"
            "fontes: {wikipedia_en: um texto da Wikipedia}\n"
            "system: outro texto\nentrada: '{caracteristicas}'\n"
        )
        (tmp_path / "x.yaml").write_text(yaml, encoding="utf-8")
        with pytest.raises(PromptInvalido, match="descricao_fonte"):
            carregar_prompt(tmp_path / "x.yaml", vocab, SCHEMAS)

    def test_tarefa_da_wikipedia(self, prompt_b01, vocab):
        s = get_settings()
        wa = montar_tarefa("sp_a_b", {"caracteristicas": "texto"}, prompt_b01, vocab, s)
        wp = montar_tarefa(
            "sp_a_b", {"caracteristicas": "texto"}, prompt_b01, vocab, s, "wikipedia_en"
        )
        assert wp.extraction_id == "sp_a_b:b01_aparencia:wikipedia_en"
        assert wp.pedido.id.startswith("sp_a_b:b01_aparencia@wikipedia_en:")
        assert wa.input_hash != wp.input_hash
        assert wa.pedido.entrada == wp.pedido.entrada

    def test_texto_do_artigo_so_introducao_e_descricao(self):
        from avesrag_builder.core.regras_wikipedia import regras_wikipedia_padrao

        secoes = [
            {"ordem": 0, "titulo": None, "nivel": 0, "texto": "Intro."},
            {"ordem": 1, "titulo": "Description", "nivel": 2, "texto": "Black and white."},
            {"ordem": 2, "titulo": "Behaviour", "nivel": 2, "texto": "Sings."},
        ]
        texto = texto_do_artigo({"secoes": secoes}, regras_wikipedia_padrao())
        assert texto == "Intro.\n\nDescription\nBlack and white."


class TestCompletar:
    def test_sem_extracao_da_wikipedia_nada_muda(self, vocab, regras):
        d = com_fontes(wikiaves={"cores": [item("preto")]})
        campos = campos_do_wikiaves(d, vocab, regras)
        saida, notas = r.completar_com_wikipedia(d, campos, regras, vocab, r.Descartes())
        assert saida == campos and notas == []

    def test_lista_preenchida_nao_recebe_nada(self, vocab, regras):
        d = com_fontes(
            wikiaves={"cores": [item("preto"), item("amarelo")]},
            wikipedia={"cores": [item("amarelo"), item("vermelho")]},
        )
        saida, notas = completar(d, vocab, regras)
        assert saida["cores"].valor == ["preto", "amarelo"]
        assert saida["cores"].prov.fonte == "wikiaves"
        assert r.NotaWikipedia("cores", r.CONFIRMOU, ("amarelo",)) in notas
        assert r.NotaWikipedia("cores", r.FICOU_FORA, ("vermelho",)) in notas

    def test_campo_vazio_vem_da_wikipedia(self, vocab, regras):
        d = com_fontes(
            wikiaves={"cores": [item("preto")]},
            wikipedia={"cauda": [item("bifurcada")], "marcas": [item("coleira")]},
        )
        saida, notas = completar(d, vocab, regras)
        assert saida["cauda"].valor == ["bifurcada"]
        assert saida["cauda"].prov.fonte == "wikipedia"
        assert saida["marcas"].valor == ["coleira"]
        assert r.NotaWikipedia("cauda", r.COMPLETOU, ("bifurcada",)) in notas

    def test_parte_sem_cor_so_com_cor_da_ficha(self, vocab, regras):
        d = com_fontes(
            wikiaves={
                "cores": [item("preto"), item("branco")],
                "cores_por_parte": [par("cabeca", "preto")],
            },
            wikipedia={
                "cores_por_parte": [
                    par("cabeca", "cinza"),  # a cabeça já tem cor: fica de fora
                    par("barriga", "branco"),  # parte nova, cor da ficha: entra
                    par("olho", "vermelho"),  # cor nova: fica de fora
                ]
            },
        )
        saida, notas = completar(d, vocab, regras)
        assert saida["cores_por_parte"].valor == [
            {"parte": "cabeca", "cor": "preto"},
            {"parte": "barriga", "cor": "branco"},
        ]
        assert saida["cores_por_parte"].prov.fonte == "wikiaves+wikipedia"
        assert saida["cores"].valor == ["preto", "branco"]  # nenhuma cor nova
        assert r.NotaWikipedia("cores_por_parte", r.COMPLETOU, ("barriga:branco",)) in notas
        fora = [n for n in notas if n.acao == r.FICOU_FORA and n.campo == "cores_por_parte"]
        assert fora == [
            r.NotaWikipedia("cores_por_parte", r.FICOU_FORA, ("cabeca:cinza", "olho:vermelho"))
        ]

    def test_sem_cores_no_wikiaves_vem_tudo(self, vocab, regras):
        # fim-fim: o WikiAves só descreveu a fêmea
        d = com_fontes(
            wikiaves={"femea_cores": [item("verde")]},
            wikipedia={"cores": [item("amarelo")], "cores_por_parte": [par("garganta", "preto")]},
        )
        saida, _ = completar(d, vocab, regras)
        assert saida["cores"].valor == ["preto", "amarelo"]
        assert saida["cores_por_parte"].valor == [{"parte": "garganta", "cor": "preto"}]
        assert saida["femea"].prov.fonte == "wikiaves"  # a fêmea do WikiAves fica

    def test_femea_so_quando_o_wikiaves_nao_tem(self, vocab, regras):
        wp = {"cores": [item("azul")], "femea_cores": [item("verde")]}
        d = com_fontes(wikiaves={"cores": [item("azul")]}, wikipedia=wp)
        saida, _ = completar(d, vocab, regras)
        assert saida["femea"].valor == {"cores": ["verde"]}
        assert saida["femea"].prov.fonte == "wikipedia"
        d = com_fontes(
            wikiaves={"cores": [item("azul")], "femea_cores": [item("marrom")]}, wikipedia=wp
        )
        saida, notas = completar(d, vocab, regras)
        assert saida["femea"].valor == {"cores": ["marrom"]}
        assert any(n.campo == "femea" and n.acao == r.FICOU_FORA for n in notas)

    def test_comprimento_e_tamanho(self, vocab, regras):
        d = com_fontes(
            wikiaves={"cores": [item("preto")]},
            wikipedia={"comprimento_cm": {"min": 28, "max": 41, "evidencia": "28 to 41 cm"}},
        )
        saida, _ = completar(d, vocab, regras)
        assert saida["comprimento_cm"].valor == 34.5
        assert saida["tamanho"].valor == ["medio"]
        assert saida["tamanho"].prov.fonte == "wikipedia"

    def test_evidencia_nao_encontrada_descarta(self, vocab, regras):
        d = com_fontes(
            wikiaves={"cores": [item("preto")]}, wikipedia={"cauda": [item("bifurcada")]}
        )
        d.extracoes[WP]["validacao"]["evidencias_nao_encontradas"] = ["texto com bifurcada"]
        desc = r.Descartes()
        saida, _ = r.completar_com_wikipedia(
            d, campos_do_wikiaves(d, vocab, regras), regras, vocab, desc
        )
        assert saida["cauda"] is None
        assert desc.por_prompt == {WP: 1}

    def test_curadoria_vence_a_wikipedia(self, vocab, regras):
        d = com_fontes(
            wikiaves={"cores": [item("preto")]}, wikipedia={"cauda": [item("bifurcada")]}
        )
        d.overrides = {"atributos.cauda": {"valor": ["curta"], "por": "x", "em": "2026-12-04"}}
        ficha = montar(d, vocab, regras_bico_padrao(), regras)
        doc = ficha.species.to_mongo()
        assert doc["atributos"]["cauda"] == ["curta"]
        assert doc["_prov"]["atributos.cauda"]["fonte"] == "manual"
        assert r.NotaWikipedia("cauda", r.COMPLETOU, ("bifurcada",)) in ficha.wikipedia
