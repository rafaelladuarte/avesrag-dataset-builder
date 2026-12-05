import uuid

import pytest
from pymongo.errors import PyMongoError

from avesrag_builder.db import connection


@pytest.fixture
def db_temporario():
    """Banco descartável no MongoDB de MONGODB_URI; pula se o servidor não responder."""
    connection.close()
    try:
        client = connection.get_client()
        client.admin.command("ping")
    except PyMongoError as e:
        pytest.skip(f"MongoDB indisponível em MONGODB_URI: {e}")
    nome = f"avesrag_teste_{uuid.uuid4().hex[:8]}"
    yield client[nome]
    client.drop_database(nome)
    connection.close()


def escrever_escopo(pasta, *geocodigos: str):
    """Um `escopo.yaml` com os municípios dados (o `ESCOPO_YAML` dos settings de teste)."""
    linhas = ['versao: "teste"', "nome: Teste", "uf: MG", "municipios:"]
    linhas += [f'  - {{geocodigo: "{g}", nome: M{g}, microrregiao: Teste}}' for g in geocodigos]
    caminho = pasta / "escopo.yaml"
    caminho.write_text("\n".join(linhas) + "\n", encoding="utf-8")
    return caminho
