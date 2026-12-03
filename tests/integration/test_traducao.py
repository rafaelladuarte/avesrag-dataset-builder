"""Integração: `traduzir` com fornecedor falso em banco temporário (pytest -m integration)."""

import itertools
import json
import re

import pytest

from avesrag_builder.core.settings import get_settings
from avesrag_builder.db.collections import (
    LLM_BATCHES,
    LOTES_ABERTOS_DO_EXTRACT,
    RAW_WIKIPEDIA,
    WIKIPEDIA_TRADUCOES,
)
from avesrag_builder.ingest.wikipedia import cortar_secoes
from avesrag_builder.llm.base import Pedido, Resposta, SituacaoLote
from avesrag_builder.traducao import Tradutor, traducao_do_artigo

pytestmark = pytest.mark.integration

_IDS = itertools.count(1)
_TRECHO = re.compile(r'<trecho id="([^"]+)"[^>]*>\n(.*?)\n</trecho>', re.S)


def traduzir_entrada(pedido: Pedido) -> str:
    secoes = [
        {"id": i, "titulo_pt": None, "texto_pt": "PT " + texto}
        for i, texto in _TRECHO.findall(pedido.entrada)
    ]
    return json.dumps({"secoes": secoes})


class FornecedorFalso:
    nome = "falso"

    def __init__(self, conteudo=traduzir_entrada, pronto=True):
        self.conteudo = conteudo
        self.pronto = pronto
        self.lotes: dict[str, list[Pedido]] = {}
        self.sincronas: list[Pedido] = []

    def gerar(self, pedido):
        self.sincronas.append(pedido)
        return Resposta(id=pedido.id, conteudo=traduzir_entrada(pedido), tokens_entrada=10)

    def enviar_lote(self, pedidos):
        lote_id = f"lote_{next(_IDS)}"
        self.lotes[lote_id] = list(pedidos)
        return lote_id

    def situacao_lote(self, lote_id):
        return SituacaoLote("concluido" if self.pronto else "em_andamento")

    def resultados_lote(self, lote_id):
        return [
            Resposta(id=p.id, conteudo=self.conteudo(p), tokens_entrada=900, tokens_saida=1000)
            for p in self.lotes[lote_id]
        ]


def _artigo(titulo, texto):
    return {"titulo": titulo, "url": "u", "revid": 1, "secoes": cortar_secoes(texto)}


@pytest.fixture
def db(db_temporario, tmp_path, monkeypatch):
    monkeypatch.setenv("REPORTS_DIR", str(tmp_path))
    texto = "Intro.\n\n== Description ==\nBlack head.\n\n== References ==\nX (2006)."
    db_temporario[RAW_WIKIPEDIA].insert_many(
        [
            {
                "_id": "wikidata:Q1",
                "dados": {
                    "qid": "Q1",
                    "nomes": ["A a"],
                    "artigos": {"en": _artigo("Bird one", texto), "pt": None},
                },
            },
            {
                "_id": "wikidata:Q2",
                "dados": {
                    "qid": "Q2",
                    "nomes": ["B b"],
                    "artigos": {"en": _artigo("Bird two", texto), "pt": None},
                },
            },
            {
                "_id": "wikidata:Q3",
                "dados": {"qid": "Q3", "nomes": ["C c"], "artigos": {"en": None, "pt": None}},
            },  # sem artigo en: fora do escopo
        ]
    )
    db_temporario.species_registry.insert_many(
        [
            {"species_id": "sp_a", "nome_cientifico": "A a", "nome_comum": "ave-a", "chaves": {}},
            {"species_id": "sp_b", "nome_cientifico": "B b", "chaves": {}},
        ]
    )
    return db_temporario


def _executar(db, fornecedor, **opcoes):
    return Tradutor(db, fornecedor, get_settings(), dormir=lambda s: None).executar(**opcoes)


