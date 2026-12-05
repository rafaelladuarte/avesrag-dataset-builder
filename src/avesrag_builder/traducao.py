"""`traduzir`: raw_wikipedia (artigos em inglês) -> wikipedia_traducoes (b05).

Plano: planos/plano_wikipedia.md, etapa B. Para cada artigo `en` do `raw_wikipedia`,
traduz para o português todas as seções de texto: as que `config/wikipedia.yaml` põe em
`nao_traduzir` (citações e links) e as vazias ficam de fora. O artigo é dividido em
partes de até `traducao.caracteres_por_parte` caracteres (uma seção maior é cortada nos
parágrafos), e cada parte é um pedido e um documento:

    _id = "wikidata:<Q-id>:en:<parte>"
    {qid, lingua_origem, titulo_origem, url, revid, parte, partes, prompt, versao, modelo,
     input_hash, secoes: [{id, ordem, grupo, titulo_original, titulo_pt, texto_pt}],
     status, erro, tokens_entrada, tokens_saida, gerado_em}

A resposta precisa trazer um item por trecho, com o mesmo id, e cada trecho longo
traduzido com um tamanho dentro da faixa do YAML; senão a parte é refeita uma vez, por
chamada síncrona, e depois fica com erro. Nenhuma etapa lê essa collection ainda.

Idempotente como o `descrever-imagem`: o cache é o `input_hash` (modelo, system com o
glossário, entrada e schema) mais a `versao` do prompt, então uma edição do artigo na
Wikipedia (texto novo) ou do glossário pede a tradução de novo. Os pedidos vão pela API
de batch; o lote fica em `llm_batches` com `etapa: traduzir`.
"""

from __future__ import annotations

import csv
import json
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
from pymongo import ReplaceOne
from pymongo.database import Database

from avesrag_builder.core.escopo import escopo_padrao
from avesrag_builder.core.logging import get_logger
from avesrag_builder.core.models import LoteLLM, compute_source_hash
from avesrag_builder.core.regras_wikipedia import (
    NAO_TRADUZIR,
    ParametrosTraducao,
    RegrasWikipedia,
    regras_wikipedia_padrao,
)
from avesrag_builder.core.settings import Settings, get_settings
from avesrag_builder.core.vocabulario import Vocabulario, vocabulario_padrao
from avesrag_builder.db.collections import (
    LLM_BATCHES,
    RAW_WIKIPEDIA,
    SPECIES_REGISTRY,
    WIKIPEDIA_TRADUCOES,
)
from avesrag_builder.extract.contratos import SCHEMAS, contrato, schema_estrito
from avesrag_builder.ingest.escopo import EspecieEscopo, especies_com_nomes
from avesrag_builder.llm.base import Fornecedor, Pedido, Resposta
from avesrag_builder.llm.prompts import PROMPT_TRADUCAO, Prompt, carregar_prompt

log = get_logger(__name__)

ETAPA = "traduzir"
LINGUA = "en"
LOTES_ABERTOS = {"status": "enviado", "etapa": ETAPA}
LOTE_MONGO = 100
INTERVALO_S = 60
FATOR_SINCRONO = 2.0  # a chamada síncrona custa o dobro do preço de batch
# Como a parte foi traduzida (`metodo` no documento): num pedido só, ou um pedido por trecho
# (a reserva para as partes que o modelo devolve cortadas mesmo na nova tentativa).
POR_PARTE = "por_parte"
POR_TRECHO = "por_trecho"
PASTA_RELATORIO = "wikipedia"
# US$ por milhão de tokens na API de batch, por modelo (só para a estimativa do resumo);
# um modelo fora da tabela usa o LLM_PRECO_* do settings.
PRECOS_BATCH = {"gpt-4o-mini": (0.075, 0.30)}


# ---------------------------------------------------------------------------
# Artigo -> trechos -> partes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Trecho:
    id: str  # "<ordem>" ou, numa seção cortada nos parágrafos, "<ordem>.<pedaço>"
    ordem: int
    grupo: str
    titulo: str | None  # só no primeiro pedaço da seção
    texto: str


