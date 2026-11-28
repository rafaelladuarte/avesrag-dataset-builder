"""`publicar` contra o MongoDB local, num banco descartável como destino (precisa do Mongo de pé
e da base montada)."""

import pytest

from avesrag_builder.db import connection
from avesrag_builder.db.collections import SPECIES, SPECIES_RETRIEVAL_DOCS
from avesrag_builder.db.publicar import publicar

pytestmark = pytest.mark.integration


def test_publicar_copia_cria_indices_e_e_idempotente(db_temporario):
    origem = connection.get_client()[connection.get_settings().MONGODB_DATABASE]
    if origem[SPECIES_RETRIEVAL_DOCS].count_documents({}) == 0:
        pytest.skip("a base local está vazia")
    db_temporario["species"].insert_one({"_id": "sobra", "species_id": "sp_sobra"})
    primeira = publicar(origem, db_temporario, timeout_s=600)
    por_nome = {c.nome: c for c in primeira.colecoes}
    assert por_nome[SPECIES].apagados == 1  # o que só existia no destino sai
    for nome in (SPECIES, SPECIES_RETRIEVAL_DOCS):
        assert por_nome[nome].destino == origem[nome].count_documents({})
    assert primeira.consulta_vetor > 0 and primeira.consulta_texto > 0
    assert set(db_temporario.list_collection_names()) == {SPECIES, SPECIES_RETRIEVAL_DOCS}
    segunda = publicar(origem, db_temporario, timeout_s=600)
    assert set(segunda.indices.acoes.values()) == {"inalterado"}
    assert all(c.apagados == 0 for c in segunda.colecoes)
