"""`descrever-imagem`: species (ilustração do Bird Album) -> species_image_descriptions.

Para cada ficha com `midia.ilustracao`, manda a imagem ao LLM com o prompt
`b04_descricao_imagem` e guarda uma frase de descrição visual (porte, barriga e
peito, dorso e asas, garganta, cabeça e bico). Só para avaliação: nenhuma outra
etapa lê essa collection, e nada entra na ficha, na busca nem no embedding.

Como o `extract`, é idempotente: a chave do cache é o `input_hash` (modelo,
system, entrada, schema e URL da imagem, que é fixa pelo commit do Bird Album)
mais a `versao` do prompt. Os pedidos vão pela API de batch (metade do preço):
o lote é gravado em `llm_batches` com `etapa: descrever-imagem` antes de esperar,
e a próxima execução o coleta se o processo cair (o `extract` ignora esses
lotes). Uma resposta inválida é refeita uma vez, por chamada síncrona;
`--sincrono` dispensa o lote (para conferir uma espécie).
"""

from __future__ import annotations

import csv
import json
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
from pymongo import ReplaceOne
from pymongo.database import Database

from avesrag_builder.core.logging import get_logger
from avesrag_builder.core.models import LoteLLM, compute_source_hash
from avesrag_builder.core.settings import Settings, get_settings
from avesrag_builder.core.vocabulario import Vocabulario, vocabulario_padrao
from avesrag_builder.db.collections import LLM_BATCHES, SPECIES, SPECIES_IMAGE_DESCRIPTIONS
from avesrag_builder.extract.contratos import SCHEMAS, contrato, schema_estrito
from avesrag_builder.llm.base import Fornecedor, Pedido, Resposta
from avesrag_builder.llm.prompts import PROMPT_DESCRICAO_IMAGEM, Prompt, carregar_prompt
from avesrag_builder.resolve.registry import especies_do_piloto

log = get_logger(__name__)

FONTE_IMAGEM = "birdalbum"
ETAPA = "descrever-imagem"
LOTES_ABERTOS = {"status": "enviado", "etapa": ETAPA}
LOTE_MONGO = 100
INTERVALO_S = 60
FATOR_SINCRONO = 2.0  # a chamada síncrona custa o dobro do preço de batch
RELATORIO = "descricao_imagem.tsv"
# US$ por milhão de tokens na API de batch, por modelo (só para a estimativa do resumo);
# um modelo fora da tabela usa o LLM_PRECO_* do settings.
PRECOS_BATCH = {"gpt-4o-mini": (0.075, 0.30)}


@dataclass(frozen=True)
class Especie:
    """O que a etapa lê de cada ficha."""

    species_id: str
    nome: str
    ilustracao: dict[str, Any]  # midia.ilustracao da ficha


@dataclass(frozen=True)
class Tarefa:
    especie: Especie
    prompt: Prompt
    modelo: str
    contrato: type[BaseModel]
    pedido: Pedido
    input_hash: str

    @property
    def doc_id(self) -> str:
        return f"{self.especie.species_id}:{self.prompt.id}:{FONTE_IMAGEM}"


def carregar_prompt_b04(settings: Settings, voc: Vocabulario) -> Prompt:
    caminho = settings.CONFIG_DIR / "prompts" / f"{PROMPT_DESCRICAO_IMAGEM}.yaml"
    return carregar_prompt(caminho, voc, SCHEMAS)


def montar_tarefa(especie: Especie, prompt: Prompt, voc: Vocabulario, settings: Settings) -> Tarefa:
    modelo = prompt.modelo or settings.LLM_MODEL
    modelo_contrato = contrato(prompt.schema_nome, prompt.vocabulario, voc)
    schema = schema_estrito(modelo_contrato)
    system = prompt.render_system(voc)
    entrada = prompt.render_entrada({})
    url = especie.ilustracao["url"]
    input_hash = compute_source_hash(
        {
            "modelo": modelo,
            "system": system,
            "entrada": entrada,
            "schema": schema,
            "imagens": [url],
            "detalhe_imagem": prompt.detalhe_imagem,
        }
    )
    return Tarefa(
        especie=especie,
        prompt=prompt,
        modelo=modelo,
        contrato=modelo_contrato,
        pedido=Pedido(
            id=f"{especie.species_id}:{prompt.id}:{input_hash[:12]}",
            modelo=modelo,
            system=system,
            entrada=entrada,
            schema=schema,
            temperatura=prompt.temperatura,
            imagens=(url,),
            detalhe_imagem=prompt.detalhe_imagem,
        ),
        input_hash=input_hash,
    )


