"""Diff dos atributos das fichas entre uma foto e a `species` de agora (K2, plano_ciclo3b.md).

Antes de um `fuse` que muda as fichas, guarde a foto:
    poetry run python scripts/diff_fichas.py --foto reports/ciclo3b/species_antes_wikipedia.json
Depois do `fuse`:
    poetry run python scripts/diff_fichas.py --comparar reports/ciclo3b/species_antes_wikipedia.json

Grava `reports/ciclo3b/diff_fichas.tsv`: uma linha por espécie × atributo que mudou, com o
que entrou, o que saiu e a origem (`_prov.fonte`) antes e depois. Não chama o LLM e só lê
o banco.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from avesrag_builder.db.connection import get_db
from avesrag_builder.resolve.registry import especies_do_piloto

RAIZ = Path(__file__).resolve().parents[1]
SAIDA = RAIZ / "reports" / "ciclo3b" / "diff_fichas.tsv"


def _fichas(db: Any) -> dict[str, dict[str, Any]]:
    ids = especies_do_piloto(db)
    return {
        d["species_id"]: {
            "nome": ((d.get("nomes") or {}).get("pt") or [""])[0],
            "atributos": d.get("atributos") or {},
            "_prov": d.get("_prov") or {},
        }
        for d in db.species.find({"species_id": {"$in": ids}})
    }


def _itens(campo: str, valor: Any) -> set[str]:
    """O valor de um atributo como conjunto de textos comparáveis."""
    if valor is None:
        return set()
    if campo == "femea":
        return {f"{k}={x}" for k, v in valor.items() for x in _itens(k, v)}
    if campo == "cores_por_parte":
        return {f"{x['parte']}:{x['cor']}" for x in valor}
    if isinstance(valor, list):
        return {str(x) for x in valor}
    if isinstance(valor, dict):
        return {f"{k}={v}" for k, v in valor.items()}
    return {str(valor)}


def comparar(antes: dict[str, Any], depois: dict[str, Any]) -> list[dict[str, str]]:
    linhas = []
    for sid in sorted(set(antes) | set(depois)):
        a = (antes.get(sid) or {}).get("atributos") or {}
        d = (depois.get(sid) or {}).get("atributos") or {}
        pa = (antes.get(sid) or {}).get("_prov") or {}
        pd = (depois.get(sid) or {}).get("_prov") or {}
        for campo in sorted(set(a) | set(d)):
            va, vd = _itens(campo, a.get(campo)), _itens(campo, d.get(campo))
            if va == vd:
                continue
            linhas.append(
                {
                    "species_id": sid,
                    "nome": (depois.get(sid) or antes.get(sid) or {}).get("nome", ""),
                    "campo": campo,
                    "entrou": "; ".join(sorted(vd - va)),
                    "saiu": "; ".join(sorted(va - vd)),
                    "origem_antes": (pa.get(f"atributos.{campo}") or {}).get("fonte", ""),
                    "origem_depois": (pd.get(f"atributos.{campo}") or {}).get("fonte", ""),
                    "ok": "",
                    "nota": "",
                }
            )
    return linhas


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    grupo = ap.add_mutually_exclusive_group(required=True)
    grupo.add_argument("--foto", type=Path, help="grava a foto das fichas de agora")
    grupo.add_argument("--comparar", type=Path, help="compara a foto com as fichas de agora")
    args = ap.parse_args()
    db = get_db()
    if args.foto:
        args.foto.parent.mkdir(parents=True, exist_ok=True)
        fichas = _fichas(db)
        args.foto.write_text(json.dumps(fichas, ensure_ascii=False, default=str), "utf-8")
        print(f"foto de {len(fichas)} fichas em {args.foto}")
        return 0
    antes = json.loads(args.comparar.read_text(encoding="utf-8"))
    linhas = comparar(antes, _fichas(db))
    SAIDA.parent.mkdir(parents=True, exist_ok=True)
    campos = ["species_id", "nome", "campo", "entrou", "saiu", "origem_antes", "origem_depois"]
    with SAIDA.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, [*campos, "ok", "nota"], delimiter="\t", lineterminator="\n")
        w.writeheader()
        w.writerows(linhas)
    especies = {x["species_id"] for x in linhas}
    print(f"{len(linhas)} mudanças em {len(especies)} espécies → {SAIDA}")
    for campo, n in Counter(x["campo"] for x in linhas).most_common():
        print(f"  {campo}: {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
