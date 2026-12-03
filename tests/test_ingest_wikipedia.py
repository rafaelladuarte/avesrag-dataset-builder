"""Testes da ingestão da Wikipedia (ingest/wikipedia.py) e de config/wikipedia.yaml, sem rede."""

import pytest

from avesrag_builder.core.regras_wikipedia import (
    INTRODUCAO,
    NAO_TRADUZIR,
    OUTROS,
    RegrasWikipediaArquivo,
    carregar_regras_wikipedia,
    regras_wikipedia_padrao,
)
from avesrag_builder.core.settings import get_settings
from avesrag_builder.core.vocabulario import VocabularioInvalido
from avesrag_builder.ingest import wikipedia as w
from avesrag_builder.ingest.escopo import EspecieEscopo

# Trecho do artigo do bem-te-vi como a API devolve (explaintext, exsectionformat=wiki).
TEXTO = (
    "The great kiskadee (Pitangus sulphuratus) is a passerine bird.\n\n\n"
    "== Taxonomy ==\nDescribed in 1648.\n\n\n"
    "== Description ==\nThe head is black with a strong white supercilium.\n\n\n"
    "== Behaviour and ecology ==\nAggressive.\n\n"
    "=== Breeding ===\nBoth sexes build a domed nest.\n\n"
    "==== Courtship ====\nDisplays.\n\n"
    "=== Food and feeding ===\nInsects.\n\n\n"
    "== In culture ==\nOnomatopoeic name.\n\n\n"
    "== Gallery ==\n\n\n\n"
    "== References ==\nBasto, Natalia (2006)."
)


TRADUCAO = {
    "caracteres_por_parte": 8000,
    "caracteres_para_conferir": 200,
    "razao_minima": 0.6,
    "razao_maxima": 1.8,
}


def binding(qid, nome, en=None, pt=None, rank="Q7432"):
    b = {
        "item": {"value": f"http://www.wikidata.org/entity/{qid}"},
        "nome": {"value": nome},
    }
    if rank:
        b["rank"] = {"value": f"http://www.wikidata.org/entity/{rank}"}
    if en:
        b["en"] = {"value": en}
    if pt:
        b["pt"] = {"value": pt}
    return b


class TestWikidata:
    def test_consulta_escapa_aspas_e_pede_as_duas_linguas(self):
        q = w.consulta_sparql(["Pitangus sulphuratus", 'Nome "estranho"'])
        assert '"Pitangus sulphuratus"' in q and '"Nome \\"estranho\\""' in q
        assert "wdt:P225" in q and "wdt:P105" in q
        assert "<https://en.wikipedia.org/>" in q and "<https://pt.wikipedia.org/>" in q

    def test_ler_sitelinks(self):
        itens = w.ler_sitelinks(
            [
                binding("Q202804", "Pitangus sulphuratus", en="Great kiskadee", pt="Bem-te-vi"),
                binding("Q5", "Astur bicolor", en="Bicolored hawk"),
                binding("Q5", "Accipiter bicolor", en="Bicolored hawk"),
                binding("Q6", "Sem artigo"),
            ]
        )
        assert itens["Q202804"] == {
            "qid": "Q202804",
            "nomes": ["Pitangus sulphuratus"],
            "titulos": {"en": "Great kiskadee", "pt": "Bem-te-vi"},
        }
        assert itens["Q5"]["nomes"] == ["Accipiter bicolor", "Astur bicolor"]
        assert itens["Q6"]["titulos"] == {}

    def test_so_posto_de_especie_ou_sem_posto(self):
        itens = w.ler_sitelinks(
            [
                binding("Q1", "Pitangus", en="Pitangus", rank="Q34740"),  # gênero
                binding("Q2", "Sem posto", en="X", rank=None),
                binding("Q3", "Especie", en="Y"),
            ]
        )
        assert set(itens) == {"Q2", "Q3"}


class TestRevisoes:
    def test_normalizacao_e_redirecionamento(self):
        resposta = {
            "query": {
                "normalized": [{"from": "Great_kiskadee", "to": "Great kiskadee"}],
                "redirects": [{"from": "Derby flycatcher", "to": "Great kiskadee"}],
                "pages": [
                    {"title": "Great kiskadee", "pageid": 1507923, "lastrevid": 1387535674},
                    {"title": "Apagada", "missing": True},
                ],
            }
        }
        revisoes = w.ler_revisoes(resposta, ["Great_kiskadee", "Derby flycatcher", "Apagada"])
        assert revisoes == {
            "Great_kiskadee": {"pageid": 1507923, "revid": 1387535674, "redirecionado_de": None},
            "Derby flycatcher": {
                "pageid": 1507923,
                "revid": 1387535674,
                "redirecionado_de": "Derby flycatcher",
            },
        }