def interpretar(t: Tarefa, r: Resposta) -> tuple[dict[str, Any] | None, str | None]:
    """Resposta válida -> (saída validada, None); senão (None, motivo)."""
    if r.erro:
        return None, r.erro if r.erro.startswith("erro_api") else f"erro_api: {r.erro}"
    try:
        bruto = json.loads(r.conteudo or "")
    except json.JSONDecodeError as e:
        return None, f"invalido: JSON malformado ({e})"
    if not isinstance(bruto, dict):
        return None, "invalido: a saída não é um objeto JSON"
    try:
        saida = t.contrato.model_validate(bruto)
    except ValidationError as e:
        return None, "invalido: " + "; ".join(err["msg"] for err in e.errors()[:3])
    return saida.model_dump(mode="json"), None


def documento(
    t: Tarefa,
    saida: dict[str, Any] | None,
    erro: str | None,
    tokens: tuple[int, int],
    agora: datetime,
) -> dict[str, Any]:
    il = t.especie.ilustracao
    return {
        "_id": t.doc_id,
        "species_id": t.especie.species_id,
        "prompt": t.prompt.id,
        "versao": t.prompt.versao,
        "modelo": t.modelo,
        "input_hash": t.input_hash,
        "imagem": {
            "url": il["url"],
            "fonte": FONTE_IMAGEM,
            "referencia": il.get("referencia"),
            "credito": il.get("credito"),
            "licenca": il.get("licenca"),
            "detalhe": t.prompt.detalhe_imagem,
        },
        "descricao": (saida or {}).get("descricao"),
        "status": "ok" if saida else "erro",
        "erro": erro,
        "tokens_entrada": tokens[0],
        "tokens_saida": tokens[1],
        "gerado_em": agora,
    }


def carregar_especies(
    db: Database, piloto: bool, limite: int = 0, especies: list[str] | None = None
) -> list[Especie]:
    """Fichas com ilustração, em ordem de `species_id` (o piloto, ou todas; `especies`
    restringe a uma lista de `species_id`)."""
    filtro: dict[str, Any] = {"midia.ilustracao.url": {"$exists": True}}
    ids = set(especies_do_piloto(db)) if piloto else None
    if especies:
        ids = set(especies) if ids is None else ids & set(especies)
    if ids is not None:
        filtro["species_id"] = {"$in": sorted(ids)}
    projecao = {"species_id": 1, "nomes.pt": 1, "midia.ilustracao": 1}
    docs = db[SPECIES].find(filtro, projecao)
    especies = sorted(
        (
            Especie(
                species_id=d["species_id"],
                nome=((d.get("nomes") or {}).get("pt") or [""])[0],
                ilustracao=d["midia"]["ilustracao"],
            )
            for d in docs
        ),
        key=lambda e: e.species_id,
    )
    return especies[:limite] if limite else especies


@dataclass
class Resultado:
    especies: int = 0
    cache: int = 0
    enviados: int = 0
    em_lote: int = 0  # pedidos em lote ainda não concluído
    retentativas: int = 0
    descartados: int = 0  # respostas de lote que não batem mais com a entrada atual
    lotes_enviados: list[str] = field(default_factory=list)
    lotes_coletados: list[str] = field(default_factory=list)
    lotes_em_andamento: list[str] = field(default_factory=list)
    contagem: Counter = field(default_factory=Counter)  # status final de cada espécie
    tokens_entrada: int = 0
    tokens_saida: int = 0
    custo_usd: float = 0.0
    relatorio: Path | None = None

    def linhas(self) -> list[str]:
        linhas = [
            f"descrever-imagem: {self.especies} espécies com ilustração; cache {self.cache}, "
            f"enviadas {self.enviados}, em lote {self.em_lote}, "
            f"retentativas {self.retentativas}, descartadas {self.descartados}",
            f"  status: {self.contagem['ok']} ok, {self.contagem['erro']} com erro, "
            f"{self.contagem['pendente']} pendentes",
            f"  tokens: entrada {self.tokens_entrada}, saída {self.tokens_saida}; "
            f"custo estimado US$ {self.custo_usd:.4f}",
        ]
        if self.lotes_enviados or self.lotes_coletados or self.lotes_em_andamento:
            linhas.append(
                f"  lotes: enviados {self.lotes_enviados}, coletados {self.lotes_coletados}, "
                f"em andamento {self.lotes_em_andamento}"
            )
        if self.lotes_em_andamento:
            linhas.append("  rode `descrever-imagem` de novo quando o lote terminar")
        if self.relatorio:
            linhas.append(f"  relatório: {self.relatorio}")
        return linhas


