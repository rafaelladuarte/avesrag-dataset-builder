"""Testes da etapa `ocorrencia` (plano_mapa.md): regras, ingestão do GBIF e cálculo.

Sem banco e sem rede: os downloads são zips pequenos feitos aqui, e as contas, números
feitos à mão.
"""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime

import pytest
import yaml

from avesrag_builder.core.regras_ocorrencia import (
    RegrasOcorrencia,
    RegrasOcorrenciaArquivo,
    carregar_regras_ocorrencia,
    regras_ocorrencia_padrao,
)
from avesrag_builder.core.settings import get_settings
from avesrag_builder.core.vocabulario import VocabularioInvalido
from avesrag_builder.ingest import gbif_ebird, ibge_regioes
from avesrag_builder.ocorrencia.calculo import (
    Municipio,
    biomas,
    casar_lugares,
    contar,
    ocorrencia_da_especie,
    wilson_inferior,
)
from avesrag_builder.ocorrencia.pipeline import fonte, nomes_candidatos

AGORA = datetime(2026, 11, 29, tzinfo=UTC)


def arquivo(**mudancas) -> dict:
    base = {
        "versao": "1.0",
        "fonte": {
            "conjunto": "EOD",
            "doi": "10.15468/aomfnb",
            "licenca": "CC BY 4.0",
            "periodo": [2016, 2025],
            "downloads": {
                "especies": {"chave": "111-222", "doi": "10.1/a", "consulta": "e.json"},
                "listas": {"chave": "333-444", "doi": "10.1/b", "consulta": "l.json"},
            },
        },
        "minimo_listas": {"regiao": 10, "municipio": 5},
        "faixas": [
            {"nome": "comum", "minimo": 0.3},
            {"nome": "frequente", "minimo": 0.1},
            {"nome": "rara", "minimo": 0.0},
        ],
        "biomas": {"listas_minimas": 10, "frequencia_minima": 0.01, "relativa_minima": 0.2},
        "destaques": 2,
        "pontes_nomes": {"Vireo chivi": {"gbif": "Vireo olivaceus", "motivo": "junta"}},
    }
    base.update(mudancas)
    return base


def regras(**mudancas) -> RegrasOcorrencia:
    return RegrasOcorrencia(RegrasOcorrenciaArquivo.model_validate(arquivo(**mudancas)))


# ---------------------------------------------------------------------------
# Regras (config/ocorrencia.yaml)
# ---------------------------------------------------------------------------


class TestRegras:
    def test_arquivo_do_repositorio_carrega(self):
        r = regras_ocorrencia_padrao()
        assert r.nomes_faixas[-2:] == ["sem_registro", "sem_dados"]
        # A consulta de cada download está versionada em config/gbif_sql/.
        pasta = get_settings().CONFIG_DIR / "gbif_sql"
        for download in (r.fonte.downloads.especies, r.fonte.downloads.listas):
            assert (pasta / download.consulta).exists()

    @pytest.mark.parametrize(
        ("listas", "total", "faixa"),
        [
            (0, 9, "sem_dados"),  # abaixo do mínimo, mesmo sem a espécie
            (9, 9, "sem_dados"),  # abaixo do mínimo, mesmo com 100%: nunca vira dado
            (0, 10, "sem_registro"),
            (3, 10, "comum"),  # 30% exatos: o mínimo entra na faixa
            (2, 10, "frequente"),
            (1, 10, "frequente"),
            (1, 11, "rara"),
        ],
    )
    def test_faixa(self, listas, total, faixa):
        assert regras().faixa(listas, total, minimo=10) == faixa

    @pytest.mark.parametrize(
        ("faixas", "trecho"),
        [
            ([{"nome": "a", "minimo": 0.1}, {"nome": "a", "minimo": 0.0}], "repetido"),
            ([{"nome": "sem_dados", "minimo": 0.0}], "reservado"),
            ([{"nome": "a", "minimo": 0.0}, {"nome": "b", "minimo": 0.1}], "cair"),
            ([{"nome": "a", "minimo": 0.2}, {"nome": "b", "minimo": 0.1}], "mínimo 0"),
        ],
    )
    def test_faixas_invalidas(self, faixas, trecho):
        with pytest.raises(VocabularioInvalido, match=trecho):
            regras(faixas=faixas)

    def test_yaml_invalido_indica_o_caminho(self, tmp_path):
        dados = arquivo()
        dados["minimo_listas"]["regiao"] = 0
        caminho = tmp_path / "ocorrencia.yaml"
        caminho.write_text(yaml.safe_dump(dados, allow_unicode=True), encoding="utf-8")
        with pytest.raises(VocabularioInvalido, match="minimo_listas.regiao"):
            carregar_regras_ocorrencia(caminho)