@dataclass(frozen=True)
class Artigo:
    qid: str
    titulo: str
    url: str | None
    revid: int | None
    trechos: tuple[Trecho, ...]
    nome_pt: str | None = None  # nome popular da espécie no registry, para a tradução usar


def _cortar_paragrafos(texto: str, limite: int) -> list[str]:
    """O texto em pedaços de até `limite` caracteres, sem cortar parágrafos (um parágrafo
    maior que o limite fica sozinho)."""
    pedacos: list[str] = []
    atual = ""
    for paragrafo in (p for p in texto.split("\n") if p.strip()):
        if atual and len(atual) + 1 + len(paragrafo) > limite:
            pedacos.append(atual)
            atual = paragrafo
        else:
            atual = f"{atual}\n{paragrafo}" if atual else paragrafo
    if atual:
        pedacos.append(atual)
    return pedacos


def dividir_trechos(secoes: list[dict[str, Any]], regras: RegrasWikipedia) -> list[Trecho]:
    """Os trechos a traduzir: as seções com texto, menos as de `nao_traduzir`."""
    limite = regras.traducao.caracteres_por_parte
    trechos = []
    for secao, grupo in zip(secoes, regras.grupos_das_secoes(secoes), strict=True):
        texto = (secao.get("texto") or "").strip()
        if grupo == NAO_TRADUZIR or not texto:
            continue
        pedacos = [texto] if len(texto) <= limite else _cortar_paragrafos(texto, limite)
        for i, pedaco in enumerate(pedacos):
            trechos.append(
                Trecho(
                    id=str(secao["ordem"]) if len(pedacos) == 1 else f"{secao['ordem']}.{i}",
                    ordem=secao["ordem"],
                    grupo=grupo,
                    titulo=secao.get("titulo") if i == 0 else None,
                    texto=pedaco,
                )
            )
    return trechos


def dividir_partes(trechos: list[Trecho], limite: int) -> list[list[Trecho]]:
    """Os trechos agrupados em ordem, cada parte com até `limite` caracteres."""
    partes: list[list[Trecho]] = []
    tamanho = 0
    for t in trechos:
        if partes and tamanho + len(t.texto) <= limite:
            partes[-1].append(t)
            tamanho += len(t.texto)
        else:
            partes.append([t])
            tamanho = len(t.texto)
    return partes


def _atributo_xml(valor: str) -> str:
    return valor.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def formatar_artigo(titulo: str, trechos: list[Trecho], nome_pt: str | None = None) -> str:
    """A entrada do b05: o artigo entre <artigo> e </artigo>, um <trecho> por trecho."""
    nome_attr = f' nome_pt="{_atributo_xml(nome_pt)}"' if nome_pt else ""
    linhas = [f'<artigo titulo="{_atributo_xml(titulo)}"{nome_attr}>']
    for t in trechos:
        titulo_attr = f' titulo="{_atributo_xml(t.titulo)}"' if t.titulo else ""
        linhas += [f'<trecho id="{t.id}"{titulo_attr}>', t.texto, "</trecho>"]
    linhas.append("</artigo>")
    return "\n".join(linhas)


# ---------------------------------------------------------------------------
# Pedido e resposta
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tarefa:
    artigo: Artigo
    parte: int
    partes: int
    trechos: tuple[Trecho, ...]
    prompt: Prompt
    modelo: str
    contrato: type[BaseModel]
    pedido: Pedido
    input_hash: str

    @property
    def doc_id(self) -> str:
        return f"wikidata:{self.artigo.qid}:{LINGUA}:{self.parte}"


def carregar_prompt_b05(settings: Settings, voc: Vocabulario) -> Prompt:
    caminho = settings.CONFIG_DIR / "prompts" / f"{PROMPT_TRADUCAO}.yaml"
    return carregar_prompt(caminho, voc, SCHEMAS)


