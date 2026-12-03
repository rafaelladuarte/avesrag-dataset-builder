"""Tradução dos artigos da Wikipedia (b05, `traduzir`): trechos, partes, pedido e conferência."""

import json
import re
from datetime import UTC, datetime

import pytest

from avesrag_builder.core.regras_wikipedia import regras_wikipedia_padrao
from avesrag_builder.core.settings import Settings
from avesrag_builder.core.vocabulario import vocabulario_padrao
from avesrag_builder.ingest.wikipedia import cortar_secoes
from avesrag_builder.llm.base import Resposta
from avesrag_builder.traducao import (
    POR_PARTE,
    POR_TRECHO,
    Artigo,
    Tradutor,
    Trecho,
    carregar_prompt_b05,
    conferir,
    dividir_partes,
    dividir_trechos,
    documento,
    formatar_artigo,
    interpretar,
    montar_tarefas,
    subtarefa,
)

DESCRICAO = (
    "The head is black with a strong white supercilium and a concealed yellow crown stripe. "
    "The upperparts are brown, and the wings and tail are brown with usually strong rufous "
    "fringes. The bill is short, thick, and black in color."
)
TEXTO = (
    "The great kiskadee (Pitangus sulphuratus) is a passerine bird.\n\n\n"
    f"== Description ==\n{DESCRICAO}\n\n\n"
    "== Behaviour and ecology ==\n\n"
    "=== Breeding ===\nBoth sexes build a domed nest.\n\n\n"
    "== In culture ==\nOnomatopoeic name.\n\n\n"
    "== Gallery ==\n\n\n\n"
    "== References ==\nBasto, Natalia (2006)."
)


@pytest.fixture(scope="module")
def regras():
    return regras_wikipedia_padrao()


@pytest.fixture(scope="module")
def voc():
    return vocabulario_padrao()


@pytest.fixture
def settings():
    return Settings(_env_file=None)


@pytest.fixture
def prompt(settings, voc):
    return carregar_prompt_b05(settings, voc)


def _artigo(regras, texto=TEXTO):
    return Artigo(
        qid="Q202804",
        titulo="Great kiskadee",
        url="https://en.wikipedia.org/wiki/Great_kiskadee",
        revid=1387535674,
        trechos=tuple(dividir_trechos(cortar_secoes(texto), regras)),
    )


def _resposta(tarefa, transformar=lambda texto: "PT " + texto, ids=None):
    secoes = [
        {"id": i, "titulo_pt": "Título" if tr.titulo else None, "texto_pt": transformar(tr.texto)}
        for i, tr in zip(ids or [tr.id for tr in tarefa.trechos], tarefa.trechos, strict=True)
    ]
    return Resposta(id="x", conteudo=json.dumps({"secoes": secoes}))


