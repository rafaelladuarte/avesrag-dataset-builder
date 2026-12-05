"""Modelos Pydantic da v2: a fonte única do schema das collections do builder.

Toda escrita no MongoDB passa por estes modelos (`to_mongo()`), e os testes
validam contra eles. Os valores categóricos (cores, ambiente…) são `list[str]`
aqui e são conferidos contra o `vocabulario.yaml` na etapa `validate`, para
não manter as listas em dois lugares.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime
from typing import Annotated, Any, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)

SCHEMA_VERSION = "2.0"
EMBEDDING_DIM = 3072  # text-embedding-3-large

FonteChave = Literal["cbro", "avonet", "birdbase", "ebird", "wikipedia"]
# exato: mesmo nome; ponte: pela correspondência do AVONET (eBird) ou pelo
# redirecionamento do nome na Wikipedia em inglês; genero: mesmo epíteto e família
# equivalente, com outro gênero (eBird).
# `sinonimo`: pela tabela de `config/sinonimos.yaml` (B1), só no eBird.
MatchTipo = Literal["exato", "ponte", "genero", "sinonimo", "sem_match"]
DqStatus = Literal["apta", "incompleta", "bloqueada"]
# Os três do b03 e a descrição da ilustração (b04, B22), que entra inativa até ser medida.
Dominio = Literal["aparencia", "comportamento_ambiente", "voz_habitos", "descricao_imagem"]

SpeciesId = Annotated[str, StringConstraints(pattern=r"^sp_[a-z0-9]+(_[a-z0-9]+)*$")]
TextoNaoVazio = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
UrlHttps = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^https://\S+$")]
FonteFoto = Literal["inaturalist", "commons", "manual"]  # manual: foto indicada na curadoria


# ---------------------------------------------------------------------------
# Utilitários
# ---------------------------------------------------------------------------


def slug_species_id(nome_cientifico: str) -> str:
    """'Pitangus sulphuratus' -> 'sp_pitangus_sulphuratus'."""
    texto = unicodedata.normalize("NFKD", nome_cientifico)
    texto = "".join(c for c in texto if not unicodedata.combining(c)).lower()
    slug = re.sub(r"[^a-z0-9]+", "_", texto).strip("_")
    if not slug:
        raise ValueError(f"nome científico sem caracteres válidos: {nome_cientifico!r}")
    return f"sp_{slug}"


def compute_source_hash(dados: dict[str, Any]) -> str:
    """sha256 do JSON canônico (chaves ordenadas), independente da ordem de inserção."""
    canonico = json.dumps(
        dados, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonico.encode("utf-8")).hexdigest()


def _agora() -> datetime:
    return datetime.now(UTC)


def _sem_vazios(valor: Any, caminho: str = "") -> None:
    """Levanta ValueError se houver "" ou lista vazia em qualquer nível."""
    if isinstance(valor, str) and not valor.strip():
        raise ValueError(f"{caminho or 'valor'}: string vazia (deixe o campo de fora)")
    if isinstance(valor, list):
        if not valor:
            raise ValueError(f"{caminho or 'valor'}: lista vazia (deixe o campo de fora)")
        for i, item in enumerate(valor):
            _sem_vazios(item, f"{caminho}[{i}]")
    if isinstance(valor, dict):
        for chave, item in valor.items():
            _sem_vazios(item, f"{caminho}.{chave}" if caminho else str(chave))


class MongoModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    # Species omite campos sem valor; as demais collections guardam null explícito.
    EXCLUDE_NONE: ClassVar[bool] = False

    def to_mongo(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=self.EXCLUDE_NONE)

    @classmethod
    def from_mongo(cls, doc: dict[str, Any]) -> Self:
        """Valida um doc lido do Mongo; descarta o `_id` (ObjectId) se o modelo não o declara."""
        if "_id" in doc and not any(f.alias == "_id" for f in cls.model_fields.values()):
            doc = {k: v for k, v in doc.items() if k != "_id"}
        return cls.model_validate(doc)


# ---------------------------------------------------------------------------
# Bruto (raw_*)
# ---------------------------------------------------------------------------


class RawEnvelope(MongoModel):
    """Formato comum das collections raw_*: o dado da fonte sem alteração."""

    id: TextoNaoVazio = Field(alias="_id")
    dados: dict[str, Any]
    ingerido_em: datetime
    source_hash: str

    @classmethod
    def build(cls, id: str, dados: dict[str, Any], agora: datetime | None = None) -> RawEnvelope:
        return cls(
            id=id,
            dados=dados,
            ingerido_em=agora or _agora(),
            source_hash=compute_source_hash(dados),
        )


# ---------------------------------------------------------------------------
# Identidade (species_registry)
# ---------------------------------------------------------------------------


class Chaves(MongoModel):
    wikiaves: TextoNaoVazio
    cbro: str | None = None
    avonet: str | None = None
    birdbase: str | None = None
    ebird: str | None = None
    # `_id` do raw_wikipedia ("wikidata:<QID>") do item com artigo em inglês (ciclo 3b).
    wikipedia: str | None = None


class SpeciesRegistry(MongoModel):
    """Um doc por espécie do WikiAves. O `_id` é o ObjectId do Mongo (interno);
    as outras collections referenciam a espécie pelo `species_id` (slug, índice único)."""

    species_id: SpeciesId
    nome_cientifico: TextoNaoVazio
    nome_comum: str | None = None
    chaves: Chaves
    match: dict[FonteChave, MatchTipo] = Field(default_factory=dict)
    criado_em: datetime
    atualizado_em: datetime | None = None

    @model_validator(mode="after")
    def _consistencia(self) -> SpeciesRegistry:
        esperado = slug_species_id(self.nome_cientifico)
        if self.species_id != esperado:
            raise ValueError(
                f"species_id {self.species_id!r} difere do slug do nome científico ({esperado!r})"
            )
        for fonte, tipo in self.match.items():
            chave = getattr(self.chaves, fonte)
            if (chave is None) != (tipo == "sem_match"):
                raise ValueError(f"match.{fonte}={tipo!r} incoerente com chaves.{fonte}={chave!r}")
        return self


# ---------------------------------------------------------------------------
# Builder (species_extractions)
# ---------------------------------------------------------------------------


class Validacao(MongoModel):
    # ok mede só o schema; evidências não encontradas não invalidam a resposta
    # (quem descarta o valor é a fusão). erro: "sem_texto", "invalido: ..." ou "erro_api: ...".
    ok: bool
    evidencias_nao_encontradas: list[str] = Field(default_factory=list)
    erro: str | None = None


# Fonte do texto de uma extração: o WikiAves (a de sempre) ou o artigo da Wikipedia em
# inglês (ciclo 3b, D3: o mesmo prompt, trocando só a fonte).
FONTE_WIKIAVES = "wikiaves"
FonteExtracao = Literal["wikiaves", "wikipedia_en"]


def rotulo_extracao(prompt: str, fonte: str = FONTE_WIKIAVES) -> str:
    """`b01_aparencia` no WikiAves; `b01_aparencia@wikipedia_en` em outra fonte."""
    return prompt if fonte == FONTE_WIKIAVES else f"{prompt}@{fonte}"


def id_extracao(species_id: str, prompt: str, fonte: str = FONTE_WIKIAVES) -> str:
    """`<species_id>:<prompt>` no WikiAves (o id de sempre); `...:<fonte>` nas outras."""
    base = f"{species_id}:{prompt}"
    return base if fonte == FONTE_WIKIAVES else f"{base}:{fonte}"


class Extraction(MongoModel):
    id: TextoNaoVazio = Field(alias="_id")
    species_id: SpeciesId
    prompt: TextoNaoVazio
    fonte: FonteExtracao = FONTE_WIKIAVES
    versao: TextoNaoVazio
    modelo: TextoNaoVazio
    input_hash: TextoNaoVazio
    saida: dict[str, Any]
    validacao: Validacao
    criado_em: datetime

    @model_validator(mode="after")
    def _id_composto(self) -> Extraction:
        esperado = id_extracao(self.species_id, self.prompt, self.fonte)
        if self.id != esperado:
            raise ValueError(f"_id deve ser '{esperado}'")
        return self

    @property
    def rotulo(self) -> str:
        return rotulo_extracao(self.prompt, self.fonte)


LoteStatus = Literal["enviado", "coletado", "falhou"]
# Etapa dona do lote: o `extract` só coleta os dele (lotes antigos não têm o campo).
LoteEtapa = Literal["extract", "descrever-imagem", "traduzir"]


class LoteLLM(MongoModel):
    """Um lote da API de batch (`llm_batches`), gravado antes de esperar, para retomar."""

    id: TextoNaoVazio = Field(alias="_id")  # id do lote no fornecedor
    fornecedor: TextoNaoVazio
    pedidos: list[TextoNaoVazio] = Field(min_length=1)  # custom_id de cada pedido
    status: LoteStatus = "enviado"
    etapa: LoteEtapa = "extract"
    criado_em: datetime
    atualizado_em: datetime | None = None
    erro: str | None = None


# ---------------------------------------------------------------------------
# Canônica (species)
# ---------------------------------------------------------------------------


class Nomes(MongoModel):
    pt: list[TextoNaoVazio] = Field(min_length=1)
    en: list[TextoNaoVazio] | None = None


class Taxonomia(MongoModel):
    # Completude e fonte única são checadas no `validate` (espécie bloqueada),
    # não aqui: a ficha precisa poder ser gravada para receber o dq_status.
    ordem: str | None = None
    familia: str | None = None
    genero: str | None = None


class CorPorParte(MongoModel):
    parte: TextoNaoVazio
    cor: TextoNaoVazio


class Bico(MongoModel):
    """Forma do bico medida (AVONET): valores de `dimensoes` do `regras_bico.yaml`."""

    comprimento: str | None = None
    espessura: str | None = None


class Forma(MongoModel):
    """Proporções medidas (AVONET): valores de `medidas` do `regras_silhueta.yaml`."""

    cauda: list[str] | None = None


class Plumagem(MongoModel):
    """A plumagem da fêmea quando o texto diz que ela difere do macho (B19, plano_ciclo3b.md §3.1).

    Os campos de cor de `Atributos` são a plumagem de referência: o macho adulto, ou a única
    quando os sexos são iguais. Toda cor de `cores_por_parte` também está em `cores`."""

    cores: list[str] | None = None
    cores_por_parte: list[CorPorParte] | None = None
    marcas: list[str] | None = None


# Os atributos que mudam entre as plumagens (os de `Plumagem`).
ATRIBUTOS_DE_PLUMAGEM = ("cores", "cores_por_parte", "marcas")


class Atributos(MongoModel):
    tamanho: list[str] | None = None
    comprimento_cm: float | None = Field(default=None, gt=0)
    cores: list[str] | None = None  # plumagem de referência (macho adulto ou única)
    cores_por_parte: list[CorPorParte] | None = None
    marcas: list[str] | None = None
    femea: Plumagem | None = None  # só quando o texto diz que a fêmea difere
    bico_tipo: str | None = None
    bico: Bico | None = None
    forma: Forma | None = None
    silhueta: list[str] | None = None  # valores de `regras_silhueta.yaml`, pela taxonomia
    cauda: list[str] | None = None
    ambiente: list[str] | None = None
    onde_estava: list[str] | None = None
    o_que_fazia: list[str] | None = None
    grupo: list[str] | None = None
    atividade: list[str] | None = None


class Contagem(MongoModel):
    """Listas do eBird com a espécie (`listas`) entre as listas do lugar (`total`)."""

    listas: int = Field(ge=0)
    total: int = Field(ge=0)

    @model_validator(mode="after")
    def _listas_no_total(self) -> Contagem:
        if self.listas > self.total:
            raise ValueError(f"{self.listas} listas com a espécie em {self.total} listas")
        return self


class RegiaoOcorrencia(Contagem):
    """Um lugar (região imediata ou município) com a frequência e a faixa da legenda."""

    frequencia: float = Field(ge=0, le=1)  # listas / total, arredondada
    faixa: TextoNaoVazio  # de config/ocorrencia.yaml, mais "sem_registro" e "sem_dados"


class Destaque(MongoModel):
    """Uma região de "Mais frequente em"."""

    codigo: TextoNaoVazio  # região imediata do IBGE
    nome: TextoNaoVazio
    uf: TextoNaoVazio
    frequencia: float = Field(ge=0, le=1)


class Meses(MongoModel):
    """Janeiro a dezembro, no Brasil e na região imediata do piloto."""

    brasil: list[Contagem] = Field(min_length=12, max_length=12)
    piloto: list[Contagem] = Field(min_length=12, max_length=12)


class FonteOcorrencia(MongoModel):
    conjunto: TextoNaoVazio
    doi: TextoNaoVazio  # do conjunto do eBird no GBIF
    downloads: list[TextoNaoVazio] = Field(min_length=1)  # DOI de cada consulta
    licenca: TextoNaoVazio
    periodo: TextoNaoVazio  # ex.: "2016-2025"
    versao_regras: TextoNaoVazio  # `versao` de config/ocorrencia.yaml


class Ocorrencia(MongoModel):
    """Onde a espécie ocorre no Brasil (eBird via GBIF + IBGE; plano_mapa.md).

    `regioes` traz toda região imediata com alguma lista, inclusive as sem a espécie
    (`sem_registro`) e as com poucas listas (`sem_dados`); uma região ausente não tem
    nenhuma lista. Os municípios ficam na `species_occurrence`.
    """

    biomas: list[str] | None = None
    n_municipios: int | None = Field(default=None, ge=0)  # municípios com registro
    brasil: Contagem | None = None
    regioes: dict[str, RegiaoOcorrencia] | None = None
    mais_frequente: list[Destaque] | None = None
    meses: Meses | None = None
    fonte: FonteOcorrencia | None = None


class Ilustracao(MongoModel):
    """Mídia secundária: ilustração gerada por IA (Bird Album), nunca a que confirma a espécie."""

    url: TextoNaoVazio
    credito: TextoNaoVazio
    licenca: TextoNaoVazio
    link: TextoNaoVazio  # página da fonte, exigida pelo crédito da CC BY
    gerada_por_ia: bool = True
    referencia: Literal["foto", "quadro", "descricao"]  # do que a IA partiu


class Foto(MongoModel):
    """Mídia principal: foto real com licença aberta (iNaturalist ou Wikimedia Commons).

    A lista de licenças aceitas fica em `config/regras_midia.yaml` e é aplicada no
    `fuse`; aqui o modelo garante que o crédito exigido pela licença está completo.
    """

    url: UrlHttps  # a imagem (miniatura ou tamanho médio)
    autor: TextoNaoVazio
    licenca: TextoNaoVazio  # nome curto, ex.: "CC BY 4.0"
    licenca_url: UrlHttps
    fonte: FonteFoto
    link: UrlHttps  # página da foto na origem
    credito: TextoNaoVazio  # pronto para exibir: "Foto: <autor> · <licença> · <fonte>"
    local: str | None = None  # onde a foto foi feita, quando a fonte informa

    @model_validator(mode="after")
    def _credito_completo(self) -> Foto:
        faltam = [c for c in (self.autor, self.licenca) if c not in self.credito]
        if faltam:
            raise ValueError(f"o crédito não cita {faltam}: {self.credito!r}")
        return self


class Midia(MongoModel):
    foto: Foto | None = None
    fotos: list[Foto] | None = None  # a principal e mais algumas, para a galeria da ficha
    url_wikiaves: str | None = None
    ilustracao: Ilustracao | None = None


class Perfil(MongoModel):
    """Campos descritivos, para a pessoa ler; não entram na busca."""

    massa_g: float | None = Field(default=None, gt=0)
    dieta: TextoNaoVazio | None = None


class Prov(MongoModel):
    fonte: TextoNaoVazio
    metodo: str | None = None
    ref: str | None = None


class Meta(MongoModel):
    schema_version: str = SCHEMA_VERSION
    built_at: datetime
    dq_status: DqStatus | None = None


class Species(MongoModel):
    EXCLUDE_NONE: ClassVar[bool] = True

    species_id: SpeciesId  # mesmo do registry; `_id` é o ObjectId do Mongo
    nome_cientifico: TextoNaoVazio
    nomes: Nomes
    taxonomia: Taxonomia = Field(default_factory=Taxonomia)
    status_ocorrencia: str | None = None
    iucn: str | None = None
    atributos: Atributos = Field(default_factory=Atributos)
    ocorrencia: Ocorrencia | None = None
    perfil: Perfil | None = None
    # Textos escritos na curadoria (nunca vêm das fontes); sem eles, a página mostra o texto
    # de busca do `b03`, que não é gravado na ficha.
    descricao: TextoNaoVazio | None = None
    comportamento: TextoNaoVazio | None = None
    voz: TextoNaoVazio | None = None
    midia: Midia | None = None
    prov: dict[str, Prov] = Field(default_factory=dict, alias="_prov")
    meta: Meta = Field(alias="_meta")

    @model_validator(mode="after")
    def _sem_campos_vazios(self) -> Species:
        # Validação 4 da Especificação: campo sem valor fica fora do documento.
        _sem_vazios(self.model_dump(by_alias=True, exclude_none=True, mode="json"))
        return self


# ---------------------------------------------------------------------------
# Ocorrência (species_occurrence)
# ---------------------------------------------------------------------------


class MunicipioOcorrencia(RegiaoOcorrencia):
    geocodigo: TextoNaoVazio


PonteGbif = Literal["nome", "ebird", "manual"]  # como o nome do registry casou com o GBIF


class SpeciesOccurrence(MongoModel):
    """A saída da etapa `ocorrencia` para uma espécie: tudo o que vai para
    `species.ocorrencia` mais os municípios com registro (o dado do zoom de depois).
    O `_id` é o ObjectId do Mongo; a chave é o `species_id` (índice único)."""

    species_id: SpeciesId
    nome_gbif: TextoNaoVazio
    ponte: PonteGbif
    municipios: list[MunicipioOcorrencia] = Field(default_factory=list)  # só com listas > 0
    biomas: list[TextoNaoVazio] = Field(default_factory=list)
    brasil: Contagem
    regioes: dict[str, RegiaoOcorrencia]
    mais_frequente: list[Destaque] = Field(default_factory=list)
    meses: Meses
    fonte: FonteOcorrencia
    atualizado_em: datetime

    @property
    def n_municipios(self) -> int:
        return len(self.municipios)


# ---------------------------------------------------------------------------
# Busca (species_retrieval_docs)
# ---------------------------------------------------------------------------


class RetrievalDoc(MongoModel):
    id: TextoNaoVazio = Field(alias="_id")
    species_id: SpeciesId
    dominio: Dominio
    texto: TextoNaoVazio  # o texto do b03 (ou do b04) do domínio; é o que vira embedding
    nomes: list[TextoNaoVazio] = Field(default_factory=list)  # só para o $search
    embedding: list[float]
    modelo: TextoNaoVazio  # modelo do embedding; trocar o modelo refaz o vetor
    filtros: dict[str, Any] = Field(default_factory=dict)
    # false: o documento existe e tem embedding, mas a busca o deixa de fora por padrão
    # (filtro `ativo != false`), até ser medido e adotado (o b04, B22).
    ativo: bool = True
    built_at: datetime

    @field_validator("embedding")
    @classmethod
    def _dimensao(cls, v: list[float], info: ValidationInfo) -> list[float]:
        dim = (info.context or {}).get("embedding_dim", EMBEDDING_DIM)
        if len(v) != dim:
            raise ValueError(f"embedding com {len(v)} posições; esperado {dim}")
        return v

    @model_validator(mode="after")
    def _id_composto(self) -> RetrievalDoc:
        if self.id != f"{self.species_id}:{self.dominio}":
            raise ValueError(f"_id deve ser '{self.species_id}:{self.dominio}'")
        return self