def montar_tarefas(
    artigo: Artigo,
    prompt: Prompt,
    voc: Vocabulario,
    regras: RegrasWikipedia,
    settings: Settings,
) -> list[Tarefa]:
    modelo = prompt.modelo or settings.LLM_MODEL
    modelo_contrato = contrato(prompt.schema_nome, prompt.vocabulario, voc)
    schema = schema_estrito(modelo_contrato)
    system = prompt.render_system(voc, glossario=regras.glossario_para_prompt())
    partes = dividir_partes(list(artigo.trechos), regras.traducao.caracteres_por_parte)
    tarefas = []
    for i, trechos in enumerate(partes):
        texto = formatar_artigo(artigo.titulo, trechos, artigo.nome_pt)
        entrada = prompt.render_entrada({"artigo": texto})
        input_hash = compute_source_hash(
            {"modelo": modelo, "system": system, "entrada": entrada, "schema": schema}
        )
        tarefas.append(
            Tarefa(
                artigo=artigo,
                parte=i,
                partes=len(partes),
                trechos=tuple(trechos),
                prompt=prompt,
                modelo=modelo,
                contrato=modelo_contrato,
                pedido=Pedido(
                    id=f"{artigo.qid}:{LINGUA}:{i}:{input_hash[:12]}",
                    modelo=modelo,
                    system=system,
                    entrada=entrada,
                    schema=schema,
                    temperatura=prompt.temperatura,
                ),
                input_hash=input_hash,
            )
        )
    return tarefas


def subtarefa(t: Tarefa, trecho: Trecho) -> Tarefa:
    """A mesma tarefa com um trecho só (mesmo system, schema e modelo), para a reserva por
    trecho de `Tradutor._processar`. O documento continua sendo o da parte (`t`)."""
    texto = formatar_artigo(t.artigo.titulo, [trecho], t.artigo.nome_pt)
    entrada = t.prompt.render_entrada({"artigo": texto})
    input_hash = compute_source_hash(
        {
            "modelo": t.modelo,
            "system": t.pedido.system,
            "entrada": entrada,
            "schema": t.pedido.schema,
        }
    )
    return replace(
        t,
        trechos=(trecho,),
        pedido=replace(
            t.pedido,
            id=f"{t.artigo.qid}:{LINGUA}:{t.parte}:{trecho.id}:{input_hash[:12]}",
            entrada=entrada,
        ),
        input_hash=input_hash,
    )


def conferir(t: Tarefa, secoes: list[dict[str, Any]], params: ParametrosTraducao) -> str | None:
    """O motivo de recusa de uma tradução válida no contrato, ou None se ela serve."""
    esperados = [tr.id for tr in t.trechos]
    recebidos = [s["id"] for s in secoes]
    if recebidos != esperados:
        return f"ids {recebidos} diferentes dos trechos {esperados}"
    for tr, s in zip(t.trechos, secoes, strict=True):
        texto = s["texto_pt"].strip()
        if not texto:
            return f"trecho {tr.id}: texto vazio"
        if len(tr.texto) >= params.caracteres_para_conferir:
            razao = len(texto) / len(tr.texto)
            if not params.razao_minima <= razao <= params.razao_maxima:
                return (
                    f"trecho {tr.id}: {len(texto)} caracteres para {len(tr.texto)} "
                    f"no original (razão {razao:.2f})"
                )
    return None