# ---------------------------------------------------------------------------
# Ingestão (zips e JSON feitos aqui)
# ---------------------------------------------------------------------------


def zip_tsv(caminho, colunas, linhas):
    texto = "\t".join(colunas) + "\n" + "".join("\t".join(map(str, x)) + "\n" for x in linhas)
    with zipfile.ZipFile(caminho, "w") as z:
        z.writestr(caminho.stem.split("-", 2)[-1] + ".csv", texto)


class TestIngestGbif:
    def test_localiza_pela_chave(self, tmp_path):
        (tmp_path / "consulta-1-111-222.zip").write_bytes(b"")
        assert gbif_ebird.localizar(tmp_path, "111-222").name == "consulta-1-111-222.zip"
        with pytest.raises(gbif_ebird.DownloadAusente):
            gbif_ebird.localizar(tmp_path, "999")

    def test_colunas_conferidas(self, tmp_path):
        caminho = tmp_path / "x-333-444.zip"
        zip_tsv(caminho, ["stateprovince", "county"], [["Goiás", "Goiânia"]])
        with pytest.raises(ValueError, match="colunas"):
            gbif_ebird.ler_tsv(caminho, gbif_ebird.COLUNAS_LUGAR)

    def test_um_registro_por_especie_com_linhas_ordenadas(self, tmp_path):
        caminho = tmp_path / "consulta-1-111-222.zip"
        linhas = [
            ["K2", "Turdus leucomelas", "Minas Gerais", "Uberlândia", "BRA.13.1_2", 2, 7],
            ["K1", "Pitangus sulphuratus", "Minas Gerais", "Uberlândia", "BRA.13.1_2", 10, 5],
            ["K1", "Pitangus sulphuratus", "Goiás", "Goiânia", "BRA.9.1_2", 1, 3],
        ]
        zip_tsv(caminho, gbif_ebird.COLUNAS_ESPECIE, linhas)
        df = gbif_ebird.ler_tsv(caminho, gbif_ebird.COLUNAS_ESPECIE)
        registros = dict(gbif_ebird.registros_especies(df, "111-222"))
        assert set(registros) == {"especie:Pitangus sulphuratus", "especie:Turdus leucomelas"}
        bem_te_vi = registros["especie:Pitangus sulphuratus"]
        assert bem_te_vi["linhas"] == [
            ["Goiás", "Goiânia", "BRA.9.1_2", 1, 3],
            ["Minas Gerais", "Uberlândia", "BRA.13.1_2", 10, 5],
        ]
        assert bem_te_vi["colunas"] == gbif_ebird.COLUNAS_LUGAR
        # A ordem do arquivo não muda o registro (e o source_hash).
        invertido = dict(gbif_ebird.registros_especies(df.iloc[::-1], "111-222"))
        assert invertido == registros

    def test_municipio_vazio_fica_como_texto_vazio(self, tmp_path):
        caminho = tmp_path / "consulta-2-333-444.zip"
        zip_tsv(caminho, gbif_ebird.COLUNAS_LUGAR, [["Brazil", "", "", 3, 2]])
        df = gbif_ebird.ler_tsv(caminho, gbif_ebird.COLUNAS_LUGAR)
        _, dados = gbif_ebird.registro_listas(df, "333-444")
        assert dados["linhas"] == [["Brazil", "", "", 3, 2]]