class TestTrechos:
    def test_so_as_secoes_com_texto_e_fora_de_nao_traduzir(self, regras):
        trechos = dividir_trechos(cortar_secoes(TEXTO), regras)
        assert [(t.id, t.grupo, t.titulo) for t in trechos] == [
            ("0", "introducao", None),
            ("1", "descricao", "Description"),
            ("3", "comportamento", "Breeding"),  # "Behaviour and ecology" vazia fica de fora
            ("4", "outros", "In culture"),  # não mapeada, mas traduzida (decisão de 30/11)
        ]
        assert trechos[1].texto == DESCRICAO

    def test_secao_longa_cortada_nos_paragrafos(self, regras):
        limite = regras.traducao.caracteres_por_parte
        paragrafo = "x" * (limite // 2 - 10)  # dois cabem numa parte, três não
        texto = "Intro.\n\n== Description ==\n" + "\n".join([paragrafo] * 3)
        trechos = dividir_trechos(cortar_secoes(texto), regras)
        assert [(t.id, t.titulo) for t in trechos] == [
            ("0", None),
            ("1.0", "Description"),
            ("1.1", None),
        ]
        assert all(len(t.texto) <= limite for t in trechos)

    def test_partes(self):
        trechos = [Trecho(str(i), i, "outros", None, "x" * n) for i, n in enumerate([5, 4, 3, 9])]
        assert [[t.id for t in p] for p in dividir_partes(trechos, 10)] == [
            ["0", "1"],
            ["2"],
            ["3"],
        ]

    def test_formatar_artigo_escapa_os_atributos(self):
        trechos = [
            Trecho("0", 0, "introducao", None, "Texto."),
            Trecho("1", 1, "outros", 'A "b"', "C"),
        ]
        entrada = formatar_artigo("Great & kiskadee", trechos)
        assert entrada.splitlines() == [
            '<artigo titulo="Great &amp; kiskadee">',
            '<trecho id="0">',
            "Texto.",
            "</trecho>",
            '<trecho id="1" titulo="A &quot;b&quot;">',
            "C",
            "</trecho>",
            "</artigo>",
        ]


def test_nome_pt_vai_no_artigo():
    trechos = [Trecho("0", 0, "introducao", None, "Texto.")]
    assert formatar_artigo("Great kiskadee", trechos, "bem-te-vi").splitlines()[0] == (
        '<artigo titulo="Great kiskadee" nome_pt="bem-te-vi">'
    )


class TestPedido:
    def test_prompt_do_repositorio(self, prompt):
        assert prompt.glossario and prompt.campos == ["artigo"] and prompt.modelo == "gpt-4o-mini"

    def test_tarefa(self, prompt, voc, regras, settings):
        [t] = montar_tarefas(_artigo(regras), prompt, voc, regras, settings)
        assert t.doc_id == "wikidata:Q202804:en:0" and (t.parte, t.partes) == (0, 1)
        assert "- rufous -> ferrugíneo" in t.pedido.system
        assert "{glossario}" not in t.pedido.system
        assert '<trecho id="1" titulo="Description">' in t.pedido.entrada
        assert "Basto" not in t.pedido.entrada  # References fica de fora
        assert t.pedido.schema["name"] == "B05Traducao"
        assert t.pedido.id.startswith("Q202804:en:0:")

    def test_hash_muda_com_o_texto_e_com_o_glossario(self, prompt, voc, regras, settings):
        h = montar_tarefas(_artigo(regras), prompt, voc, regras, settings)[0].input_hash
        mudado = _artigo(regras, TEXTO.replace("thick", "thin"))
        assert montar_tarefas(mudado, prompt, voc, regras, settings)[0].input_hash != h
        outro = regras.arquivo.model_copy(update={"glossario": regras.arquivo.glossario[:3]})
        from avesrag_builder.core.regras_wikipedia import RegrasWikipedia

        r2 = RegrasWikipedia(outro)
        assert montar_tarefas(_artigo(regras), prompt, voc, r2, settings)[0].input_hash != h

    def test_artigo_grande_em_varias_partes(self, prompt, voc, regras, settings):
        limite = regras.traducao.caracteres_por_parte
        secoes = "".join(f"== Sec{i} ==\n{'y' * (limite // 2)}\n\n" for i in range(4))
        artigo = _artigo(regras, "Intro.\n\n" + secoes)
        tarefas = montar_tarefas(artigo, prompt, voc, regras, settings)
        assert [t.parte for t in tarefas] == list(range(len(tarefas))) and len(tarefas) >= 2
        assert {t.partes for t in tarefas} == {len(tarefas)}
        assert len({t.pedido.id for t in tarefas}) == len(tarefas)


class TestInterpretar:
    @pytest.fixture
    def tarefa(self, prompt, voc, regras, settings):
        return montar_tarefas(_artigo(regras), prompt, voc, regras, settings)[0]

    def test_valida(self, tarefa, regras):
        secoes, erro = interpretar(tarefa, _resposta(tarefa), regras.traducao)
        assert erro is None
        assert [(s["id"], s["grupo"], s["titulo_original"]) for s in secoes] == [
            ("0", "introducao", None),
            ("1", "descricao", "Description"),
            ("3", "comportamento", "Breeding"),
            ("4", "outros", "In culture"),
        ]
        assert secoes[1]["texto_pt"] == "PT " + DESCRICAO and secoes[1]["titulo_pt"] == "Título"
        assert secoes[0]["titulo_pt"] is None

    @pytest.mark.parametrize(
        "resposta, motivo",
        [
            (lambda t: Resposta(id="x", erro="erro_api: HTTP 500"), "erro_api"),
            (lambda t: Resposta(id="x", conteudo="{nao"), "invalido: JSON"),
            (lambda t: Resposta(id="x", conteudo=json.dumps({"secoes": []})), "invalido"),
            (lambda t: _resposta(t, ids=["0", "2", "3", "4"]), "invalido: ids"),
            (lambda t: _resposta(t, transformar=lambda x: " "), "invalido: trecho 0: texto vazio"),
            # a descrição (≥ 200 caracteres) resumida demais ou inventada
            (lambda t: _resposta(t, transformar=lambda x: x[: len(x) // 3]), "invalido: trecho 1"),
            (lambda t: _resposta(t, transformar=lambda x: x * 3), "invalido: trecho 1"),
        ],
    )
    def test_falhas(self, tarefa, regras, resposta, motivo):
        secoes, erro = interpretar(tarefa, resposta(tarefa), regras.traducao)
        assert secoes is None and erro.startswith(motivo)

    def test_trecho_curto_nao_confere_tamanho(self, tarefa, regras):
        """Só a descrição passa de 200 caracteres; os outros podem mudar de tamanho à vontade."""
        resposta = _resposta(tarefa, transformar=lambda x: x if len(x) > 200 else x * 5)
        assert conferir(tarefa, json.loads(resposta.conteudo)["secoes"], regras.traducao) is None

    def test_documento(self, tarefa, regras):
        secoes, _ = interpretar(tarefa, _resposta(tarefa), regras.traducao)
        em = datetime(2026, 11, 30, tzinfo=UTC)
        d = documento(tarefa, secoes, None, (900, 1000), em)
        assert d["_id"] == "wikidata:Q202804:en:0" and d["status"] == "ok"
        assert (d["qid"], d["revid"], d["parte"], d["partes"]) == ("Q202804", 1387535674, 0, 1)
        assert d["trechos"] == ["0", "1", "3", "4"] and d["secoes"] == secoes
        assert (d["prompt"], d["versao"], d["modelo"]) == ("b05_traducao", "1.1", "gpt-4o-mini")
        assert d["metodo"] == POR_PARTE
        falhou = documento(tarefa, None, "invalido: x", (0, 0), em)
        assert falhou["status"] == "erro" and falhou["secoes"] is None


class FornecedorQueCorta:
    """Traduz ("PT " + texto) os trechos do pedido, mas devolve só os `corte` primeiros quando
    o pedido tem mais de um trecho: o defeito do gpt-4o-mini nas 6 partes de 02/12."""

    nome = "falso"

    def __init__(self, corte=1, falha_no_trecho=None):
        self.corte = corte
        self.falha_no_trecho = falha_no_trecho
        self.pedidos = []

    def gerar(self, pedido):
        self.pedidos.append(pedido)
        achados = re.findall(r'<trecho id="([^"]+)"[^>]*>\n(.*?)\n</trecho>', pedido.entrada, re.S)
        if len(achados) > 1:
            achados = achados[: self.corte]
        secoes = [
            {"id": i, "titulo_pt": None, "texto_pt": "" if i == self.falha_no_trecho else "PT " + t}
            for i, t in achados
        ]
        return Resposta(id=pedido.id, conteudo=json.dumps({"secoes": secoes}), tokens_entrada=10)


class TestPorTrecho:
    @pytest.fixture
    def tarefa(self, prompt, voc, regras, settings):
        return montar_tarefas(_artigo(regras), prompt, voc, regras, settings)[0]

    def test_subtarefa_tem_um_trecho_e_o_mesmo_system(self, tarefa):
        sub = subtarefa(tarefa, tarefa.trechos[1])
        assert sub.trechos == (tarefa.trechos[1],) and sub.doc_id == tarefa.doc_id
        assert sub.pedido.system == tarefa.pedido.system
        assert sub.pedido.schema == tarefa.pedido.schema
        assert sub.pedido.entrada.count("<trecho ") == 1 and sub.input_hash != tarefa.input_hash
        assert sub.pedido.id != tarefa.pedido.id

    def test_parte_cortada_salva_por_trecho(self, tarefa, settings, voc, regras):
        falso = FornecedorQueCorta()
        tradutor = Tradutor(None, falso, settings, voc, regras)
        corte = falso.gerar(tarefa.pedido)
        assert interpretar(tarefa, corte, regras.traducao)[0] is None
        secoes, erro, tokens = tradutor._por_trecho(tarefa)
        assert erro is None and [s["id"] for s in secoes] == [tr.id for tr in tarefa.trechos]
        assert all(
            s["texto_pt"] == "PT " + tr.texto for s, tr in zip(secoes, tarefa.trechos, strict=True)
        )
        assert tokens[0] == 10 * len(tarefa.trechos) and tradutor.resultado.por_trecho == 1

    def test_um_trecho_ruim_derruba_a_parte(self, tarefa, settings, voc, regras):
        ruim = tarefa.trechos[2].id
        tradutor = Tradutor(None, FornecedorQueCorta(falha_no_trecho=ruim), settings, voc, regras)
        secoes, erro, _ = tradutor._por_trecho(tarefa)
        assert secoes is None and erro.startswith("por trecho, invalido") and ruim in erro
        assert tradutor.resultado.por_trecho == 0

    def test_documento_registra_o_metodo(self, tarefa, regras):
        em = datetime(2026, 12, 2, tzinfo=UTC)
        d = documento(tarefa, [], None, (0, 0), em, POR_TRECHO)
        assert d["metodo"] == POR_TRECHO and d["input_hash"] == tarefa.input_hash
