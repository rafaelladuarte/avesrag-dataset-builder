"""Integração: ingest wikipedia com a API simulada (Wikidata e MediaWiki), no Mongo de teste."""

import pytest
import requests

from avesrag_builder.core.settings import Settings
from avesrag_builder.ingest import wikipedia as w

pytestmark = pytest.mark.integration

TEXTO_EN = (
    "The great kiskadee is a passerine bird.\n\n\n"
    "== Description ==\nThe head is black with a strong white supercilium.\n\n\n"
    "== References ==\nBasto (2006)."
)
TEXTO_PT = "O bem-te-vi é uma ave passeriforme.\n\n\n== Morfologia ==\nCabeça preta."


@pytest.fixture
def db(db_temporario):
    db_temporario.species_registry.insert_many(
        [
            {
                "species_id": "sp_pitangus_sulphuratus",
                "nome_cientifico": "Pitangus sulphuratus",
                "chaves": {"ebird": "grekis"},
            },
            {"species_id": "sp_sem_artigo", "nome_cientifico": "Sem artigo", "chaves": {}},
        ]
    )
    db_temporario.raw_ebird.insert_one(
        {"_id": "taxon:grekis", "dados": {"sciName": "Pitangus sulphuratus"}}
    )
    return db_temporario


class ClienteFalso:
    """Responde como o Wikidata e o MediaWiki, contando as chamadas por tipo."""

    def __init__(self, revid_en=1387535674, falhar_artigo=False, redireciona=False):
        self.revid_en = revid_en
        self.falhar_artigo = falhar_artigo
        self.redireciona = redireciona  # "Sem artigo" leva ao artigo do item Q8 (nome antigo)
        self.chamadas: list[str] = []

    def get(self, url, params=None):
        params = params or {}
        if url == w.SPARQL_URL and "VALUES ?item" in params["query"]:
            self.chamadas.append("sparql:itens")
            return {
                "results": {
                    "bindings": [
                        {
                            "item": {"value": "http://www.wikidata.org/entity/Q8"},
                            "nome": {"value": "Nome antigo"},
                            "en": {"value": "Old bird"},
                        }
                    ]
                }
            }
        if url == w.SPARQL_URL:
            self.chamadas.append("sparql")
            return {
                "results": {
                    "bindings": [
                        {
                            "item": {"value": "http://www.wikidata.org/entity/Q202804"},
                            "nome": {"value": "Pitangus sulphuratus"},
                            "rank": {"value": "http://www.wikidata.org/entity/Q7432"},
                            "en": {"value": "Great kiskadee"},
                            "pt": {"value": "Bem-te-vi"},
                        },
                        {
                            "item": {"value": "http://www.wikidata.org/entity/Q7"},
                            "nome": {"value": "Sem artigo"},
                        },
                    ]
                }
            }
        lingua = url.split("//")[1].split(".")[0]
        if params.get("prop") == "pageprops":
            self.chamadas.append(f"titulo:{lingua}")
            if self.redireciona and lingua == "en" and "Sem artigo" in params["titles"]:
                return {
                    "query": {
                        "redirects": [{"from": "Sem artigo", "to": "Old bird"}],
                        "pages": [{"title": "Old bird", "pageprops": {"wikibase_item": "Q8"}}],
                    }
                }
            return {
                "query": {
                    "pages": [{"title": t, "missing": True} for t in params["titles"].split("|")]
                }
            }
        if "titles" in params:
            self.chamadas.append(f"info:{lingua}")
            revid = self.revid_en if lingua == "en" else 73521977
            paginas = [
                {"title": t, "pageid": 10 + i, "lastrevid": revid}
                for i, t in enumerate(params["titles"].split("|"))
            ]
            return {"query": {"pages": paginas}}
        self.chamadas.append(f"artigo:{lingua}")
        if self.falhar_artigo:
            raise requests.ConnectionError("sem rota")
        en = lingua == "en"
        return {
            "query": {
                "pages": [
                    {
                        "pageid": 10,
                        "title": "Great kiskadee" if en else "Bem-te-vi",
                        "extract": TEXTO_EN if en else TEXTO_PT,
                        "revisions": [
                            {
                                "revid": self.revid_en if en else 73521977,
                                "timestamp": "2026-11-24T11:47:03Z",
                            }
                        ],
                        "canonicalurl": f"https://{lingua}.wikipedia.org/wiki/x",
                    }
                ]
            }
        }


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, REPORTS_DIR=tmp_path)


