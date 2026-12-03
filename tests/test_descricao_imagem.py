"""Descrição visual pela ilustração (b04): pedido com imagem, contrato e documento (sem rede)."""

import json
from datetime import UTC, datetime

import pytest

from avesrag_builder.core.settings import Settings
from avesrag_builder.core.vocabulario import vocabulario_padrao
from avesrag_builder.extract.imagem import (
    Especie,
    carregar_prompt_b04,
    documento,
    interpretar,
    montar_tarefa,
)
from avesrag_builder.llm.base import Pedido, Resposta
from avesrag_builder.llm.openai import corpo

URL = "https://raw.githubusercontent.com/x/y/abc/stickers/Pitangus_sulphuratus.webp"
FRASE = "Barriga amarela e dorso marrom, garganta branca, cabeça preta com sobrancelha branca."


@pytest.fixture(scope="module")
def voc():
    return vocabulario_padrao()


@pytest.fixture
def settings():
    return Settings(_env_file=None)


@pytest.fixture
def prompt(settings, voc):
    return carregar_prompt_b04(settings, voc)


def _especie(url=URL):
    return Especie(
        species_id="sp_pitangus_sulphuratus",
        nome="bem-te-vi",
        ilustracao={
            "url": url,
            "referencia": "foto",
            "credito": "Bird stickers",
            "licenca": "CC BY 4.0",
        },
    )


def _r(**campos):
    return Resposta(id="x", conteudo=json.dumps({"descricao": FRASE, **campos}))


class TestPedido:
    def test_prompt_do_repositorio(self, prompt):
        assert prompt.imagem and prompt.campos == [] and prompt.detalhe_imagem == "high"
        assert prompt.modelo == "gpt-6-luna" and prompt.vocabulario == []
        assert prompt.temperatura is None

    def test_sem_vocabulario_no_system_nem_no_schema(self, prompt, voc, settings):
        t = montar_tarefa(_especie(), prompt, voc, settings)
        assert "sobrancelha" not in t.pedido.system and "porte" in t.pedido.system
        assert t.pedido.schema["schema"]["required"] == ["descricao"]

    def test_tarefa_leva_a_imagem(self, prompt, voc, settings):
        t = montar_tarefa(_especie(), prompt, voc, settings)
        assert t.doc_id == "sp_pitangus_sulphuratus:b04_descricao_imagem:birdalbum"
        assert t.pedido.imagens == (URL,) and t.pedido.detalhe_imagem == "high"
        assert t.pedido.schema["name"] == "B04DescricaoImagem"
        assert t.pedido.id.startswith("sp_pitangus_sulphuratus:b04_descricao_imagem:")

    def test_hash_muda_com_a_imagem(self, prompt, voc, settings):
        h = montar_tarefa(_especie(), prompt, voc, settings).input_hash
        assert montar_tarefa(_especie(), prompt, voc, settings).input_hash == h
        assert montar_tarefa(_especie(URL + "?v=2"), prompt, voc, settings).input_hash != h
        alto = prompt.model_copy(update={"detalhe_imagem": "low"})
        assert montar_tarefa(_especie(), alto, voc, settings).input_hash != h

    def test_corpo_multimodal(self, prompt, voc, settings):
        body = corpo(montar_tarefa(_especie(), prompt, voc, settings).pedido)
        conteudo = body["messages"][1]["content"]
        assert conteudo[0]["type"] == "text"
        assert conteudo[1] == {"type": "image_url", "image_url": {"url": URL, "detail": "high"}}
        assert "temperature" not in body

    def test_corpo_sem_imagem_continua_texto_puro(self):
        p = Pedido(id="a", modelo="m", system="s", entrada="texto", schema={"name": "X"})
        assert corpo(p)["messages"][1] == {"role": "user", "content": "texto"}


class TestInterpretar:
    @pytest.fixture
    def tarefa(self, prompt, voc, settings):
        return montar_tarefa(_especie(), prompt, voc, settings)

    def test_valida(self, tarefa):
        conteudo = json.dumps({"descricao": f"  {FRASE} "})
        saida, erro = interpretar(tarefa, Resposta(id="x", conteudo=conteudo))
        assert erro is None and saida == {"descricao": FRASE}

    @pytest.mark.parametrize(
        "resposta, motivo",
        [
            (Resposta(id="x", erro="erro_api: HTTP 500"), "erro_api"),
            (Resposta(id="x", erro="recusa: não"), "erro_api"),
            (Resposta(id="x", conteudo="{nao e json"), "invalido"),
            (_r(descricao="curta"), "invalido"),
            (_r(descricao="x" * 501), "invalido"),
            (_r(descricao=FRASE + "\nOutra."), "invalido"),
            (_r(nome="a"), "invalido"),
            (_r(marcas=["capuz"]), "invalido"),
            (Resposta(id="x", conteudo=json.dumps({})), "invalido"),
        ],
    )
    def test_falhas(self, tarefa, resposta, motivo):
        saida, erro = interpretar(tarefa, resposta)
        assert saida is None and erro.startswith(motivo)

    def test_documento(self, tarefa):
        em = datetime(2026, 11, 29, tzinfo=UTC)
        d = documento(tarefa, {"descricao": FRASE}, None, (2900, 40), em)
        assert d["_id"] == tarefa.doc_id and d["status"] == "ok" and d["erro"] is None
        assert d["imagem"] == {
            "url": URL,
            "fonte": "birdalbum",
            "referencia": "foto",
            "credito": "Bird stickers",
            "licenca": "CC BY 4.0",
            "detalhe": "high",
        }
        assert d["descricao"] == FRASE and "marcas" not in d
        assert (d["versao"], d["modelo"], d["tokens_entrada"]) == ("1.3", "gpt-6-luna", 2900)
        falhou = documento(tarefa, None, "invalido: x", (0, 0), em)
        assert falhou["status"] == "erro" and falhou["descricao"] is None