class TestSecoes:
    def test_cortar_secoes(self):
        secoes = w.cortar_secoes(TEXTO)
        assert [(s["ordem"], s["titulo"], s["nivel"], s["pai"]) for s in secoes] == [
            (0, None, 1, None),
            (1, "Taxonomy", 2, None),
            (2, "Description", 2, None),
            (3, "Behaviour and ecology", 2, None),
            (4, "Breeding", 3, "Behaviour and ecology"),
            (5, "Courtship", 4, "Breeding"),
            (6, "Food and feeding", 3, "Behaviour and ecology"),
            (7, "In culture", 2, None),
            (8, "Gallery", 2, None),
            (9, "References", 2, None),
        ]
        assert secoes[0]["texto"].startswith("The great kiskadee")
        assert secoes[2]["texto"] == "The head is black with a strong white supercilium."
        assert secoes[2]["caracteres"] == len(secoes[2]["texto"])
        assert secoes[8]["texto"] == "" and secoes[8]["caracteres"] == 0

    def test_texto_sem_titulos_e_vazio(self):
        assert [s["titulo"] for s in w.cortar_secoes("Só a introdução.")] == [None]
        assert w.cortar_secoes("")[0]["caracteres"] == 0

    def test_ler_artigo(self):
        resposta = {
            "query": {
                "pages": [
                    {
                        "pageid": 1507923,
                        "title": "Great kiskadee",
                        "extract": TEXTO,
                        "revisions": [{"revid": 1387535674, "timestamp": "2026-11-24T11:47:03Z"}],
                        "lastrevid": 1387535674,
                        "canonicalurl": "https://en.wikipedia.org/wiki/Great_kiskadee",
                    }
                ]
            }
        }
        artigo = w.ler_artigo(resposta, redirecionado_de=None)
        assert artigo["titulo"] == "Great kiskadee"
        assert artigo["url"] == "https://en.wikipedia.org/wiki/Great_kiskadee"
        assert (artigo["pageid"], artigo["revid"]) == (1507923, 1387535674)
        assert artigo["revisado_em"] == "2026-11-24T11:47:03Z"
        assert artigo["texto"] == TEXTO and artigo["caracteres"] == len(TEXTO)
        assert len(artigo["secoes"]) == 10

    def test_ler_artigo_apagado(self):
        assert w.ler_artigo({"query": {"pages": [{"missing": True}]}}, None) is None


class TestRegras:
    def test_arquivo_do_projeto_carrega(self):
        regras = regras_wikipedia_padrao()
        assert regras.grupo_do_titulo("Description") == "descricao"
        assert regras.grupo_do_titulo("  description ") == "descricao"
        assert regras.grupo_do_titulo(None) == INTRODUCAO
        assert regras.grupo_do_titulo("References") == NAO_TRADUZIR
        assert regras.grupo_do_titulo("In culture") is None

    def test_grupos_das_secoes_heranca_e_outros(self):
        regras = regras_wikipedia_padrao()
        grupos = regras.grupos_das_secoes(w.cortar_secoes(TEXTO))
        assert grupos == [
            INTRODUCAO,
            "taxonomia",
            "descricao",
            "comportamento",
            "comportamento",
            "comportamento",  # Courtship herda de Breeding
            "comportamento",
            OUTROS,  # In culture
            NAO_TRADUZIR,
            NAO_TRADUZIR,
        ]

    def test_titulo_repetido_entre_grupos(self):
        with pytest.raises(ValueError, match="(?i)description.*em a e em nao_traduzir"):
            RegrasWikipediaArquivo.model_validate(
                {
                    "versao": "1",
                    "grupos": {"a": ["Description"]},
                    "nao_traduzir": ["description"],
                    "traducao": TRADUCAO,
                }
            )

    def test_grupo_reservado(self):
        with pytest.raises(ValueError, match="reservado"):
            RegrasWikipediaArquivo.model_validate(
                {"versao": "1", "grupos": {"outros": ["X"]}, "traducao": TRADUCAO}
            )

    def test_arquivo_invalido_indica_o_caminho(self, tmp_path):
        caminho = tmp_path / "wikipedia.yaml"
        caminho.write_text("versao: '1'\ngrupos: {}\nextra: 1\n", encoding="utf-8")
        with pytest.raises(VocabularioInvalido):
            carregar_regras_wikipedia(caminho)

    def test_glossario_repetido(self):
        with pytest.raises(ValueError, match="repetido: rufous"):
            RegrasWikipediaArquivo.model_validate(
                {
                    "versao": "1",
                    "grupos": {"a": ["X"]},
                    "traducao": TRADUCAO,
                    "glossario": [{"en": "rufous", "pt": "a"}, {"en": "Rufous", "pt": "b"}],
                }
            )

    def test_razoes_invertidas(self):
        with pytest.raises(ValueError, match="razao_minima"):
            RegrasWikipediaArquivo.model_validate(
                {
                    "versao": "1",
                    "grupos": {"a": ["X"]},
                    "traducao": {**TRADUCAO, "razao_minima": 2.0},
                }
            )

    def test_glossario_cai_no_vocabulario(self):
        """Cada termo com `atributo` é reconhecido pelo vocabulário (o b01 mapeia certo)."""
        from avesrag_builder.core.vocabulario import vocabulario_padrao

        voc = vocabulario_padrao()
        regras = regras_wikipedia_padrao()
        sem_valor = []
        for termo in regras.arquivo.glossario:
            if termo.atributo is None:
                continue
            if termo.atributo == "parte":
                valor = voc.normalizar_parte(termo.pt)
            else:
                valor = voc.normalizar(termo.atributo, termo.pt)
            if valor is None:
                sem_valor.append(f"{termo.en} -> {termo.pt} ({termo.atributo})")
        assert sem_valor == []
        assert "- rufous -> ferrugíneo" in regras.glossario_para_prompt()

    def test_config_dir_padrao(self):
        assert (get_settings().CONFIG_DIR / "wikipedia.yaml").exists()