def test_grava_e_reaproveita_a_mesma_revisao(db, settings):
    cliente = ClienteFalso()
    [r] = w.ingerir(db, settings=settings, cliente=cliente)
    assert (r.inseridos, r.erros) == (2, [])

    doc = db.raw_wikipedia.find_one({"_id": "wikidata:Q202804"})
    dados = doc["dados"]
    assert dados["licenca"] == "CC BY-SA 4.0"
    assert dados["artigos"]["en"]["titulo"] == "Great kiskadee"
    assert dados["artigos"]["en"]["revid"] == 1387535674
    assert [s["titulo"] for s in dados["artigos"]["en"]["secoes"]] == [
        None,
        "Description",
        "References",
    ]
    assert dados["artigos"]["pt"]["texto"] == TEXTO_PT
    sem = db.raw_wikipedia.find_one({"_id": "wikidata:Q7"})["dados"]
    assert sem["artigos"] == {"en": None, "pt": None}
    assert cliente.chamadas.count("artigo:en") == 1

    cobertura = (settings.REPORTS_DIR / "wikipedia" / "cobertura.tsv").read_text("utf-8")
    assert "sp_pitangus_sulphuratus\tPitangus sulphuratus\tQ202804\tGreat kiskadee" in cobertura

    # Segunda execução, sem edição: nada baixado de novo, nada gravado.
    cliente = ClienteFalso()
    [r] = w.ingerir(db, settings=settings, cliente=cliente)
    assert (r.inseridos, r.atualizados, r.inalterados) == (0, 0, 2)
    assert not any(c.startswith("artigo:") for c in cliente.chamadas)

    # Artigo editado: só ele é baixado e o documento é regravado.
    cliente = ClienteFalso(revid_en=1400000000)
    [r] = w.ingerir(db, settings=settings, cliente=cliente)
    assert r.atualizados == 1
    assert cliente.chamadas.count("artigo:en") == 1 and "artigo:pt" not in cliente.chamadas

    # --refazer baixa tudo, mas não regrava o que não mudou.
    cliente = ClienteFalso(revid_en=1400000000)
    [r] = w.ingerir(db, refazer=True, settings=settings, cliente=cliente)
    assert r.inalterados == 2
    assert {"artigo:en", "artigo:pt"} <= set(cliente.chamadas)


def test_falha_de_rede_nao_grava_o_item(db, settings):
    [r] = w.ingerir(db, settings=settings, cliente=ClienteFalso(falhar_artigo=True))
    assert len(r.erros) == 1 and "Q202804" in r.erros[0]
    assert db.raw_wikipedia.find_one({"_id": "wikidata:Q202804"}) is None
    assert db.raw_wikipedia.find_one({"_id": "wikidata:Q7"}) is not None


def test_reserva_pelo_nome_cientifico(db, settings):
    cliente = ClienteFalso(redireciona=True)
    [r] = w.ingerir(db, settings=settings, cliente=cliente)
    assert r.inseridos == 3 and "sparql:itens" in cliente.chamadas
    dados = db.raw_wikipedia.find_one({"_id": "wikidata:Q8"})["dados"]
    assert dados["nomes"] == ["Nome antigo", "Sem artigo"]
    assert dados["redirecionamento"] == {"en": "Sem artigo"}
    assert dados["artigos"]["en"]["titulo"] == "Great kiskadee"  # o falso devolve sempre o mesmo
    cobertura = (settings.REPORTS_DIR / "wikipedia" / "cobertura.tsv").read_text("utf-8")
    assert "en pelo título Sem artigo" in cobertura