def interpretar(
    t: Tarefa, r: Resposta, params: ParametrosTraducao
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Resposta válida -> (seções traduzidas, None); senão (None, motivo)."""
    if r.erro:
        return None, r.erro if r.erro.startswith("erro_api") else f"erro_api: {r.erro}"
    try:
        bruto = json.loads(r.conteudo or "")
    except json.JSONDecodeError as e:
        return None, f"invalido: JSON malformado ({e})"
    if not isinstance(bruto, dict):
        return None, "invalido: a saída não é um objeto JSON"
    try:
        saida = t.contrato.model_validate(bruto).model_dump(mode="json")
    except ValidationError as e:
        return None, "invalido: " + "; ".join(err["msg"] for err in e.errors()[:3])
    if motivo := conferir(t, saida["secoes"], params):
        return None, f"invalido: {motivo}"
    secoes = [
        {
            "id": tr.id,
            "ordem": tr.ordem,
            "grupo": tr.grupo,
            "titulo_original": tr.titulo,
            "titulo_pt": (s["titulo_pt"] or "").strip() or None,
            "texto_pt": s["texto_pt"].strip(),
        }
        for tr, s in zip(t.trechos, saida["secoes"], strict=True)
    ]
    return secoes, None


def documento(
    t: Tarefa,
    secoes: list[dict[str, Any]] | None,
    erro: str | None,
    tokens: tuple[int, int],
    agora: datetime,
    metodo: str = POR_PARTE,
) -> dict[str, Any]:
    return {
        "_id": t.doc_id,
        "qid": t.artigo.qid,
        "lingua_origem": LINGUA,
        "titulo_origem": t.artigo.titulo,
        "nome_pt": t.artigo.nome_pt,
        "url": t.artigo.url,
        "revid": t.artigo.revid,
        "parte": t.parte,
        "partes": t.partes,
        "prompt": t.prompt.id,
        "versao": t.prompt.versao,
        "modelo": t.modelo,
        "input_hash": t.input_hash,
        "trechos": [tr.id for tr in t.trechos],
        "caracteres_origem": sum(len(tr.texto) for tr in t.trechos),
        "secoes": secoes,
        "status": "ok" if secoes else "erro",
        "erro": erro,
        "metodo": metodo,
        "tokens_entrada": tokens[0],
        "tokens_saida": tokens[1],
        "gerado_em": agora,
    }


# ---------------------------------------------------------------------------
# Escopo
# ---------------------------------------------------------------------------


def nomes_populares(db: Database, especies: list[EspecieEscopo]) -> dict[str, str]:
    """nome científico -> nome popular em português (o `nome_comum` do registry)."""
    comum = {
        d["species_id"]: d["nome_comum"]
        for d in db[SPECIES_REGISTRY].find(
            {"species_id": {"$in": [e.species_id for e in especies]}},
            {"species_id": 1, "nome_comum": 1},
        )
        if d.get("nome_comum")
    }
    return {n: comum[e.species_id] for e in especies if e.species_id in comum for n in e.nomes}


def carregar_artigos(
    db: Database,
    regras: RegrasWikipedia,
    piloto: bool = False,
    limite: int = 0,
    qids: list[str] | None = None,
    geocodigos: list[str] | None = None,
) -> list[Artigo]:
    """Os artigos `en` do raw_wikipedia com algo a traduzir, em ordem de Q-id (o piloto:
    os itens com algum nome das espécies do piloto; `qids` restringe)."""
    filtro: dict[str, Any] = {f"dados.artigos.{LINGUA}": {"$type": "object"}}
    especies = especies_com_nomes(db, piloto, geocodigos)
    if piloto:
        filtro["dados.nomes"] = {"$in": sorted({n for e in especies for n in e.nomes})}
    nome_pt = nomes_populares(db, especies)
    if qids:
        filtro["_id"] = {"$in": [f"wikidata:{q}" for q in qids]}
    artigos = []
    projecao = {"dados.qid": 1, "dados.nomes": 1, f"dados.artigos.{LINGUA}": 1}
    for d in db[RAW_WIKIPEDIA].find(filtro, projecao):
        a = d["dados"]["artigos"][LINGUA]
        trechos = dividir_trechos(a.get("secoes") or [], regras)
        if not trechos:
            continue
        populares = {nome_pt[n] for n in d["dados"].get("nomes") or [] if n in nome_pt}
        artigos.append(
            Artigo(
                qid=d["dados"]["qid"],
                titulo=a["titulo"],
                url=a.get("url"),
                revid=a.get("revid"),
                trechos=tuple(trechos),
                # Um item de duas espécies (táxon antigo) fica sem nome: não há um certo.
                nome_pt=populares.pop() if len(populares) == 1 else None,
            )
        )
    artigos.sort(key=lambda a: (len(a.qid), a.qid))
    return artigos[:limite] if limite else artigos


# ---------------------------------------------------------------------------
# Execução
# ---------------------------------------------------------------------------


@dataclass
class Resultado:
    artigos: int = 0
    partes: int = 0
    cache: int = 0
    enviados: int = 0
    em_lote: int = 0  # pedidos em lote ainda não concluído
    retentativas: int = 0
    descartados: int = 0  # respostas de lote que não batem mais com a entrada atual
    lotes_enviados: list[str] = field(default_factory=list)
    lotes_coletados: list[str] = field(default_factory=list)
    lotes_em_andamento: list[str] = field(default_factory=list)
    contagem: Counter = field(default_factory=Counter)  # status final de cada parte
    por_trecho: int = 0  # partes salvas pela reserva de um pedido por trecho
    tokens_entrada: int = 0
    tokens_saida: int = 0
    custo_usd: float = 0.0
    relatorio: Path | None = None

    def linhas(self) -> list[str]:
        linhas = [
            f"traduzir: {self.artigos} artigos em {self.partes} partes; cache {self.cache}, "
            f"enviadas {self.enviados}, em lote {self.em_lote}, "
            f"retentativas {self.retentativas} ({self.por_trecho} salvas por trecho), "
            f"descartadas {self.descartados}",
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
            linhas.append("  rode `traduzir` de novo quando o lote terminar")
        if self.relatorio:
            linhas.append(f"  relatório: {self.relatorio}")
        return linhas


class Tradutor:
    def __init__(
        self,
        db: Database,
        fornecedor: Fornecedor,
        settings: Settings | None = None,
        vocabulario: Vocabulario | None = None,
        regras: RegrasWikipedia | None = None,
        intervalo_s: float = INTERVALO_S,
        dormir: Callable[[float], None] = time.sleep,
    ):
        self.db = db
        self.fornecedor = fornecedor
        self.settings = settings or get_settings()
        self.voc = vocabulario or vocabulario_padrao()
        self.regras = regras or regras_wikipedia_padrao()
        self.prompt = carregar_prompt_b05(self.settings, self.voc)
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
        for d in self.db[WIKIPEDIA_TRADUCOES].find(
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
            self.db[WIKIPEDIA_TRADUCOES].bulk_write(ops, ordered=False)

    def _apagar_partes_sobrando(self, tarefas: list[Tarefa]) -> None:
        """Um artigo que encolheu deixa partes antigas com número maior: elas saem."""
        for qid in {t.artigo.qid for t in tarefas}:
            partes = max(t.partes for t in tarefas if t.artigo.qid == qid)
            self.db[WIKIPEDIA_TRADUCOES].delete_many({"qid": qid, "parte": {"$gte": partes}})

    # -- respostas ------------------------------------------------------------

    def _processar(self, pares: list[tuple[Tarefa, Resposta]], fator: float) -> None:
        """Valida, refaz uma vez o que falhou (síncrono) e grava."""
        params = self.regras.traducao
        docs = []
        for t, r in pares:
            self._somar(r, fator)
            tokens = (r.tokens_entrada, r.tokens_saida)
            metodo = POR_PARTE
            secoes, erro = interpretar(t, r, params)
            if secoes is None:
                log.warning(f"{t.doc_id}: {erro}; tentando de novo")
                self.resultado.retentativas += 1
                r2 = self.fornecedor.gerar(t.pedido)
                self._somar(r2, FATOR_SINCRONO)
                tokens = (tokens[0] + r2.tokens_entrada, tokens[1] + r2.tokens_saida)
                secoes, erro2 = interpretar(t, r2, params)
                if secoes is None and len(t.trechos) > 1:
                    log.warning(f"{t.doc_id}: {erro2}; traduzindo um trecho por vez")
                    secoes, erro2, extra = self._por_trecho(t)
                    tokens = (tokens[0] + extra[0], tokens[1] + extra[1])
                    metodo = POR_TRECHO
                if secoes is None:
                    log.error(f"{t.doc_id}: {erro2}")
                    erro = erro2 or erro
            docs.append(
                documento(t, secoes, None if secoes else erro, tokens, datetime.now(UTC), metodo)
            )
        self._gravar(docs)

    def _por_trecho(
        self, t: Tarefa
    ) -> tuple[list[dict[str, Any]] | None, str | None, tuple[int, int]]:
        """Reserva para uma parte que volta cortada duas vezes: um pedido síncrono por trecho
        (sem nova tentativa). Só serve se todos os trechos passarem na conferência."""
        params = self.regras.traducao
        secoes: list[dict[str, Any]] = []
        entrada = saida = 0
        for trecho in t.trechos:
            sub = subtarefa(t, trecho)
            r = self.fornecedor.gerar(sub.pedido)
            self._somar(r, FATOR_SINCRONO)
            entrada, saida = entrada + r.tokens_entrada, saida + r.tokens_saida
            parcial, erro = interpretar(sub, r, params)
            if parcial is None:
                return None, f"por trecho, {erro}", (entrada, saida)
            secoes += parcial
        self.resultado.por_trecho += 1
        return secoes, None, (entrada, saida)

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

    def executar(
        self,
        piloto: bool = False,
        limite: int = 0,
        refazer: bool = False,
        qids: list[str] | None = None,
        esperar: bool = True,
        sincrono: bool = False,
    ) -> Resultado:
        res = self.resultado
        artigos = carregar_artigos(
            self.db, self.regras, piloto, limite, qids, escopo_padrao(self.settings).geocodigos
        )
        if not artigos:
            raise ValueError(
                "nenhum artigo em inglês a traduzir no escopo: rode `ingest wikipedia` antes"
            )
        lista = [
            t
            for a in artigos
            for t in montar_tarefas(a, self.prompt, self.voc, self.regras, self.settings)
        ]
        tarefas = {t.pedido.id: t for t in lista}
        res.artigos, res.partes = len(artigos), len(lista)
        self._apagar_partes_sobrando(lista)

        # Os lotes abertos vêm antes do cache: uma resposta já paga não se perde.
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

    # -- relatório ------------------------------------------------------------

    def _relatorio(self, tarefas: list[Tarefa]) -> Path:
        """reports/wikipedia/traducao.tsv (uma linha por parte) e traducao_descricao.tsv (o
        original e a tradução das seções de descrição, lado a lado, para a revisão)."""
        docs = {
            d["_id"]: d
            for d in self.db[WIKIPEDIA_TRADUCOES].find(
                {"_id": {"$in": [t.doc_id for t in tarefas]}}
            )
        }
        pasta = Path(self.settings.REPORTS_DIR) / PASTA_RELATORIO
        pasta.mkdir(parents=True, exist_ok=True)
        caminho = pasta / "traducao.tsv"
        lado_a_lado = []
        with open(caminho, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, delimiter="\t", lineterminator="\n")
            w.writerow(
                ["qid", "titulo", "parte", "status", "caracteres_en", "caracteres_pt", "erro"]
            )
            for t in tarefas:
                d = docs.get(t.doc_id)
                atual = d is not None and d.get("input_hash") == t.input_hash
                status = d["status"] if atual else "pendente"
                self.resultado.contagem[status] += 1
                secoes = (d.get("secoes") or []) if atual else []
                w.writerow(
                    [
                        t.artigo.qid,
                        t.artigo.titulo,
                        f"{t.parte + 1}/{t.partes}",
                        status,
                        sum(len(tr.texto) for tr in t.trechos),
                        sum(len(s["texto_pt"]) for s in secoes),
                        (d.get("erro") or "") if atual else "",
                    ]
                )
                originais = {tr.id: tr for tr in t.trechos}
                for s in secoes:
                    if s["grupo"] == "descricao":
                        tr = originais[s["id"]]
                        lado_a_lado.append(
                            [
                                t.artigo.qid,
                                t.artigo.titulo,
                                tr.titulo or "",
                                tr.texto,
                                s["texto_pt"],
                            ]
                        )
        with open(pasta / "traducao_descricao.tsv", "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, delimiter="\t", lineterminator="\n")
            w.writerow(["qid", "titulo", "secao", "en", "pt"])
            w.writerows(lado_a_lado)
        return caminho


def executar(
    db: Database,
    fornecedor: Fornecedor,
    settings: Settings | None = None,
    **opcoes: Any,
) -> Resultado:
    return Tradutor(db, fornecedor, settings).executar(**opcoes)


def traducao_do_artigo(db: Database, qid: str) -> list[dict[str, Any]] | None:
    """As seções traduzidas de um artigo, na ordem, juntando as partes; None se faltar
    alguma parte ou alguma estiver com erro."""
    docs = sorted(
        db[WIKIPEDIA_TRADUCOES].find({"qid": qid, "lingua_origem": LINGUA}),
        key=lambda d: d["parte"],
    )
    if not docs or len(docs) != docs[0]["partes"] or any(d["status"] != "ok" for d in docs):
        return None
    return [s for d in docs for s in d["secoes"]]