def test_ibge_regioes_le_o_json_como_veio(tmp_path):
    municipio = {"municipio-id": 3170206, "municipio-nome": "Uberlândia", "UF-sigla": "MG"}
    caminho = tmp_path / "regioes.json"
    caminho.write_text(json.dumps([municipio]), encoding="utf-8")
    assert ibge_regioes.ler(caminho) == [("3170206", municipio)]


# ---------------------------------------------------------------------------
# Cálculo
# ---------------------------------------------------------------------------

# Duas regiões imediatas: A (Uberlândia e Araguari, no Cerrado) e B (Manaus, na Amazônia).
MUNICIPIOS = {
    "1": Municipio("1", "Uberlândia", "MG", "Minas Gerais", "A", "Uberlândia", "Cerrado"),
    "2": Municipio("2", "Araguari", "MG", "Minas Gerais", "A", "Uberlândia", "Cerrado"),
    "3": Municipio(
        "3", "Manaus", "AM", "Amazonas", "B", "Manaus", "Amazônia", outros_nomes=("Manáos",)
    ),
}


class TestCasamento:
    def test_exato_outro_nome_e_sem_uf(self):
        lugares = [
            ("Minas Gerais", "Uberlandia"),  # sem acento: o nome normalizado casa
            ("Amazonas", "Manáos"),  # a outra grafia
            ("Brazil", ""),
            ("Amazonas", "Parintins"),
        ]
        c = casar_lugares(lugares, MUNICIPIOS.values())
        assert c.geocodigo[("Minas Gerais", "Uberlandia")] == "1"
        assert c.geocodigo[("Amazonas", "Manáos")] == "3"
        assert c.tipo[("Brazil", "")] == "sem_uf"
        assert c.tipo[("Amazonas", "Parintins")] == "sem_match"

    def test_contar_soma_gid_e_ignora_sem_casamento(self):
        c = casar_lugares([("Minas Gerais", "Uberlândia"), ("Brazil", "")], MUNICIPIOS.values())
        linhas = [
            ["Minas Gerais", "Uberlândia", "BRA.13.1_2", 1, 4],
            ["Minas Gerais", "Uberlândia", "", 1, 1],  # a mesma cidade com outro gid
            ["Brazil", "", "", 1, 9],
        ]
        assert contar(linhas, c) == {("1", 1): 5}


def tabela(**por_municipio: dict[int, int]):
    """tabela(m1={1: 3}) -> {("1", 1): 3}."""
    return {
        (g.removeprefix("m"), mes): n
        for g, meses in por_municipio.items()
        for mes, n in meses.items()
    }


