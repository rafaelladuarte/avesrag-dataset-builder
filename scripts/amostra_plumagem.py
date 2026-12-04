"""Amostra de 30 espécies para a revisão da plumagem por sexo (K1, planos/plano_ciclo3b.md).

Não chama o LLM nem grava no banco. As 30 espécies:

1. `piloto_wikipedia`: as 20 da calibração cujo artigo em inglês fala de macho, fêmea ou
   dimorfismo (`reports/wikipedia/piloto_resumo.tsv`, coluna `sexos_en`);
2. `sem_referencia`: as extrações do `b01` 3.0 com a fêmea e sem as cores de referência;
3. `fronteira`: textos que dizem que só o macho tem um traço, e a extração sem `femea`;
4. `sorteio`: o resto até 30, sorteado (semente fixa) entre as fichas com `femea`.

Para cada uma: a ficha (referência e fêmea, com a origem de cada campo), a extração com as
evidências, o "Características" do WikiAves e as frases do artigo em inglês sobre macho e
fêmea. Saídas em `reports/ciclo3b/`:
- `amostra_k1.md`: para ler;
- `amostra_k1.html`: a tela da revisão (sem servidor; as marcações ficam no navegador e o
  botão "Baixar TSV" grava a `amostra_k1.tsv` preenchida), montada de `amostra_plumagem.html`;
- `amostra_k1.tsv`: uma linha por espécie, com as colunas `referencia_ok`, `femea_ok` e
  `nota` em branco, para a revisão.

Uso (de dentro de avesrag-dataset-builder/):
    poetry run python scripts/amostra_plumagem.py [--semente 0]
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sys
from pathlib import Path
from typing import Any

from avesrag_builder.core.regras_wikipedia import regras_wikipedia_padrao
from avesrag_builder.db.connection import get_db
from avesrag_builder.extract.pipeline import carregar_textos
from avesrag_builder.ingest.escopo import especies_com_nomes
from avesrag_builder.traducao import dividir_trechos

RAIZ = Path(__file__).resolve().parents[1]
RESUMO_PILOTO = RAIZ / "reports" / "wikipedia" / "piloto_resumo.tsv"
SAIDA = RAIZ / "reports" / "ciclo3b"
MODELO_HTML = Path(__file__).with_name("amostra_plumagem.html")
TAMANHO = 30
FRONTEIRA = ("sp_alipiopsitta_xanthops", "sp_antrostomus_rufus")
CAMPOS = ("cores", "cores_por_parte", "marcas")
SEXO_EN = re.compile(r"\b(female|male|females|males|sexes|sexually dimorphic|dimorphism)\b", re.I)
FRASE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")


def do_piloto() -> list[str]:
    with RESUMO_PILOTO.open(encoding="utf-8") as fh:
        return [r["species_id"] for r in csv.DictReader(fh, delimiter="\t") if r["sexos_en"] == "1"]


def escolher(db: Any, semente: int) -> list[tuple[str, str]]:
    extr = {
        d["species_id"]: d["saida"]
        for d in db.species_extractions.find({"prompt": "b01_aparencia"})
    }
    grupos: list[tuple[str, str]] = [(s, "piloto_wikipedia") for s in do_piloto()]
    sem_ref = sorted(s for s, o in extr.items() if o.get("femea_cores") and not o.get("cores"))
    grupos += [(s, "sem_referencia") for s in sem_ref]
    grupos += [(s, "fronteira") for s in FRONTEIRA]
    vistas = {s for s, _ in grupos}
    dimorficas = sorted(
        d["species_id"]
        for d in db.species.find({"atributos.femea": {"$exists": True}}, {"species_id": 1})
        if d["species_id"] not in vistas
    )
    falta = max(0, TAMANHO - len(grupos))
    grupos += [(s, "sorteio") for s in random.Random(semente).sample(dimorficas, falta)]
    return grupos


def _fmt(campo: str, valor: Any) -> str:
    if not valor:
        return "—"
    if campo == "cores_por_parte":
        return ", ".join(f"{x['parte']}:{x['cor']}" for x in valor)
    return ", ".join(valor)


def _itens_extr(itens: Any) -> list[tuple[str, str]]:
    return [
        (f"{i['parte']}:{i['cor']}" if "parte" in i else i["valor"], i.get("evidencia", ""))
        for i in itens or []
    ]


def _fmt_extr(itens: Any) -> list[str]:
    return [f'{v} ("{e}")' for v, e in _itens_extr(itens)]


def frases_en(db: Any, nomes: tuple[str, ...], regras: Any) -> list[str]:
    for d in db["raw_wikipedia"].find({"dados.nomes": {"$in": list(nomes)}}):
        en = ((d["dados"].get("artigos") or {}).get("en")) or {}
        if not en:
            continue
        trechos = dividir_trechos(en.get("secoes") or [], regras)
        texto = " ".join(t.texto for t in trechos if t.grupo in ("introducao", "descricao"))
        return [f.strip() for f in FRASE.split(texto) if SEXO_EN.search(f)]
    return []


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--semente", type=int, default=0)
    args = ap.parse_args()

    db = get_db()
    regras = regras_wikipedia_padrao()
    escolhidas = escolher(db, args.semente)
    ids = [s for s, _ in escolhidas]
    textos = carregar_textos(db, ids)
    nomes = {e.species_id: e.nomes for e in especies_com_nomes(db) if e.species_id in ids}

    md = [
        "# Amostra K1: plumagem por sexo (ciclo 3b)",
        "",
        f"{len(escolhidas)} espécies. Referência = macho adulto, ou a ave quando os sexos são "
        "iguais. Origem `manual` = correção da curadoria (vale para a referência). "
        "Revisão na `amostra_k1.tsv`.",
        "",
    ]
    linhas = []
    dados: list[dict[str, Any]] = []
    for n, (sid, grupo) in enumerate(escolhidas, 1):
        ficha = db.species.find_one({"species_id": sid}) or {}
        at = ficha.get("atributos") or {}
        prov = ficha.get("_prov") or {}
        fem = at.get("femea") or {}
        saida = (db.species_extractions.find_one({"_id": f"{sid}:b01_aparencia"}) or {}).get(
            "saida"
        ) or {}
        nome_pt = ((ficha.get("nomes") or {}).get("pt") or [""])[0]
        cient = ficha.get("nome_cientifico", "")

        md += [f"## {n}. {nome_pt} (*{cient}*), `{sid}`", "", f"Grupo: `{grupo}`", ""]
        md += ["| | Referência (macho ou única) | Fêmea |", "|---|---|---|"]
        for c in CAMPOS:
            origem = (prov.get(f"atributos.{c}") or {}).get("fonte", "")
            md.append(
                f"| {c} | {_fmt(c, at.get(c))} {f'*({origem})*' if origem else ''} "
                f"| {_fmt(c, fem.get(c))} |"
            )
        md.append("")
        md.append("**Extração (`b01` 3.0):**")
        md.append("")
        for c in CAMPOS:
            for pref, rot in (("", "ref"), ("femea_", "fêmea")):
                itens = _fmt_extr(saida.get(pref + c))
                if itens:
                    md.append(f"- {rot} · {c}: " + "; ".join(itens))
        md += ["", "**WikiAves, Características:**", ""]
        md.append(
            "> " + (textos.get(sid, {}).get("caracteristicas") or "(vazio)").replace("\n", " ")
        )
        en = frases_en(db, nomes.get(sid, ()), regras)
        if en:
            md += ["", "**Wikipedia (en), frases sobre macho e fêmea:**", ""]
            md += [f"- {f}" for f in en[:8]]
        md.append("")

        midia = ficha.get("midia") or {}
        dados.append(
            {
                "n": n,
                "species_id": sid,
                "nome_pt": nome_pt,
                "cientifico": cient,
                "grupo": grupo,
                "campos": [
                    {
                        "campo": c,
                        "ref": _fmt(c, at.get(c)),
                        "origem": (prov.get(f"atributos.{c}") or {}).get("fonte", ""),
                        "femea": _fmt(c, fem.get(c)),
                    }
                    for c in CAMPOS
                ],
                "extracao": [
                    {"quem": rot, "campo": c, "itens": _itens_extr(saida.get(pref + c))}
                    for c in CAMPOS
                    for pref, rot in (("", "macho/única"), ("femea_", "fêmea"))
                    if saida.get(pref + c)
                ],
                "wikiaves": textos.get(sid, {}).get("caracteristicas") or "",
                "wikipedia_en": en[:8],
                "fotos": [
                    {"url": f["url"], "credito": f.get("credito", ""), "link": f.get("link", "")}
                    for f in (
                        midia.get("fotos") or [midia.get("foto")] if midia.get("foto") else []
                    )
                    if f
                ][:4],
                "ilustracao": (midia.get("ilustracao") or {}).get("url", "")
                if isinstance(midia.get("ilustracao"), dict)
                else "",
            }
        )
        linhas.append(
            {
                "n": n,
                "species_id": sid,
                "nome_pt": nome_pt,
                "grupo": grupo,
                **{f"ref_{c}": _fmt(c, at.get(c)) for c in CAMPOS},
                **{f"femea_{c}": _fmt(c, fem.get(c)) for c in CAMPOS},
                "referencia_ok": "",
                "femea_ok": "",
                "nota": "",
            }
        )

    SAIDA.mkdir(parents=True, exist_ok=True)
    (SAIDA / "amostra_k1.md").write_text("\n".join(md), encoding="utf-8")
    with (SAIDA / "amostra_k1.tsv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(linhas[0]), delimiter="\t", lineterminator="\n")
        w.writeheader()
        w.writerows(linhas)
    json_dados = json.dumps(dados, ensure_ascii=False).replace("</", "<\\/")
    html = MODELO_HTML.read_text(encoding="utf-8").replace("__DADOS__", json_dados)
    (SAIDA / "amostra_k1.html").write_text(html, encoding="utf-8")
    grupos: dict[str, int] = {}
    for _, g in escolhidas:
        grupos[g] = grupos.get(g, 0) + 1
    com_femea = sum(1 for r in linhas if r["femea_cores"] != "—" or r["femea_marcas"] != "—")
    print(f"amostra: {len(linhas)} espécies {grupos}; {com_femea} com fêmea na ficha")
    for nome in ("amostra_k1.md", "amostra_k1.tsv", "amostra_k1.html"):
        print(f"  {SAIDA / nome}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
