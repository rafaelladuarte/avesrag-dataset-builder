"""Piloto do b04 (B22): a mesma frase da ilustração com outro modelo ou outra resolução.

Roda o prompt b04_descricao_imagem (o de produção, só trocando o modelo e o `detail`) nas
aves da revisão da usuária (`avesrag-assistant/avaliacao/revisao_descricao_imagem.csv`) e
grava, lado a lado com a frase revisada e as notas da revisão, a frase de cada variante.
Não grava no banco. Chamadas síncronas, em cache em `reports/descricao_imagem/cache_piloto_b04.json`.

Uso (de dentro de avesrag-dataset-builder/):
    poetry run python scripts/piloto_b04.py [--variantes gpt-4o-mini:high,gpt-6-luna:low]
        [--limite N] [--sem-chamar]
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

from avesrag_builder.core.settings import get_settings
from avesrag_builder.core.vocabulario import vocabulario_padrao
from avesrag_builder.db.connection import get_db
from avesrag_builder.extract.imagem import (
    carregar_especies,
    carregar_prompt_b04,
    interpretar,
    montar_tarefa,
)
from avesrag_builder.llm import fornecedor as criar_fornecedor

RAIZ = Path(__file__).resolve().parents[1]
SAIDA = RAIZ / "reports" / "descricao_imagem"
CACHE = SAIDA / "cache_piloto_b04.json"
REVISAO = RAIZ.parent / "avesrag-assistant" / "avaliacao" / "revisao_descricao_imagem.csv"
VARIANTES = "gpt-4o-mini:high,gpt-6-luna:low,gpt-6-luna:high"
# Preço por 1 M de tokens (entrada, saída), só para a estimativa do terminal.
PRECOS = {"gpt-4o-mini": (0.15, 0.60), "gpt-6-luna": (0.05, 0.25)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--variantes", default=VARIANTES, help="modelo:detail separados por vírgula")
    ap.add_argument("--revisao", type=Path, default=REVISAO)
    ap.add_argument("--limite", type=int, default=0)
    ap.add_argument("--sem-chamar", action="store_true")
    args = ap.parse_args()

    settings = get_settings()
    voc = vocabulario_padrao()
    db = get_db()
    SAIDA.mkdir(parents=True, exist_ok=True)
    revisao = list(csv.DictReader(args.revisao.open(encoding="utf-8-sig")))
    if args.limite:
        revisao = revisao[: args.limite]
    especies = {
        e.species_id: e
        for e in carregar_especies(db, piloto=False, especies=[r["species_id"] for r in revisao])
    }
    base = carregar_prompt_b04(settings, voc)
    variantes = [tuple(v.split(":")) for v in args.variantes.split(",")]
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    fornecedor = None if args.sem_chamar else criar_fornecedor(settings)
    tokens: Counter = Counter()

    linhas = []
    for r in revisao:
        linha = {
            k: r[k]
            for k in ("n", "species_id", "nome", "referencia", "frase_fiel", "inventou", "faltou")
        }
        linha["observacao"] = r["observacao"]
        linha["frase_1.2_mini_low"] = r["descricao"]
        for modelo, detalhe in variantes:
            prompt = base.model_copy(
                update={
                    "modelo": modelo,
                    "detalhe_imagem": detalhe,
                    # o gpt-6-luna recusa o parâmetro de temperatura
                    "temperatura": base.temperatura if modelo.startswith("gpt-4") else None,
                }
            )
            t = montar_tarefa(especies[r["species_id"]], prompt, voc, settings)
            if t.input_hash not in cache:
                if fornecedor is None:
                    linha[f"frase_{modelo}_{detalhe}"] = "(sem cache)"
                    continue
                resp = fornecedor.gerar(t.pedido)
                tokens[(modelo, "entrada")] += resp.tokens_entrada
                tokens[(modelo, "saida")] += resp.tokens_saida
                saida, erro = interpretar(t, resp)
                cache[t.input_hash] = {"saida": saida, "erro": erro}
                CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            c = cache[t.input_hash]
            linha[f"frase_{modelo}_{detalhe}"] = c["saida"]["descricao"] if c["saida"] else c["erro"]
        linhas.append(linha)
        print(f"{r['n']:>2} {r['nome']}", file=sys.stderr)

    destino = SAIDA / "piloto_b04.tsv"
    with destino.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(linhas[0]), delimiter="\t")
        w.writeheader()
        w.writerows(linhas)
    custo = sum(
        tokens[(m, "entrada")] * PRECOS.get(m, (0, 0))[0]
        + tokens[(m, "saida")] * PRECOS.get(m, (0, 0))[1]
        for m in {m for m, _ in tokens}
    ) / 1e6
    print(f"{len(linhas)} aves; tokens {dict(tokens)}; custo ~US$ {custo:.3f}\n{destino}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