class TestOcorrenciaDaEspecie:
    def calcular(self, especie, total, r=None):
        r = r or regras()
        return ocorrencia_da_especie(
            "sp_teste", "Teste", "nome", especie, total, MUNICIPIOS, "A", r, fonte(r), AGORA
        )

    def test_regiao_soma_as_listas_e_nao_a_media(self):
        # Uberlândia 9 de 10 (90%), Araguari 1 de 90 (1%): a região é 10 de 100, e não 45,5%.
        occ = self.calcular(
            tabela(m1={1: 9}, m2={1: 1}), tabela(m1={1: 10}, m2={1: 90}, m3={1: 50})
        )
        a = occ.regioes["A"]
        assert (a.listas, a.total, a.frequencia, a.faixa) == (10, 100, 0.1, "frequente")
        assert occ.regioes["B"].faixa == "sem_registro"
        assert [m.geocodigo for m in occ.municipios] == ["1", "2"]  # só os com a espécie
        assert occ.municipios[0].faixa == "comum"
        assert (occ.brasil.listas, occ.brasil.total) == (10, 150)

    def test_poucas_listas_sao_sem_dados(self):
        occ = self.calcular(tabela(m3={1: 4}), tabela(m1={1: 50}, m3={1: 4}))
        assert occ.regioes["B"].faixa == "sem_dados"  # 100% de 4 listas
        assert occ.mais_frequente == []  # sem_dados não entra no destaque

    def test_regiao_sem_lista_nenhuma_fica_de_fora(self):
        occ = self.calcular(tabela(m1={1: 1}), tabela(m1={1: 10}))
        assert set(occ.regioes) == {"A"}

    def test_meses_do_brasil_e_do_piloto(self):
        occ = self.calcular(
            tabela(m1={1: 2, 7: 1}, m3={7: 5}), tabela(m1={1: 10, 7: 10}, m3={7: 20})
        )
        assert [c.listas for c in occ.meses.brasil][:7] == [2, 0, 0, 0, 0, 0, 6]
        assert occ.meses.brasil[6].total == 30
        assert [c.listas for c in occ.meses.piloto][:7] == [2, 0, 0, 0, 0, 0, 1]  # só a região A
        assert len(occ.meses.piloto) == 12

    def test_destaque_desconta_amostra_pequena(self):
        r = regras(minimo_listas={"regiao": 10, "municipio": 5})
        # A: 8 de 10 (80%); B: 700 de 1.000 (70%). Com tão poucas listas, A fica atrás.
        occ = self.calcular(tabela(m1={1: 8}, m3={1: 700}), tabela(m1={1: 10}, m3={1: 1000}), r)
        assert [d.codigo for d in occ.mais_frequente] == ["B", "A"]
        assert occ.mais_frequente[1].frequencia == 0.8
        assert occ.mais_frequente[0].nome == "Manaus"

    def test_listas_alem_do_total_e_erro(self):
        # Dado inconsistente (as duas consultas não batem) falha, em vez de ser escondido.
        with pytest.raises(ValueError, match="validation error"):
            self.calcular(tabela(m1={1: 11}), tabela(m1={1: 10}))


class TestBiomas:
    def test_corte_absoluto_e_relativo(self):
        r = regras()  # listas_minimas 10, frequencia_minima 1%, relativa 20%
        esp = {"Cerrado": 50, "Pantanal": 9, "Amazônia": 11, "Pampa": 0}
        tot = {"Cerrado": 100, "Pantanal": 100, "Amazônia": 100, "Pampa": 100, "Caatinga": 5}
        # Cerrado 50%; Amazônia 11% passa do corte de 10% (20% de 50%); Pantanal 9% não.
        assert biomas(esp, tot, r) == ["Amazônia", "Cerrado"]

    def test_bioma_com_poucas_listas_nao_entra(self):
        assert biomas({"Caatinga": 5}, {"Caatinga": 5}, regras()) == []


def test_wilson_inferior():
    assert wilson_inferior(0, 0) == 0.0
    assert wilson_inferior(50, 100) == pytest.approx(0.4038, abs=1e-4)
    assert wilson_inferior(8, 10) < wilson_inferior(700, 1000)


def test_nomes_candidatos_na_ordem():
    registros = [
        {"species_id": "sp_a", "nome_cientifico": "Vireo chivi", "chaves": {"ebird": "chivir1"}},
        {"species_id": "sp_b", "nome_cientifico": "Bubulcus ibis", "chaves": {"ebird": "categr1"}},
        {"species_id": "sp_c", "nome_cientifico": "Pitangus sulphuratus", "chaves": {}},
    ]
    nome_ebird = {"chivir1": "Vireo chivi", "categr1": "Ardea ibis"}
    c = nomes_candidatos(registros, nome_ebird, regras().pontes_nomes)
    assert c["sp_a"] == [("Vireo chivi", "nome"), ("Vireo olivaceus", "manual")]
    assert c["sp_b"] == [("Bubulcus ibis", "nome"), ("Ardea ibis", "ebird")]
    assert c["sp_c"] == [("Pitangus sulphuratus", "nome")]
