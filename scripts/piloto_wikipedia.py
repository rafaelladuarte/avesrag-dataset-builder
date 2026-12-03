"""Piloto do b01 com a Wikipedia (planos/plano_wikipedia.md §3.3, W5). Não grava no banco.

Para cada espécie da calibração do assistant (`avaliacao/casos.yaml`, `uso: calibracao`):

1. WikiAves: a extração b01 que a produção já tem (`species_extractions`), sem chamar o LLM;
2. inglês: o b01 sobre a introdução e a descrição do artigo `en` (`raw_wikipedia`), com o
   system trocando só a fonte ("texto em inglês da Wikipedia");
3. tradução: o b01 sobre as mesmas seções traduzidas (`wikipedia_traducoes`).

As chamadas (síncronas) ficam em cache em `reports/wikipedia/cache_piloto.json`, pela
chave sha256(modelo, system, entrada, schema): rodar de novo não paga.

Saídas em `reports/wikipedia/`:
- `piloto.tsv`: uma linha por espécie × campo × valor, com quem trouxe o valor (wikiaves,
  ingles, traducao), se a ficha tem, se a ficha foi corrigida pela curadoria nesse campo e
  quantas descrições (pessoas e geradas) o citam;
- `piloto_resumo.tsv`: os números do §3.3 por espécie (conflitos das pessoas com a ficha
  que cada fonte resolveria, valores novos, valores contra a curadoria, valores confirmados
  pelas pessoas, evidências não encontradas, se o inglês fala de macho e fêmea); o total
  sai no terminal.

Uso (de dentro de avesrag-dataset-builder/):
    poetry run python scripts/piloto_wikipedia.py [--casos ../avesrag-assistant/avaliacao/casos.yaml]
        [--limite N] [--sem-chamar]
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import yaml

from avesrag_builder.core.regras_wikipedia import regras_wikipedia_padrao
from avesrag_builder.core.settings import get_settings
from avesrag_builder.core.vocabulario import vocabulario_padrao
from avesrag_builder.db.connection import get_db
from avesrag_builder.extract.contratos import SCHEMAS, contrato, normalizar_saida, schema_estrito
from avesrag_builder.extract.evidencias import nao_encontradas
from avesrag_builder.ingest.escopo import especies_com_nomes
from avesrag_builder.llm import fornecedor as criar_fornecedor
from avesrag_builder.llm.base import Pedido
from avesrag_builder.llm.prompts import carregar_prompts
from avesrag_builder.traducao import dividir_trechos, traducao_do_artigo

RAIZ = Path(__file__).resolve().parents[1]
SAIDA = RAIZ / "reports" / "wikipedia"
CASOS = RAIZ.parent / "avesrag-assistant" / "avaliacao" / "casos.yaml"
CACHE = SAIDA / "cache_piloto.json"

GRUPOS_B01 = ("introducao", "descricao")
CAMPOS = ("cores", "cores_por_parte", "marcas", "cauda")
FONTES = ("wikiaves", "ingles", "traducao")
FONTE_WIKIAVES = re.compile(r"um texto\s+em português da enciclopédia WikiAves")
SYSTEM_FONTE = {
    "ingles": "um texto em inglês da Wikipedia",
    "traducao": "um texto em português, traduzido da Wikipedia em inglês",
}
SEXO_EN = re.compile(r"\b(female|male|females|males|sexes|sexually dimorphic|dimorphism)\b", re.I)


# ---------------------------------------------------------------------------
# Entradas
# ---------------------------------------------------------------------------


def casos_da_calibracao(caminho: Path) -> dict[str, list[dict[str, Any]]]:
    casos = yaml.safe_load(caminho.read_text(encoding="utf-8"))["casos"]
    por_especie: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in casos:
        if c["uso"] == "calibracao":
            por_especie[c["esperada"]].append(c)
    return dict(sorted(por_especie.items()))


def artigo_da_especie(db: Any, nomes: tuple[str, ...]) -> dict[str, Any] | None:
    """O item do raw_wikipedia com artigo `en` e algum dos nomes científicos da espécie."""
    for d in db["raw_wikipedia"].find({"dados.nomes": {"$in": list(nomes)}}):
        if (d["dados"].get("artigos") or {}).get("en"):
            return d["dados"]
    return None


def _juntar(secoes: list[dict[str, Any]], campo_texto: str, campo_titulo: str) -> str:
    partes = []
    for s in secoes:
        titulo = s.get(campo_titulo)
        texto = (s.get(campo_texto) or "").strip()
        if texto:
            partes.append(f"{titulo}\n{texto}" if titulo else texto)
    return "\n\n".join(partes)


def textos_wikipedia(db: Any, dados: dict[str, Any], regras: Any) -> tuple[str, str | None]:
    """A introdução e a descrição em inglês e na tradução (None se a tradução falta)."""
    trechos = dividir_trechos(dados["artigos"]["en"].get("secoes") or [], regras)
    ingles = "\n\n".join(
        (f"{t.titulo}\n{t.texto}" if t.titulo else t.texto)
        for t in trechos
        if t.grupo in GRUPOS_B01
    )
    traduzidas = traducao_do_artigo(db, dados["qid"])
    if traduzidas is None:
        return ingles, None
    secoes = [s for s in traduzidas if s.get("grupo") in GRUPOS_B01]
    return ingles, _juntar(secoes, "texto_pt", "titulo_pt")


# ---------------------------------------------------------------------------
# b01
# ---------------------------------------------------------------------------


class B01:
    def __init__(self, settings: Any, chamar: bool):
        self.voc = vocabulario_padrao()
        self.prompt = next(
            p
            for p in carregar_prompts(settings.CONFIG_DIR / "prompts", self.voc, SCHEMAS)
            if p.id == "b01_aparencia"
        )
        self.modelo = self.prompt.modelo or settings.LLM_MODEL
        self.contrato = contrato(self.prompt.schema_nome, self.prompt.vocabulario, self.voc)
        self.schema = schema_estrito(self.contrato)
        self.system_base = self.prompt.render_system(self.voc)
        if len(FONTE_WIKIAVES.findall(self.system_base)) != 1:
            raise SystemExit("o system do b01 mudou: a troca da fonte não casa uma vez")
        self.cache: dict[str, Any] = (
            json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
        )
        self.fornecedor = criar_fornecedor(settings) if chamar else None
        self.preco = (settings.LLM_PRECO_ENTRADA, settings.LLM_PRECO_SAIDA)
        self.tokens = Counter()
        self.chamadas = 0

    def extrair(self, fonte: str, texto: str) -> dict[str, Any]:
        """{saida, evidencias_nao_encontradas, erro}; erro 'sem_cache' se não pode chamar."""
        system = FONTE_WIKIAVES.sub(SYSTEM_FONTE[fonte], self.system_base)
        entrada = self.prompt.render_entrada({"caracteristicas": texto})
        chave = hashlib.sha256(
            json.dumps(
                [self.modelo, system, entrada, self.schema], ensure_ascii=False, sort_keys=True
            ).encode()
        ).hexdigest()
        if chave not in self.cache:
            if self.fornecedor is None:
                return {"saida": {}, "evidencias_nao_encontradas": [], "erro": "sem_cache"}
            r = self.fornecedor.gerar(
                Pedido(
                    id=f"piloto:{fonte}:{chave[:12]}",
                    modelo=self.modelo,
                    system=system,
                    entrada=entrada,
                    schema=self.schema,
                    temperatura=self.prompt.temperatura,
                )
            )
            self.chamadas += 1
            self.tokens["entrada"] += r.tokens_entrada
            self.tokens["saida"] += r.tokens_saida
            self.cache[chave] = {"conteudo": r.conteudo, "erro": r.erro}
            CACHE.write_text(json.dumps(self.cache, ensure_ascii=False), encoding="utf-8")
        bruto = self.cache[chave]
        if bruto["erro"]:
            return {"saida": {}, "evidencias_nao_encontradas": [], "erro": bruto["erro"]}
        try:
            saida = self.contrato.model_validate(
                normalizar_saida(json.loads(bruto["conteudo"]))
            ).model_dump(mode="json")
        except Exception as e:  # noqa: BLE001 - relatório: o erro vira uma coluna
            return {"saida": {}, "evidencias_nao_encontradas": [], "erro": f"invalido: {e}"}
        return {"saida": saida, "evidencias_nao_encontradas": nao_encontradas(saida, texto)}

    @property
    def custo(self) -> float:
        return (self.tokens["entrada"] * self.preco[0] + self.tokens["saida"] * self.preco[1]) / 1e6


# ---------------------------------------------------------------------------
# Comparação
# ---------------------------------------------------------------------------


def _chave(campo: str, item: Any) -> str:
    if campo == "cores_por_parte":
        return f"{item['parte']}:{item['cor']}"
    return item["valor"] if isinstance(item, dict) else str(item)


def valores(atributos: dict[str, Any] | None) -> dict[str, set[str]]:
    """campo -> conjunto de valores (cores_por_parte como 'parte:cor')."""
    atributos = atributos or {}
    return {c: {_chave(c, i) for i in (atributos.get(c) or [])} for c in CAMPOS}


def _comprimento(saida: dict[str, Any]) -> str:
    c = saida.get("comprimento_cm")
    if not c:
        return ""
    return f"{c['min']:g}" if c["min"] == c["max"] else f"{c['min']:g}-{c['max']:g}"


def conflita(dito: set[str], ficha: set[str]) -> bool:
    """A regra do assistant (busca/pontuacao.py): numa lista, só conflita se nada bateu."""
    return bool(dito) and bool(ficha) and not (dito & ficha)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--casos", type=Path, default=CASOS)
    ap.add_argument("--limite", type=int, default=0, help="só as N primeiras espécies")
    ap.add_argument("--sem-chamar", action="store_true", help="só o que está em cache")
    args = ap.parse_args()

    settings = get_settings()
    db = get_db()
    regras = regras_wikipedia_padrao()
    SAIDA.mkdir(parents=True, exist_ok=True)
    casos = casos_da_calibracao(args.casos)
    if args.limite:
        casos = dict(list(casos.items())[: args.limite])
    nomes = {e.species_id: e.nomes for e in especies_com_nomes(db) if e.species_id in casos}
    b01 = B01(settings, chamar=not args.sem_chamar)

    linhas: list[dict[str, Any]] = []
    resumo: list[dict[str, Any]] = []
    for sid, casos_sp in casos.items():
        ficha = db["species"].find_one({"species_id": sid}) or {}
        nome_pt = ((ficha.get("nomes") or {}).get("pt") or [""])[0]
        prov = ficha.get("_prov") or {}
        curados = {
            c for c in CAMPOS if (prov.get(f"atributos.{c}") or {}).get("fonte") == "manual"
        }
        v_ficha = valores(ficha.get("atributos"))
        extr = db["species_extractions"].find_one({"_id": f"{sid}:b01_aparencia"}) or {}
        saidas: dict[str, dict[str, Any]] = {"wikiaves": extr.get("saida") or {}}
        evid_falta: dict[str, int] = {
            "wikiaves": len((extr.get("validacao") or {}).get("evidencias_nao_encontradas") or [])
        }
        erros: dict[str, str] = {}
        dados = artigo_da_especie(db, nomes.get(sid, ()))
        ingles = traducao = None
        if dados is None:
            erros["ingles"] = erros["traducao"] = "sem_artigo_en"
        else:
            ingles, traducao = textos_wikipedia(db, dados, regras)
            for fonte, texto in (("ingles", ingles), ("traducao", traducao)):
                if not texto:
                    erros[fonte] = "sem_texto" if texto == "" else "sem_traducao"
                    continue
                r = b01.extrair(fonte, texto)
                saidas[fonte] = r["saida"]
                evid_falta[fonte] = len(r["evidencias_nao_encontradas"])
                if r.get("erro"):
                    erros[fonte] = r["erro"]
        v_fonte = {f: valores(saidas.get(f)) for f in FONTES}

        pessoas: dict[str, Counter] = {c: Counter() for c in CAMPOS}
        geradas: dict[str, Counter] = {c: Counter() for c in CAMPOS}
        conflitos_pessoas = []  # (campo, dito) em conflito com a ficha
        for caso in casos_sp:
            alvo = geradas if caso.get("origem") == "llm" else pessoas
            dito = valores(caso.get("atributos"))
            for c in CAMPOS:
                alvo[c].update(dito[c])
                if caso.get("origem") != "llm" and conflita(dito[c], v_ficha[c]):
                    conflitos_pessoas.append((caso["id"], c, dito[c]))

        for c in CAMPOS:
            todos = set(v_ficha[c]) | set(pessoas[c]) | set(geradas[c])
            for f in FONTES:
                todos |= v_fonte[f][c]
            for valor in sorted(todos):
                linhas.append(
                    {
                        "species_id": sid,
                        "nome_pt": nome_pt,
                        "campo": c,
                        "valor": valor,
                        "ficha": int(valor in v_ficha[c]),
                        "curadoria": int(c in curados),
                        **{f: int(valor in v_fonte[f][c]) for f in FONTES},
                        "pessoas": pessoas[c][valor],
                        "geradas": geradas[c][valor],
                    }
                )
        linhas.append(
            {
                "species_id": sid,
                "nome_pt": nome_pt,
                "campo": "comprimento_cm",
                "valor": "",
                "ficha": (ficha.get("atributos") or {}).get("comprimento_cm") or "",
                "curadoria": int(
                    (prov.get("atributos.comprimento_cm") or {}).get("fonte") == "manual"
                ),
                **{f: _comprimento(saidas.get(f) or {}) for f in FONTES},
                "pessoas": "",
                "geradas": "",
            }
        )

        # Conflitos das pessoas com a ficha que a fonte resolveria (a fonte traz algum
        # valor dito pela pessoa naquele campo).
        resolvidos = {
            f: sum(1 for _, c, dito in conflitos_pessoas if dito & v_fonte[f][c]) for f in FONTES
        }
        novos = {
            f: sum(len(v_fonte[f][c] - v_ficha[c]) for c in CAMPOS) for f in ("ingles", "traducao")
        }
        contra_curadoria = {
            f: sum(len(v_fonte[f][c] - v_ficha[c]) for c in curados)
            for f in ("ingles", "traducao")
        }
        confirmados_pessoas = {
            f: sum(len(v_fonte[f][c] & set(pessoas[c])) for c in CAMPOS) for f in FONTES
        }
        resumo.append(
            {
                "species_id": sid,
                "nome_pt": nome_pt,
                "qid": (dados or {}).get("qid", ""),
                "casos_pessoas": sum(1 for x in casos_sp if x.get("origem") != "llm"),
                "casos_gerados": sum(1 for x in casos_sp if x.get("origem") == "llm"),
                "conflitos_pessoas": len(conflitos_pessoas),
                **{f"resolve_{f}": resolvidos[f] for f in FONTES},
                **{f"valores_{f}": sum(len(v) for v in v_fonte[f].values()) for f in FONTES},
                **{f"novos_{f}": novos[f] for f in novos},
                **{f"contra_curadoria_{f}": contra_curadoria[f] for f in contra_curadoria},
                **{f"pessoas_{f}": confirmados_pessoas[f] for f in FONTES},
                **{f"evid_falta_{f}": evid_falta.get(f, "") for f in FONTES},
                "sexos_en": int(bool(ingles and SEXO_EN.search(ingles))),
                "erros": "; ".join(f"{k}: {v}" for k, v in erros.items()),
                "conflitos": " | ".join(
                    f"{cid} {c}={','.join(sorted(d))}" for cid, c, d in conflitos_pessoas
                ),
            }
        )
        print(f"{sid}: {resumo[-1]['erros'] or 'ok'}", file=sys.stderr)

    with (SAIDA / "piloto.tsv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter="\t")
        w.writeheader()
        w.writerows(linhas)
    with (SAIDA / "piloto_resumo.tsv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(resumo[0]), delimiter="\t")
        w.writeheader()
        w.writerows(resumo)

    total = Counter()
    for r in resumo:
        for k, v in r.items():
            if isinstance(v, int):
                total[k] += v
    print(
        f"{len(resumo)} espécies; chamadas {b01.chamadas}, tokens {dict(b01.tokens)}, "
        f"custo ~US$ {b01.custo:.3f}\n"
        + "\n".join(f"  {k}: {v}" for k, v in total.items())
        + f"\nrelatórios: {SAIDA / 'piloto.tsv'}, {SAIDA / 'piloto_resumo.tsv'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
