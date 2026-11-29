"""Integração: `descrever-imagem` com fornecedor falso em banco temporário (pytest -m integration).

Cobre o lote (enviado, gravado em `llm_batches` com a etapa e coletado), a segunda
execução sem chamadas, a retomada de um lote aberto, o síncrono e o `extract` que
ignora os lotes desta etapa.
"""

import itertools
import json

import pytest

from avesrag_builder.core.settings import get_settings
from avesrag_builder.db.collections import (
    LLM_BATCHES,
    LOTES_ABERTOS_DO_EXTRACT,
    SPECIES,
    SPECIES_IMAGE_DESCRIPTIONS,
)
from avesrag_builder.extract.imagem import Descritor
from avesrag_builder.llm.base import Pedido, Resposta, SituacaoLote

pytestmark = pytest.mark.integration

FRASE = "Barriga amarela e dorso preto, garganta branca e máscara branca."
_IDS = itertools.count(1)


class FornecedorFalso:
    nome = "falso"

    def __init__(self, conteudo=None, pronto=True):
        self.conteudo = conteudo or (lambda p: json.dumps({"descricao": FRASE}))
        self.pronto = pronto
        self.lotes: dict[str, list[Pedido]] = {}
        self.sincronas: list[Pedido] = []

    def gerar(self, pedido):
        self.sincronas.append(pedido)
        return Resposta(
            id=pedido.id,
            conteudo=json.dumps({"descricao": FRASE}),
            tokens_entrada=10,
        )

    def enviar_lote(self, pedidos):
        lote_id = f"lote_{next(_IDS)}"
        self.lotes[lote_id] = list(pedidos)
        return lote_id

    def situacao_lote(self, lote_id):
        return SituacaoLote("concluido" if self.pronto else "em_andamento")

    def resultados_lote(self, lote_id):
        return [
            Resposta(id=p.id, conteudo=self.conteudo(p), tokens_entrada=2900, tokens_saida=30)
            for p in self.lotes[lote_id]
        ]


@pytest.fixture
def db(db_temporario, tmp_path, monkeypatch):
    monkeypatch.setenv("REPORTS_DIR", str(tmp_path))
    for i, sid in enumerate(["sp_a", "sp_b", "sp_c"]):
        doc = {"species_id": sid, "nomes": {"pt": [f"ave {i}"]}, "midia": {}}
        if sid != "sp_c":  # sem ilustração: fica fora do escopo
            doc["midia"]["ilustracao"] = {"url": f"https://x/{sid}.webp", "referencia": "foto"}
        db_temporario[SPECIES].insert_one(doc)
    return db_temporario


def _executar(db, fornecedor, **opcoes):
    return Descritor(db, fornecedor, get_settings(), dormir=lambda s: None).executar(**opcoes)


def test_lote_grava_e_segunda_execucao_nao_chama(db):
    f = FornecedorFalso()
    r = _executar(db, f)
    assert (r.especies, r.enviados, r.contagem["ok"]) == (2, 2, 2)
    assert len(f.lotes) == 1 and not f.sincronas
    lote = db[LLM_BATCHES].find_one()
    assert lote["etapa"] == "descrever-imagem" and lote["status"] == "coletado"
    doc = db[SPECIES_IMAGE_DESCRIPTIONS].find_one({"species_id": "sp_a"})
    assert doc["descricao"] == FRASE
    assert doc["imagem"]["referencia"] == "foto"
    assert r.relatorio.read_text(encoding="utf-8").count("\n") == 3

    f2 = FornecedorFalso()
    r2 = _executar(db, f2)
    assert (r2.cache, r2.enviados) == (2, 0) and not f2.lotes and not f2.sincronas


def test_invalida_e_refeita_uma_vez_no_sincrono(db):
    f = FornecedorFalso(conteudo=lambda p: json.dumps({"descricao": "curta"}))
    r = _executar(db, f)
    assert r.retentativas == 2 and len(f.sincronas) == 2 and r.contagem["ok"] == 2


def test_lote_aberto_e_retomado_sem_reenvio(db):
    f = FornecedorFalso(pronto=False)
    r = _executar(db, f, esperar=False)
    assert r.em_lote == 2 and r.contagem["pendente"] == 2
    assert db[LLM_BATCHES].count_documents(LOTES_ABERTOS_DO_EXTRACT) == 0  # o extract ignora

    f.pronto = True
    r2 = _executar(db, f)
    assert len(f.lotes) == 1 and r2.lotes_coletados and r2.contagem["ok"] == 2


def test_so_as_especies_pedidas(db):
    f = FornecedorFalso()
    r = _executar(db, f, sincrono=True, especies=["sp_b", "sp_c"])  # sp_c não tem ilustração
    assert r.especies == 1 and [p.id.split(":")[0] for p in f.sincronas] == ["sp_b"]


def test_sincrono(db):
    f = FornecedorFalso()
    r = _executar(db, f, sincrono=True, limite=1)
    assert len(f.sincronas) == 1 and not f.lotes and r.contagem["ok"] == 1