def artigo(titulo, secoes_texto, redirecionado_de=None):
    return {
        "titulo": titulo,
        "redirecionado_de": redirecionado_de,
        "caracteres": len(secoes_texto),
        "secoes": w.cortar_secoes(secoes_texto),
    }


class TestRelatorio:
    def test_cobertura(self, tmp_path):
        regras = regras_wikipedia_padrao()
        especies = [
            EspecieEscopo("sp_pitangus_sulphuratus", ("Pitangus sulphuratus",)),
            EspecieEscopo("sp_astur_bicolor", ("Astur bicolor", "Accipiter bicolor")),
            EspecieEscopo("sp_sem_item", ("Nada nada",)),
            EspecieEscopo("sp_curto", ("Curto curto",)),
        ]
        gravados = {
            "Q1": {
                "nomes": ["Pitangus sulphuratus"],
                "artigos": {"en": artigo("Great kiskadee", TEXTO), "pt": artigo("Bem-te-vi", "x")},
            },
            "Q2": {"nomes": ["Astur bicolor"], "artigos": {"en": None, "pt": None}},
            "Q3": {
                "nomes": ["Accipiter bicolor"],
                "artigos": {"en": artigo("Bicolored hawk", "Intro.", "Accipiter"), "pt": None},
            },
            "Q4": {
                "nomes": ["Curto curto"],
                "artigos": {"en": artigo("Curto", "Só intro.\n\n== Etymology ==\nX."), "pt": None},
            },
        }
        linhas = {r["species_id"]: r for r in w.relatorio_cobertura(especies, gravados, regras)}

        bem_te_vi = linhas["sp_pitangus_sulphuratus"]
        assert bem_te_vi["qids"] == "Q1" and bem_te_vi["en_titulo"] == "Great kiskadee"
        assert bem_te_vi["en_descricao_caracteres"] == len(
            "The head is black with a strong white supercilium."
        )
        assert bem_te_vi["en_outros"] == "In culture"  # a Gallery vazia não conta
        assert bem_te_vi["pt_titulo"] == "Bem-te-vi" and bem_te_vi["avisos"] == ""

        gaviao = linhas["sp_astur_bicolor"]
        assert gaviao["qids"] == "Q2;Q3" and gaviao["en_titulo"] == "Bicolored hawk"
        assert "2 itens" in gaviao["avisos"] and "redirecionado de Accipiter" in gaviao["avisos"]

        assert linhas["sp_sem_item"]["avisos"] == "sem item no Wikidata"
        assert linhas["sp_curto"]["avisos"] == "en sem seção de descrição"

        resumo = w.resumo_cobertura(list(linhas.values()))
        assert resumo == (
            "4 espécies: 3 com item no Wikidata, 3 com artigo en "
            "(1 com seção de descrição), 1 com artigo pt"
        )

        caminho = w.gravar_relatorio(list(linhas.values()), regras, tmp_path)
        assert caminho.read_text("utf-8").splitlines()[0].split("\t") == w.COLUNAS
        outros = (tmp_path / "titulos_outros.tsv").read_text("utf-8").splitlines()
        assert outros[1] == "In culture\t1"

    def test_item_de_duas_especies(self):
        especies = [
            EspecieEscopo("sp_a", ("Nome a",)),
            EspecieEscopo("sp_b", ("Nome b",)),
        ]
        gravados = {
            "Q9": {"nomes": ["Nome a", "Nome b"], "artigos": {"en": None, "pt": None}},
        }
        linhas = w.relatorio_cobertura(especies, gravados, regras_wikipedia_padrao())
        assert all("item de mais de uma espécie: Q9" in r["avisos"] for r in linhas)