class Descritor:
    def __init__(
        self,
        db: Database,
        fornecedor: Fornecedor,
        settings: Settings | None = None,
        vocabulario: Vocabulario | None = None,
        intervalo_s: float = INTERVALO_S,
        dormir: Callable[[float], None] = time.sleep,
    ):
        self.db = db
        self.fornecedor = fornecedor
        self.settings = settings or get_settings()
        self.voc = vocabulario or vocabulario_padrao()
        self.prompt = carregar_prompt_b04(self.settings, self.voc)
        modelo = self.prompt.modelo or self.settings.LLM_MODEL
        self.preco = PRECOS_BATCH.get(
            modelo, (self.settings.LLM_PRECO_ENTRADA, self.settings.LLM_PRECO_SAIDA)
        )
        self.intervalo_s = intervalo_s
        self.dormir = dormir
        self.resultado = Resultado()

    def _somar(self, r: Resposta, fator: float) -> None:
        res = self.resultado
        res.tokens_entrada += r.tokens_entrada
        res.tokens_saida += r.tokens_saida
        res.custo_usd += (
            fator * (r.tokens_entrada * self.preco[0] + r.tokens_saida * self.preco[1]) / 1e6
        )

    def _em_cache(self, tarefas: list[Tarefa]) -> set[str]:
        por_id = {t.doc_id: t for t in tarefas}
        atuais = set()
        for d in self.db[SPECIES_IMAGE_DESCRIPTIONS].find(
            {"_id": {"$in": list(por_id)}}, {"input_hash": 1, "versao": 1, "status": 1}
        ):
            t = por_id[d["_id"]]
            if (
                d.get("status") == "ok"
                and d.get("input_hash") == t.input_hash
                and d.get("versao") == t.prompt.versao
            ):
                atuais.add(t.doc_id)
        return atuais

    def _gravar(self, docs: list[dict[str, Any]]) -> None:
        for i in range(0, len(docs), LOTE_MONGO):
            ops = [ReplaceOne({"_id": d["_id"]}, d, upsert=True) for d in docs[i : i + LOTE_MONGO]]
            self.db[SPECIES_IMAGE_DESCRIPTIONS].bulk_write(ops, ordered=False)

    # -- respostas ------------------------------------------------------------

    def _processar(self, pares: list[tuple[Tarefa, Resposta]], fator: float) -> None:
        """Valida, refaz uma vez o que falhou (síncrono) e grava."""
        docs = []
        for t, r in pares:
            self._somar(r, fator)
            tokens = (r.tokens_entrada, r.tokens_saida)
            saida, erro = interpretar(t, r)
            if saida is None:
                log.warning(f"{t.doc_id}: {erro}; tentando de novo")
                self.resultado.retentativas += 1
                r2 = self.fornecedor.gerar(t.pedido)
                self._somar(r2, FATOR_SINCRONO)
                tokens = (tokens[0] + r2.tokens_entrada, tokens[1] + r2.tokens_saida)
                saida, erro2 = interpretar(t, r2)
                if saida is None:
                    log.error(f"{t.doc_id}: {erro2}")
                    erro = erro2 or erro
            docs.append(documento(t, saida, None if saida else erro, tokens, datetime.now(UTC)))
        self._gravar(docs)

    # -- lotes ----------------------------------------------------------------

    def _esperar(self, lote_id: str) -> str:
        while True:
            situacao = self.fornecedor.situacao_lote(lote_id)
            log.info(f"lote {lote_id}: {situacao.detalhe or situacao.status}")
            if situacao.status != "em_andamento":
                return situacao.status
            self.dormir(self.intervalo_s)

    def _coletar(self, lote: dict[str, Any], status: str, tarefas: dict[str, Tarefa]) -> None:
        col = self.db[LLM_BATCHES]
        if status == "falhou":
            col.update_one(
                {"_id": lote["_id"]},
                {"$set": {"status": "falhou", "atualizado_em": datetime.now(UTC)}},
            )
            log.error(f"lote {lote['_id']} falhou; os pedidos voltam a ser pendentes")
            return
        respostas = {r.id: r for r in self.fornecedor.resultados_lote(lote["_id"])}
        pares = []
        for pid in lote["pedidos"]:
            t = tarefas.get(pid)
            if t is None:  # fora do escopo desta execução ou a entrada mudou desde o envio
                self.resultado.descartados += 1
                continue
            pares.append(
                (t, respostas.get(pid) or Resposta(id=pid, erro="erro_api: sem resposta no lote"))
            )
        self._processar(pares, fator=1.0)
        col.update_one(
            {"_id": lote["_id"]},
            {"$set": {"status": "coletado", "atualizado_em": datetime.now(UTC)}},
        )
        self.resultado.lotes_coletados.append(lote["_id"])

    def _lotes_abertos(self, tarefas: dict[str, Tarefa], esperar: bool) -> set[str]:
        """Coleta os lotes enviados antes; devolve os custom_id ainda em andamento."""
        em_andamento: set[str] = set()
        for lote in list(self.db[LLM_BATCHES].find(LOTES_ABERTOS)):
            situacao = self.fornecedor.situacao_lote(lote["_id"])
            status = situacao.status
            if status == "em_andamento" and esperar:
                status = self._esperar(lote["_id"])
            if status == "em_andamento":
                log.info(f"lote {lote['_id']} ainda em andamento ({situacao.detalhe})")
                em_andamento.update(lote["pedidos"])
                self.resultado.lotes_em_andamento.append(lote["_id"])
                continue
            self._coletar(lote, status, tarefas)
        return em_andamento

    def _enviar(self, pendentes: list[Tarefa], tarefas: dict[str, Tarefa], esperar: bool) -> None:
        lote_id = self.fornecedor.enviar_lote([t.pedido for t in pendentes])
        lote = LoteLLM(
            id=lote_id,
            fornecedor=self.fornecedor.nome,
            pedidos=[t.pedido.id for t in pendentes],
            etapa=ETAPA,
            criado_em=datetime.now(UTC),
        )
        self.db[LLM_BATCHES].insert_one(lote.to_mongo())
        self.resultado.lotes_enviados.append(lote_id)
        log.info(f"lote {lote_id} enviado com {len(pendentes)} pedidos")
        if not esperar:
            self.resultado.lotes_em_andamento.append(lote_id)
            self.resultado.em_lote += len(pendentes)
            return
        self._coletar(lote.to_mongo(), self._esperar(lote_id), tarefas)

    # -- execução -------------------------------------------------------------

    def executar(
        self,
        piloto: bool = False,
        limite: int = 0,
        refazer: bool = False,
        especies: list[str] | None = None,
        esperar: bool = True,
        sincrono: bool = False,
    ) -> Resultado:
        res = self.resultado
        fichas = carregar_especies(self.db, piloto, limite, especies)
        if not fichas:
            raise ValueError("nenhuma ficha com ilustração no escopo: rode `fuse` antes")
        lista = [montar_tarefa(e, self.prompt, self.voc, self.settings) for e in fichas]
        tarefas = {t.pedido.id: t for t in lista}
        res.especies = len(lista)

        # Os lotes abertos vêm antes do cache: uma resposta já paga não se perde. Uma resposta
        # de espécie fora do escopo desta execução (ex.: `--limite` menor) é descartada.
        em_andamento = self._lotes_abertos(tarefas, esperar)

        cache = set() if refazer else self._em_cache(lista)
        res.cache = len(cache)
        pendentes = [t for t in lista if t.doc_id not in cache and t.pedido.id not in em_andamento]
        res.em_lote = len(em_andamento & set(tarefas))
        res.enviados = len(pendentes)
        if pendentes and sincrono:
            log.info(f"{len(pendentes)} pedidos síncronos")
            self._processar(
                [(t, self.fornecedor.gerar(t.pedido)) for t in pendentes], FATOR_SINCRONO
            )
        elif pendentes:
            self._enviar(pendentes, tarefas, esperar)
        else:
            log.info("0 pendentes: nada a enviar ao LLM")

        res.relatorio = self._relatorio(lista)
        return res

    def _relatorio(self, tarefas: list[Tarefa]) -> Path:
        """reports/descricao_imagem.tsv: uma linha por espécie do escopo, para a revisão."""
        docs = {
            d["_id"]: d
            for d in self.db[SPECIES_IMAGE_DESCRIPTIONS].find(
                {"_id": {"$in": [t.doc_id for t in tarefas]}}
            )
        }
        caminho = Path(self.settings.REPORTS_DIR) / RELATORIO
        caminho.parent.mkdir(parents=True, exist_ok=True)
        with open(caminho, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, delimiter="\t", lineterminator="\n")
            w.writerow(
                [
                    "species_id",
                    "nome",
                    "referencia",
                    "status",
                    "descricao",
                    "erro",
                    "imagem",
                ]
            )
            for t in tarefas:
                d = docs.get(t.doc_id)
                atual = d is not None and d.get("input_hash") == t.input_hash
                status = d["status"] if atual else "pendente"
                self.resultado.contagem[status] += 1
                w.writerow(
                    [
                        t.especie.species_id,
                        t.especie.nome,
                        t.especie.ilustracao.get("referencia") or "",
                        status,
                        (d.get("descricao") or "") if atual else "",
                        (d.get("erro") or "") if atual else "",
                        t.especie.ilustracao["url"],
                    ]
                )
        return caminho


def executar(
    db: Database,
    fornecedor: Fornecedor,
    settings: Settings | None = None,
    **opcoes: Any,
) -> Resultado:
    return Descritor(db, fornecedor, settings).executar(**opcoes)