def test_lote_grava_e_segunda_execucao_nao_chama(db):
    f = FornecedorFalso()
    r = _executar(db, f)
    assert (r.artigos, r.partes, r.enviados, r.contagem["ok"]) == (2, 2, 2, 2)
    assert len(f.lotes) == 1 and not f.sincronas
    lote = db[LLM_BATCHES].find_one()
    assert lote["etapa"] == "traduzir" and lote["status"] == "coletado"
    doc = db[WIKIPEDIA_TRADUCOES].find_one({"_id": "wikidata:Q1:en:0"})
    assert [s["texto_pt"] for s in doc["secoes"]] == ["PT Intro.", "PT Black head."]
    assert traducao_do_artigo(db, "Q1") == doc["secoes"]
    assert doc["nome_pt"] == "ave-a"
    assert db[WIKIPEDIA_TRADUCOES].find_one({"qid": "Q2"})["nome_pt"] is None
    descricao = (r.relatorio.parent / "traducao_descricao.tsv").read_text("utf-8")
    assert "Black head.\tPT Black head." in descricao

    f2 = FornecedorFalso()
    r2 = _executar(db, f2)
    assert (r2.cache, r2.enviados) == (2, 0) and not f2.lotes and not f2.sincronas


def test_invalida_e_refeita_uma_vez_no_sincrono(db):
    f = FornecedorFalso(
        conteudo=lambda p: json.dumps({"secoes": [{"id": "9", "titulo_pt": None, "texto_pt": "x"}]})
    )
    r = _executar(db, f)
    assert r.retentativas == 2 and len(f.sincronas) == 2 and r.contagem["ok"] == 2


class FornecedorQueCorta(FornecedorFalso):
    """No lote e na nova tentativa, devolve só o primeiro trecho (o defeito de 02/12); com um
    trecho só no pedido, traduz direito."""

    def gerar(self, pedido):
        self.sincronas.append(pedido)
        return Resposta(id=pedido.id, conteudo=_so_o_primeiro(pedido), tokens_entrada=10)


def _so_o_primeiro(pedido):
    primeiro = json.loads(traduzir_entrada(pedido))["secoes"][:1]
    return json.dumps({"secoes": primeiro})


def test_parte_cortada_salva_por_trecho(db):
    f = FornecedorQueCorta(conteudo=_so_o_primeiro)
    r = _executar(db, f)
    # 2 partes: 1 nova tentativa cada + 1 pedido por trecho (2 trechos) cada
    assert r.contagem["ok"] == 2 and r.por_trecho == 2 and len(f.sincronas) == 6
    doc = db[WIKIPEDIA_TRADUCOES].find_one({"_id": "wikidata:Q1:en:0"})
    assert doc["metodo"] == "por_trecho" and doc["erro"] is None
    assert [s["texto_pt"] for s in doc["secoes"]] == ["PT Intro.", "PT Black head."]
    assert _executar(db, FornecedorFalso()).cache == 2  # o cache vale pela parte, não pelo trecho


def test_lote_aberto_e_retomado_sem_reenvio(db):
    f = FornecedorFalso(pronto=False)
    r = _executar(db, f, esperar=False)
    assert r.em_lote == 2 and r.contagem["pendente"] == 2
    assert db[LLM_BATCHES].count_documents(LOTES_ABERTOS_DO_EXTRACT) == 0  # o extract ignora
    assert traducao_do_artigo(db, "Q1") is None

    f.pronto = True
    r2 = _executar(db, f)
    assert len(f.lotes) == 1 and r2.lotes_coletados and r2.contagem["ok"] == 2


def test_so_os_itens_pedidos_e_sincrono(db):
    f = FornecedorFalso()
    r = _executar(db, f, sincrono=True, qids=["Q2", "Q3"])  # Q3 não tem artigo en
    assert r.artigos == 1 and [p.id.split(":")[0] for p in f.sincronas] == ["Q2"]
    assert not f.lotes