class TestReserva:
    def test_ler_paginas_por_nome(self):
        resposta = {
            "query": {
                "redirects": [{"from": "Stilpnia cayana", "to": "Burnished-buff tanager"}],
                "pages": [
                    {"title": "Burnished-buff tanager", "pageprops": {"wikibase_item": "Q628075"}},
                    {"title": "Hydropsalis parvula", "missing": True},
                    {"title": "Sem item"},
                ],
            }
        }
        achados = w.ler_paginas_por_nome(
            resposta, ["Stilpnia cayana", "Hydropsalis parvula", "Sem item"]
        )
        assert achados == {"Stilpnia cayana": "Q628075"}

    def test_nomes_sem_artigo(self):
        especies = [
            EspecieEscopo("sp_com", ("Pitangus sulphuratus",)),
            EspecieEscopo("sp_sem", ("Stilpnia cayana", "Tangara cayana velho")),
            EspecieEscopo("sp_sem_item", ("Nada nada",)),
        ]
        itens = {
            "Q1": {"nomes": ["Pitangus sulphuratus"], "titulos": {"en": "Great kiskadee"}},
            "Q2": {"nomes": ["Stilpnia cayana"], "titulos": {"pt": "Saíra-amarela"}},
        }
        assert w.nomes_sem_artigo(especies, itens, "en") == [
            "Nada nada",
            "Stilpnia cayana",
            "Tangara cayana velho",
        ]
        assert w.nomes_sem_artigo(especies, itens, "pt") == ["Nada nada", "Pitangus sulphuratus"]

    def test_consulta_itens(self):
        q = w.consulta_itens(["Q628075", "Q1"])
        assert "VALUES ?item { wd:Q628075 wd:Q1 }" in q
        assert "wdt:P225" in q and "wdt:P105" in q and "<https://en.wikipedia.org/>" in q

    def test_juntar_reserva(self):
        itens = {"Q2": {"qid": "Q2", "nomes": ["Stilpnia cayana"], "titulos": {}}}
        novos = w.ler_sitelinks(
            [
                binding("Q628075", "Tangara cayana", en="Burnished-buff tanager", pt="Saíra"),
                binding("Q9", "Pitangus", en="Pitangus", rank="Q34740"),  # gênero: fica fora
            ]
        )
        achados = {
            "en": {"Stilpnia cayana": "Q628075", "Outro": "Q9"},
            "pt": {"Stilpnia cayana": "Q628075"},
        }
        w.juntar_reserva(itens, achados, novos)
        assert set(itens) == {"Q2", "Q628075"}
        assert itens["Q628075"] == {
            "qid": "Q628075",
            "nomes": ["Stilpnia cayana", "Tangara cayana"],
            "titulos": {"en": "Burnished-buff tanager", "pt": "Saíra"},
            "redirecionamento": {"en": "Stilpnia cayana", "pt": "Stilpnia cayana"},
        }
        dados = w.montar_dados(itens["Q628075"], {})
        assert dados["redirecionamento"] == {"en": "Stilpnia cayana", "pt": "Stilpnia cayana"}
        assert "redirecionamento" not in w.montar_dados(itens["Q2"], {})

    def test_relatorio_avisa_o_titulo(self):
        especies = [EspecieEscopo("sp_stilpnia_cayana", ("Stilpnia cayana",))]
        gravados = {
            "Q117260081": {"nomes": ["Stilpnia cayana"], "artigos": {"en": None, "pt": None}},
            "Q628075": {
                "nomes": ["Stilpnia cayana", "Tangara cayana"],
                "redirecionamento": {"en": "Stilpnia cayana"},
                "artigos": {"en": artigo("Burnished-buff tanager", "Intro."), "pt": None},
            },
        }
        [linha] = w.relatorio_cobertura(especies, gravados, regras_wikipedia_padrao())
        assert linha["en_titulo"] == "Burnished-buff tanager"
        assert "en pelo título Stilpnia cayana" in linha["avisos"]
