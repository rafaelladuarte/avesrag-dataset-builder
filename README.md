# 🦜 AvesRAG Dataset Builder

Pipeline que monta a base de espécies do [AvesRAG](https://github.com/rafaelladuarte/avesrag-assistant), um assistente open source que identifica aves brasileiras a partir de uma descrição em texto livre.

**O que ele entrega:** para cada espécie, uma ficha validada (`species`) e até três documentos de busca com embedding (`species_retrieval_docs`), num MongoDB com busca vetorial.

**O que você precisa:**
- Docker, Python 3.13 e [Poetry](https://python-poetry.org/) 2.x;
- uma chave da [OpenAI](https://platform.openai.com/) (paga) e uma do [eBird](https://ebird.org/api/keygen) (gratuita);
- para o piloto: cerca de **US$ 0,35** e **até 1 dia**, quase todo de espera pelo lote da OpenAI. Você só digita uns 15 comandos.

---

## Início rápido

```bash
git clone https://github.com/rafaelladuarte/avesrag-dataset-builder.git
cd avesrag-dataset-builder

poetry install
poetry run playwright install chromium              # navegador do scraping do WikiAves

cp .env.example .env                                 # preencha OPENAI_API_KEY e EBIRD_API_KEY
docker compose up -d                                 # sobe o MongoDB (leva ~1 min na primeira vez)
poetry run avesrag-builder index --verificar         # deve terminar com "OK"
```

O `index --verificar` cria uma collection temporária, testa o `$vectorSearch` e o `$search` e apaga tudo. Se aparecer `OK`, o ambiente está pronto.

---

## Reconstruir o piloto do zero

O **piloto** são as espécies com registro no eBird nos 35 municípios do Triângulo Mineiro (MG), listados em `config/escopo.yaml`: cerca de 510 (até o ciclo 3b, só Uberlândia, com 433). Os comandos abaixo, nesta ordem, vão do banco vazio à busca pronta. Todos podem ser interrompidos e rodados de novo: cada etapa retoma de onde parou e não refaz o que já está pronto.

```bash
# 1. Planilhas de data/raw/ (sem rede)
poetry run avesrag-builder ingest cbro
poetry run avesrag-builder ingest ibge
poetry run avesrag-builder ingest birdbase
poetry run avesrag-builder ingest avonet
poetry run avesrag-builder ingest ibge_regioes    # região imediata de cada município (JSON do IBGE)
poetry run avesrag-builder ingest gbif_ebird      # frequência do eBird: os downloads do GBIF em data/raw/gbif/

# 2. APIs e sites (o wikiaves por último: ele usa as três fontes anteriores)
poetry run avesrag-builder ingest birdalbum
poetry run avesrag-builder ingest ebird --piloto
poetry run avesrag-builder ingest wikiaves --piloto

# 3. Casamento das espécies entre as fontes e fotos com licença aberta (usam o registry)
poetry run avesrag-builder resolve
poetry run avesrag-builder ingest commons --piloto
poetry run avesrag-builder ingest inaturalist --piloto

# 4. Extração por LLM: envia um lote à OpenAI e espera o resultado
poetry run avesrag-builder extract --piloto

# 5. Ocorrência, ficha de cada espécie, data quality, documentos de busca e índices
poetry run avesrag-builder ocorrencia --piloto
poetry run avesrag-builder fuse --piloto
poetry run avesrag-builder validate --piloto
poetry run avesrag-builder docs --piloto
poetry run avesrag-builder index

# 6. Conferência
poetry run avesrag-builder status --piloto
poetry run avesrag-builder index --fumaca
```

Os passos 3 a 5 também rodam juntos com `poetry run avesrag-builder run --piloto`.

### Tempo e custo

| Etapa | Tempo | Custo |
| --- | --- | --- |
| `ingest` das 4 planilhas | ~1 min | — |
| `ingest birdalbum` | segundos (um CSV de 3,6 MB do GitHub) | — |
| `ingest ebird --piloto` | segundos | — |
| `ingest wikiaves --piloto` | ~50 min (437 páginas, ~7 s cada) | — |
| `resolve` | ~2 s | — |
| `ingest commons --piloto` | ~1 min | — |
| `ingest inaturalist --piloto` | ~36 min (3 chamadas por espécie, 1 por segundo) | — |
| `ingest wikipedia --piloto` | ~85 min na primeira vez (821 artigos; a Wikipedia limita o User-Agent genérico a ~11 chamadas por minuto); depois só os artigos editados | — |
| `extract --piloto` | **até 24 h** de espera do lote (9 h 40 min no desenvolvimento) | ~US$ 0,30 |
| `ingest gbif_ebird` | ~20 s (2,5 milhões de linhas) | — |
| `ocorrencia --piloto` | ~20 s | — |
| `fuse`, `validate` | segundos | — |
| `docs --piloto` | ~1 min | ~US$ 0,01 |
| `index`, `index --fumaca` | ~1 min | < US$ 0,001 |

Os custos são da OpenAI: o `extract` usa o `gpt-6-luna` pela API de batch (metade do preço normal), e o `docs` usa o `text-embedding-3-large`. Cada comando que chama a API mostra no fim os tokens e o custo estimado.

### Enquanto o lote do `extract` roda

O `extract` envia ~1.300 pedidos num lote só e fica esperando, consultando a OpenAI a cada minuto. **Você pode fechar o terminal:** o lote continua na OpenAI e fica registrado no banco (`llm_batches`). Para ver se terminou, sem esperar:

```bash
poetry run avesrag-builder extract --piloto --sem-esperar   # coleta se estiver pronto; senão, só informa
poetry run avesrag-builder status --piloto                  # mostra "lote em andamento" no próximo passo
```

O lote nunca é enviado duas vezes. Não altere `config/prompts/`, `config/vocabulario.yaml` nem o `LLM_MODEL` enquanto ele roda: as respostas seriam descartadas e os pedidos, enviados (e pagos) de novo.

---

## Como saber se deu certo

O `status` mostra o estado de cada etapa e qual comando rodar em seguida. Ele só lê o banco e não precisa de chave de API.

```text
$ poetry run avesrag-builder status --piloto
raw_*: cbro 1971 · ibge 5572 · birdbase 11589 · avonet 33022 · ebird 1 município(s) · wikiaves 1975 (437 páginas)
species_registry: 1975 espécies; piloto 433 de 445 do eBird (97.3%)
species_extractions: 1299 de 1299 pares; 1293 válidas, 6 sem texto; 0 lote(s) aberto(s)
species: 433 fichas; apta 387 (89.4%), incompleta 46, bloqueada 0
species_retrieval_docs: 1156 documentos de 387 espécies; vetor_especies READY, texto_especies READY
próximo passo: nenhum, o escopo está completo
```

**Seus números não vão ser iguais a esses**, e isso é esperado: a lista do eBird de Uberlândia ganha registros novos, as páginas do WikiAves são editadas e as respostas do LLM variam um pouco entre execuções. O resultado está certo se cair nestas faixas:

| Item | No desenvolvimento (22/11/2026) | Esperado |
| --- | --- | --- |
| Espécies do piloto no registry | 433 de 445 (97,3%) | acima de 95% das espécies do eBird |
| Respostas válidas do LLM | 100% | ≥ 95% |
| Fichas `apta` | 89,4% | ≥ 80% |
| Fichas `bloqueada` | 0 | 0 |
| Documentos de busca | 1.156 | cerca de 3 por espécie apta |
| `index --fumaca` | 5 de 5 | 5 de 5 no top 10 |

Os números da coluna do desenvolvimento são os de uma reconstrução de 22/11, **sem as correções da curadoria** (`species_overrides`, que só existem no banco de quem as fez) e antes do mínimo de uma cor para `apta` (27/11, `config/regras_fusao.yaml`). Uma reconstrução limpa de hoje dá mais fichas `apta` que essas 387; a base do desenvolvimento, com a curadoria, tem 433 aptas e 1.292 documentos de busca (28/11). As faixas da coluna "Esperado" continuam valendo.

O `index --fumaca` roda 5 descrições de teste ("bico enorme e colorido" → tucano, "ave enorme que corre no campo e não voa" → ema…) e diz em que posição a espécie esperada ficou. Se as faixas acima estiverem atendidas e uma consulta de fumaça falhar, o motivo é a variação do LLM nos textos de busca; o top 10 de cada consulta está em `reports/fumaca.tsv`.

---

## Como funciona

```text
fontes ──ingest──► raw_* ──resolve──► species_registry ──extract (LLM)──► species_extractions
                                                                                 │
   índices ◄──index── species_retrieval_docs ◄──docs── species ◄──fuse/validate──┘
```

O pipeline é uma sequência de comandos. Três regras valem para todos:

- **Cada etapa lê só das anteriores** e pode ser rodada sozinha.
- **Rodar de novo é seguro:** se nada mudou na fonte, nada é gravado e nada é pago de novo.
- **O LLM aparece só no `extract`** (e no `descrever-imagem`, que é só para avaliação). O resto é determinístico e vem dos arquivos de `config/` (o `docs` só gera embeddings).

| Comando | O que faz | Grava em |
| --- | --- | --- |
| `ingest <fonte>` | baixa ou lê cada fonte | `raw_<fonte>` |
| `resolve` | casa as espécies entre as fontes | `species_registry` |
| `extract` | extrai atributos dos textos com LLM | `species_extractions` |
| `ocorrencia` | frequência de cada espécie no eBird por município, região imediata, bioma e mês | `species_occurrence` |
| `fuse` | junta tudo numa ficha por espécie | `species` |
| `validate` | classifica as fichas em apta, incompleta ou bloqueada | `_meta.dq_status` |
| `docs` | gera os documentos de busca das espécies aptas | `species_retrieval_docs` |
| `index` | cria os índices de busca (`--fumaca` roda as consultas de teste) | índices do MongoDB |
| `descrever-imagem` | descreve a ilustração de cada ficha numa frase, com LLM (só para avaliação; nenhuma etapa lê) | `species_image_descriptions` |
| `publicar --uri` | copia `species` e `species_retrieval_docs` para outro MongoDB (o do beta) e prepara a busca lá | o banco de destino |
| `status` | mostra o estado de cada etapa e o próximo passo | — |
| `run [--piloto]` | roda do `resolve` ao `index` (com a `ocorrencia` antes do `fuse`) | — |

Sem `--piloto`, as etapas cobrem as 1.975 espécies do WikiAves; o scraping completo leva ~4 h, e o `ebird` sem `--piloto` percorre todos os municípios (~1 a 2 h).

---

## Passo a passo por etapa

### 1. Ingestão

```bash
# Planilhas de data/raw/: sem rede, ~1 min no total
poetry run avesrag-builder ingest cbro
poetry run avesrag-builder ingest ibge
poetry run avesrag-builder ingest birdbase
poetry run avesrag-builder ingest avonet

# APIs e sites
poetry run avesrag-builder ingest birdalbum           # lista das ilustrações (1 download do GitHub)
poetry run avesrag-builder ingest ebird --piloto      # 3 chamadas à API
poetry run avesrag-builder ingest wikiaves --piloto   # ~50 min (~7 s por página)
```

**Rode o `wikiaves` por último:** ele usa o eBird para escolher as páginas e o BIRDBASE e o AVONET para casar os nomes.

**Fotos, depois do `resolve`:** as fontes de foto não têm lista própria das aves do Brasil, então a busca parte das espécies do registry, pelo nome científico do eBird e, depois, pelo do WikiAves.

```bash
poetry run avesrag-builder ingest commons --piloto      # ~1 min: imagem P18 do Wikidata e metadados do Commons
poetry run avesrag-builder ingest inaturalist --piloto  # ~36 min: até 5 fotos do Brasil e 5 de fora por espécie
```

**Textos do WikiAves colados à mão (opcional, depois do `resolve` e antes do `extract`):** quando a página coletada não traz o texto (ou traz pouco), a curadoria cola o texto da página na coleta temporária `revisao_texto_wikiaves` (página de curadoria do assistant), e esta etapa o divide em seções e grava em `raw_texto_manual`. Na extração, cada campo colado vale por cima do da página coletada, e o `raw_wikiaves` não muda. O relatório vai para `reports/texto_manual.tsv`. Esse texto tem trechos do WikiAves e não se publica (veja `planos/plano_texto_manual.md`).

```bash
poetry run avesrag-builder ingest texto_manual          # segundos: divide e grava; só as espécies coladas
```

**Wikipedia, depois do `resolve` (opcional; `planos/plano_wikipedia.md`, B15):** os artigos da Wikipedia em inglês e em português de cada espécie, achados pelo nome científico no Wikidata e lidos em texto puro pela API do MediaWiki, sem scraping. Um documento por item do Wikidata em `raw_wikipedia`, com o texto como veio, o texto dividido pelos títulos (`secoes`), a revisão (`revid`) e a licença. O artigo com a mesma revisão da última coleta é reaproveitado, então rodar de novo sem edição na Wikipedia só confere as revisões; `--refazer` baixa tudo. O relatório vai para `reports/wikipedia/`: `cobertura.tsv` (uma linha por espécie: os itens, os artigos e o tamanho da seção de descrição) e `titulos_outros.tsv` (os títulos de seção que não estão em `config/wikipedia.yaml`). Por enquanto nenhuma etapa lê o `raw_wikipedia`: a tradução e o uso na ficha vêm depois do piloto do plano.

```bash
poetry run avesrag-builder ingest wikipedia --piloto    # ~85 min na primeira vez: artigos en e pt de cada espécie
```

Quando o nome científico do eBird ou do WikiAves é de um gênero novo (`Stilpnia cayana`), o item do Wikidata com esse nome costuma não ter artigo, e o artigo fica no item do nome antigo. Para as espécies sem artigo numa língua, a ingestão procura o nome científico como título na Wikipedia, que redireciona para o artigo, e grava o item desse artigo com o nome buscado em `nomes` e em `redirecionamento`. Na coleta de 30/11, isso levou as espécies com artigo em inglês de 423 para as 433.

**Tradução do inglês (`traduzir`, depois do `ingest wikipedia`):** traduz para o português todas as seções de texto dos artigos em inglês, menos as de citações e links (`nao_traduzir` em `config/wikipedia.yaml`), com o prompt `b05_traducao` (`gpt-4o-mini`, pela API de batch) e o glossário de plumagem do mesmo YAML, cujos termos caem no `vocabulario.yaml`. O artigo é dividido em partes de até 8.000 caracteres, e cada parte vira um documento em `wikipedia_traducoes` (`_id` = `wikidata:<QID>:en:<parte>`). Uma tradução com trecho faltando, ou com um trecho longo muito mais curto ou muito mais longo que o original, é refeita uma vez e depois fica com erro. Como no `descrever-imagem`, o cache é o `input_hash` mais a versão do prompt, e o lote fica em `llm_batches` com `etapa: traduzir`. Relatórios em `reports/wikipedia/`: `traducao.tsv` (uma linha por parte) e `traducao_descricao.tsv` (o original e a tradução das seções de descrição, lado a lado, para a revisão). Nenhuma etapa lê a tradução ainda.

```bash
poetry run avesrag-builder traduzir --sincrono --qid Q202804   # um artigo, chamada direta (para conferir)
poetry run avesrag-builder traduzir --piloto                   # todos os artigos do piloto, pela API de batch (até 24 h)
poetry run avesrag-builder traduzir --piloto --sem-esperar     # envia ou coleta o lote e sai
```

O `inaturalist` pula as espécies já gravadas, e uma execução interrompida retoma de onde parou; `--refazer` baixa tudo de novo. As fotos seguem a ordem dos votos, mas quase todas as observações têm 0 votos, e no empate a ordem é a da API, que pode mudar com o tempo: no piloto, um `--refazer` uma hora depois da coleta trocou as fotos de 56 de 432 espécies.

A foto do WikiAves não entra na ficha: o Termo de Uso do site proíbe a reprodução, e cada foto pertence ao seu autor. O app leva à página da espécie no WikiAves por link.

<details>
<summary>Mais detalhes</summary>

- Cada fonte vira uma collection `raw_<fonte>` no formato `{_id, dados, ingerido_em, source_hash}`. O `_id` é a chave na fonte e `dados` é o registro como chegou. Um documento só é regravado quando o `source_hash` muda.
- O que cada fonte traz: CBRO, 1.971 espécies (id = #CBRO); IBGE, 5.572 municípios (id = geocódigo); BIRDBASE, 11.589 espécies (id = IOC 15.1); AVONET, as abas BirdLife e eBird e a correspondência entre elas; Bird Album, 11.011 espécies com ilustração (id = nome científico da AviList, num commit fixo do repositório: `BIRDALBUM_REF`).
- O `ebird` e o `wikiaves` retomam de onde pararam. Use `--refazer` para baixar tudo de novo e `--limite N` (só no `wikiaves`) para parar depois de N páginas.

</details>

### 2. Registry

```bash
poetry run avesrag-builder resolve   # ~2 s, sem rede
```

Cria um documento por espécie do WikiAves (1.975) e anota, para cada fonte, qual registro corresponde a ela.

<details>
<summary>Mais detalhes</summary>

- O `species_id` é o slug do nome científico, com índice único. O `_id` é o ObjectId do Mongo.
- Tipos de casamento: `exato`; `ponte`, pela correspondência do AVONET; `genero`, com o mesmo epíteto e a mesma família, mas outro gênero; e `sem_match`.
- Espécies que saem do WikiAves não são apagadas.
- Relatórios em `reports/`:
  - `resolve_sem_match.tsv`: espécies sem casamento, por fonte;
  - `resolve_piloto.tsv`: espécies do piloto fora do registry ou casadas por aproximação;
  - `resolve_orfaos.txt`.

</details>

### 3. Extração (LLM)

```bash
poetry run avesrag-builder extract --piloto --limite 5 --sincrono   # teste: 5 espécies, chamadas diretas
poetry run avesrag-builder extract --piloto                          # piloto inteiro, pela API de batch
poetry run avesrag-builder extract --piloto --sem-esperar            # só envia ou coleta o lote e sai
```

Para cada espécie, três prompts leem os textos do WikiAves:

| Prompt | Lê | Extrai |
| --- | --- | --- |
| `b01_aparencia` | Características | cores, marcas, cauda e tamanho |
| `b02_comportamento` | Hábitos, Alimentação | ambiente, onde estava, o que fazia, grupo e atividade |
| `b03_textos_busca` | os quatro textos | três textos curtos para a busca |

A resposta segue um JSON Schema estrito, gerado do `config/vocabulario.yaml`. Cada valor vem com um trecho de evidência, e o builder confere esse trecho no texto original.

<details>
<summary>Mais detalhes</summary>

- **Cache:** um par espécie × prompt só vai ao LLM se o `input_hash` (modelo + prompt + entrada + schema) ou a `versao` do prompt mudou.
- **Falhas:** uma resposta inválida é refeita uma vez, por chamada direta. Se falhar de novo, fica gravada com `validacao.erro` e é tentada de novo na próxima execução. Espécie sem texto vira `sem_texto`, sem chamada ao LLM.
- **Relatório:** `reports/extract.tsv`, com uma linha por par. O terminal mostra um resumo com a taxa de respostas válidas, as evidências não encontradas, os tokens e o custo.
- O texto do WikiAves é tratado como dado, nunca como instrução: ele vai delimitado no prompt.

</details>

### Descrição pela ilustração (opcional, só para avaliação)

```bash
poetry run avesrag-builder descrever-imagem --piloto --limite 1 --sincrono   # teste: 1 espécie, chamada direta
poetry run avesrag-builder descrever-imagem --piloto                         # piloto inteiro, pela API de batch
poetry run avesrag-builder descrever-imagem --piloto --sem-esperar           # só envia ou coleta o lote e sai
```

Depois do `fuse`. O prompt `b04_descricao_imagem` manda a ilustração do Bird Album (`midia.ilustracao`) ao `gpt-4o-mini` e pede uma frase livre no padrão em que uma pessoa descreve a ave (barriga e peito, dorso e asas, garganta, cabeça, bico e as marcas que se destacam; sem o porte, porque a imagem não tem escala, e sem o nome da espécie). O prompt não leva o vocabulário nem uma lista de marcas, para não sugerir o que procurar: a frase guarda só o que o modelo vê. Ela vai para `species_image_descriptions`, com a imagem, a referência da ilustração (foto, quadro ou descrição) e o crédito; nada entra na ficha, na busca nem no embedding. O cache é o mesmo do `extract` (`input_hash` com a URL da imagem, mais a `versao`), o lote fica em `llm_batches` com `etapa: descrever-imagem` (o `extract` não o coleta) e o relatório vai para `reports/descricao_imagem.tsv`. O `docs` seguinte transforma cada frase num documento de busca inativo (`descricao_imagem`, `ativo: false`). `--especie <species_id>` (repetível) limita a algumas espécies. A ilustração é gerada por IA: um erro dela vira um erro da descrição.

### 4. Fusão e validação

```bash
poetry run avesrag-builder fuse --piloto       # segundos, sem rede
poetry run avesrag-builder validate --piloto
```

O `fuse` monta uma ficha por espécie em `species`: cada campo vem de uma fonte definida (taxonomia do CBRO, IUCN do BIRDBASE, cores e marcas do `b01`, ambiente do AVONET + `b02`…), e a origem de cada campo fica em `_prov`. O `validate` classifica cada ficha:

- **`apta`:** tem tamanho, pelo menos 2 cores, tipo de bico, pelo menos 1 ambiente e o texto de aparência. Só as aptas viram documentos de busca.
- **`incompleta`:** falta algum desses itens (quase sempre cor, quando o texto do WikiAves é curto).
- **`bloqueada`:** falhou numa validação (valor fora do vocabulário, comprimento implausível, taxonomia incompleta…).

<details>
<summary>Mais detalhes</summary>

- Valores do `b01`/`b02` cuja evidência não foi encontrada no texto são descartados aqui.
- Reservas: sem comprimento, o tamanho sai da massa (BIRDBASE, depois AVONET); sem família na regra de bico, a dieta do AVONET e depois a do BIRDBASE; `onde_estava` e `grupo` sem valor no `b02` usam o AVONET e o BIRDBASE.
- **Ocorrência** (etapa `ocorrencia`, antes do `fuse`; `planos/plano_mapa.md`): a frequência de cada espécie no eBird de 2016 a 2025, isto é, a proporção das listas de cada lugar em que ela foi registrada. As contagens vêm de duas consultas SQL ao conjunto do eBird no GBIF (`config/gbif_sql/`), baixadas para `data/raw/gbif/` (fora do git, ~90 MB) e ingeridas pelo `ingest gbif_ebird`; o município do eBird casa com o geocódigo do IBGE pelo nome, na UF. A `species_occurrence` guarda a frequência por município, por região imediata do IBGE (a unidade do mapa da ficha), por mês (no Brasil e na região do piloto) e os biomas; a ficha recebe tudo isso menos os municípios, em `ocorrencia`. Uma região com poucas listas fica como `sem_dados`, e não como zero. Os mínimos, as faixas da legenda, a regra dos biomas e as pontes de nomes para o GBIF ficam em `config/ocorrencia.yaml`. Relatórios em `reports/ocorrencia/`: `lugares_sem_casamento.tsv`, `especies_sem_gbif.tsv` e `especies.tsv` (um resumo por espécie, para a conferência de bom senso).
- **Mídia:** `midia.foto` é a foto principal, real e com licença aberta, escolhida pela ordem do `config/regras_midia.yaml`: iNaturalist do Brasil (a primeira foto válida das observações "research grade"), depois a imagem P18 do Commons (se for foto, e não ilustração ou exemplar de museu), depois iNaturalist de fora do Brasil. Cada foto traz `autor`, `licenca`, `licenca_url`, `link` (a página da foto na origem) e `credito`, pronto para exibir ("Foto: Fulano · CC BY 4.0 · iNaturalist"); a origem fica em `_prov["midia.foto"]`. A foto é opcional para `apta`. A foto do WikiAves nunca entra: `midia.url_wikiaves` é só o link para a página da espécie. `midia.ilustracao` é uma ilustração do Bird Album, **gerada por IA**, com crédito e licença (CC BY 4.0). Ela é mídia secundária: serve de ilustração, nunca de confirmação da espécie, e o app deve exibi-la sempre com o rótulo de IA. O casamento é pelo código do eBird e, na falta dele, pelo nome científico.
- Rodar de novo não grava nada. Uma ficha que muda perde o `dq_status` até o próximo `validate`.
- Relatórios: `reports/fuse.tsv` (de onde veio cada campo, inclusive a foto, e a coluna `foto_licenca`) e `reports/validate.tsv` (o que falta em cada incompleta).

</details>

### 5. Documentos de busca e índices

```bash
poetry run avesrag-builder docs --piloto    # ~1 min, ~US$ 0,01 de embeddings
poetry run avesrag-builder index            # cria os índices e espera ficarem prontos
poetry run avesrag-builder index --fumaca   # 5 consultas de teste (centésimos de centavo)
```

Cada espécie apta ganha até três documentos (`aparencia`, `comportamento_ambiente`, `voz_habitos`) com o texto do `b03`, os filtros da ficha (cores, tamanho, bico, ambiente…) e o embedding. Se o `descrever-imagem` já rodou, ganha também um quarto, `descricao_imagem`, com a frase do b04 e `ativo: false`: a busca do assistant e a fumaça o ignoram até ele ser medido (B22). O `index` cria um índice vetorial (`vetor_especies`) e um de palavras-chave em português (`texto_especies`).

<details>
<summary>Mais detalhes</summary>

- O embedding só é gerado para texto novo ou alterado. Se só os filtros mudaram, ele é reaproveitado.
- Uma espécie que deixa de ser apta perde os documentos: a busca nunca devolve uma espécie que não passou na data quality.
- O texto não leva o nome da espécie, que fica num campo à parte (`nomes`), indexado só pelo `$search`.
- Na busca, cada espécie vale pela maior nota entre os seus documentos.
- As consultas de fumaça ficam em `config/consultas_fumaca.yaml`; o resultado vai para `reports/fumaca.tsv`.

</details>

### Publicar a base para o beta

```bash
export AVESRAG_PUBLICAR_URI='mongodb+srv://...'   # a URI do banco do beta (fica fora do histórico com um espaço antes, ou num gerenciador)
poetry run avesrag-builder publicar               # copia, cria os índices lá e confere
```

Sobem só `species` e `species_retrieval_docs`: nada das `raw_*`, da extração nem da curadoria. A cópia substitui por `_id` e apaga o que só existe no destino, então rodar de novo (depois de uma curadoria) mantém os índices de lá e o beta nunca vê a base vazia. No fim, o comando roda uma `$vectorSearch` (com um vetor que já está na base, sem custo) e uma `$search` no destino. Ele recusa publicar no próprio banco de origem.

---

## Problemas comuns

| Sintoma | O que fazer |
| --- | --- |
| `docker compose up` falha com porta em uso | outra aplicação usa a 27017: no `.env`, troque `MONGODB_PORT` e a porta do `MONGODB_URI` (ex.: 27018) e rode de novo |
| `index --verificar` falha ou demora | o MongoDB ainda está subindo: espere `docker compose ps` mostrar `healthy` |
| O MongoDB não volta depois de desligar | desligue sempre com `docker compose stop`, nunca `docker stop` (a imagem ignora o SIGTERM, e é o compose que faz o desligamento limpo) |
| `extract` parado em "em andamento" | normal: o lote leva até 24 h. Pode fechar o terminal e usar `extract --piloto --sem-esperar` depois |
| `playwright install` ou o `ingest wikiaves` reclamam de biblioteca do sistema | no Linux, rode `poetry run playwright install --with-deps chromium` (instala as dependências com `sudo`) |
| `ingest wikiaves` com erros ou bloqueio | rode de novo: ele retoma de onde parou. Se persistir, espere algumas horas |
| `Falhou: Defina OPENAI_API_KEY…` | a chave não está no `.env`; só os comandos que chamam a OpenAI cobram a chave |
| Parou no meio e não sei o que falta | `poetry run avesrag-builder status --piloto` mostra o próximo passo |

---

## Configuração

### Variáveis de ambiente

Só as chaves de API são obrigatórias, e cada uma só é cobrada pelo comando que a usa. O `--help`, o `status` e os testes rodam sem chave.

| Variável | Para quê |
| --- | --- |
| `OPENAI_API_KEY` | `extract`, `descrever-imagem`, `docs` (só quando há embedding a gerar) e `index --fumaca` |
| `EBIRD_API_KEY` | `ingest ebird` |

<details>
<summary>Todas as variáveis</summary>

| Variável | Padrão | Uso |
| --- | --- | --- |
| `MONGODB_URI` | `mongodb://localhost:27017/?directConnection=true` | conexão |
| `MONGODB_DATABASE` | `avesrag` | banco |
| `MONGODB_PORT` | `27017` | porta publicada pelo `docker-compose` |
| `LLM_PROVIDER` | `openai` | fornecedor do LLM |
| `LLM_MODEL` | `gpt-6-luna` | modelo do `extract` (o `modelo` do YAML do prompt tem prioridade) |
| `LLM_PRECO_ENTRADA`, `LLM_PRECO_SAIDA` | `0.05`, `0.25` | US$ por milhão de tokens em batch, para a estimativa de custo |
| `EMBEDDING_MODEL` | `text-embedding-3-large` | modelo dos embeddings |
| `EMBEDDING_PRECO` | `0.13` | US$ por milhão de tokens de embedding, para a estimativa de custo |
| `IBGE_REGIOES_JSON` | `data/raw/ibge_regioes_imediatas.json` | municípios com a região imediata (`ingest ibge_regioes`) |
| `GBIF_DIR` | `data/raw/gbif` | os zips dos downloads do GBIF (`ingest gbif_ebird`) |
| `ESCOPO_YAML` | `config/escopo.yaml` | os municípios do `--piloto` (os 35 do Triângulo Mineiro desde o ciclo 3b; antes, só Uberlândia) |
| `WIKIAVES_MAX_ESPECIES` | `0` (sem limite) | limite do scraping |
| `BIRDALBUM_REPO`, `BIRDALBUM_REF` | `alchaincyf/huashu-bird-sticker`, commit `fb4463b…` | repositório e commit fixo das ilustrações |
| `HTTP_USER_AGENT` | `avesrag-dataset-builder/0.2 (python-requests)` | User-Agent das APIs públicas (Wikidata, Commons, iNaturalist); ponha um contato se quiser se identificar |
| `AVESRAG_LOG_FILE` | — | grava o log também neste arquivo |

</details>

### MongoDB

A imagem `mongodb/mongodb-atlas-local:8.3.17` traz o `mongod` e o `mongot` (o processo que atende `$vectorSearch` e `$search`). Ela roda como replica set de um nó, por isso a URI leva `?directConnection=true`. Para ver os dados, conecte o [MongoDB Compass](https://www.mongodb.com/products/tools/compass) na mesma URI.

### Vocabulário e regras

- `config/vocabulario.yaml` define os valores aceitos, os sinônimos e os mapeamentos AVONET/BIRDBASE → vocabulário.
- `config/regras_bico.yaml` define família → tipo de bico, dieta → tipo de bico e o perfil visual de cada tipo.
- `config/regras_fusao.yaml` define os cortes de tamanho (por comprimento e, na falta dele, por massa) e o que uma ficha precisa ter para ser `apta`.
- `config/regras_midia.yaml` define a foto de cada espécie: a ordem das fontes (iNaturalist do Brasil, Commons, iNaturalist de fora), as licenças aceitas (CC0, domínio público, CC BY e CC BY-SA; nada NC, ND ou GFDL), o modelo do crédito, o tamanho da foto do iNaturalist (`medium`) e como reconhecer, no Commons, uma ilustração ou um autor sem nome.

- `config/ocorrencia.yaml` define a fonte da frequência (os downloads do GBIF e os DOIs), os mínimos de listas, as faixas da legenda do mapa (comum, frequente, ocasional, rara), a regra dos biomas e as pontes de nomes para o GBIF.

Os cinco se validam ao carregar. Um valor inexistente, um sinônimo ambíguo ou um tipo de bico sem perfil faz o carregamento falhar, indicando onde está o erro.

---

## Testes

```bash
poetry run pytest                    # unitários: sem .env, sem rede, sem MongoDB (também rodam no GitHub Actions)
poetry run pytest -m slow            # conferem os mapeamentos contra as planilhas de data/raw/
poetry run pytest -m integration     # precisam do MongoDB de pé (docker compose up -d)
poetry run ruff check src tests && poetry run ruff format --check src tests
```

Nenhum teste chama a OpenAI nem o eBird: os de integração usam fornecedores falsos num banco temporário.

---

## Estrutura

<details>
<summary>Ver a árvore de pastas</summary>

```text
config/
├── vocabulario.yaml      # valores aceitos, sinônimos e mapeamentos
├── regras_bico.yaml      # tipo de bico e perfil visual
├── regras_fusao.yaml     # cortes de tamanho e critérios de apta
├── regras_midia.yaml     # fontes, licenças e crédito da foto
├── ocorrencia.yaml       # frequência do eBird: fonte, mínimos, faixas, biomas e pontes
├── gbif_sql/             # as consultas SQL do GBIF (eBird) da etapa ocorrencia
├── consultas_fumaca.yaml # consultas de teste da busca (index --fumaca)
└── prompts/              # b01_aparencia, b02_comportamento, b03_textos_busca
src/avesrag_builder/
├── cli.py                # comando avesrag-builder
├── status.py             # estado de cada etapa e próximo passo
├── core/                 # settings, logging, modelos Pydantic, vocabulário e regras
├── db/                   # conexão, nomes das collections, verificação da busca
├── ingest/               # uma ingestão por fonte
├── resolve/              # species_registry
├── llm/                  # interface de fornecedor, adaptador OpenAI (chat, batch, embeddings) e prompts
├── extract/              # contratos, evidências e pipeline do extract
├── ocorrencia/           # frequência do eBird por município, região, bioma e mês
├── fuse/                 # regras por campo e species
├── validate/             # validações, dq_status e relatório
└── docs/                 # documentos de busca, índices e consultas de fumaça
data/raw/                 # planilhas AVONET, BIRDBASE, CBRO, IBGE, regiões do IBGE e lista do WikiAves
data/raw/gbif/            # downloads do GBIF (fora do git)
reports/                  # relatórios gerados (fora do git)
tests/
docs/legado/              # documentação e dados tratados da v1
```

</details>

---

## Fontes e licenças

| Fonte | Para quê | Arquivo em `data/raw/` | Licença |
| --- | --- | --- | --- |
| [WikiAves](https://www.wikiaves.com.br/) | universo de espécies; textos em português, nome comum e foto | `wikiaves_especies.csv` (lista de espécies) | termos do site; as páginas raspadas ficam só no seu MongoDB e não são redistribuídas |
| [CBRO 2021](https://doi.org/10.5281/zenodo.5138368) | lista e taxonomia oficiais das aves do Brasil (1.971 espécies) | `2021.07.26 CBRO 2021 Zenodo Release.xlsx` | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |
| [AVONET](https://doi.org/10.6084/m9.figshare.16586228) | medidas morfológicas, habitat, dieta e locomoção | `AVONET Supplementary dataset 1.xlsx` | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |
| [BIRDBASE v2025.1](https://doi.org/10.6084/m9.figshare.27051040) | nomes em 4 taxonomias (ponte para o eBird), IUCN 2024 e ecologia | `BIRDBASEv2025.1.xlsx` (no Figshare: `BIRDBASE v2025.1 Sekercioglu et al. Final.xlsx`) | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |
| [IBGE](https://www.ibge.gov.br/geociencias/informacoes-ambientais/vegetacao/15842-biomas.html) | bioma predominante de cada município (2024) | `Bioma_Predominante_por_Municipio_2024.xlsx` | dados abertos ([Decreto nº 8.777/2016](https://www.planalto.gov.br/ccivil_03/_ato2015-2018/2016/decreto/d8777.htm)): uso livre, inclusive comercial, citando a fonte |
| [IBGE, localidades](https://servicodados.ibge.gov.br/api/docs/localidades) | região imediata de cada município | `ibge_regioes_imediatas.json` | dados abertos, como acima |
| [eBird](https://ebird.org/) | taxonomia (`speciesCode`) e espécies registradas por município | — (API, com a sua chave) | termos de uso da API do eBird |
| [eBird via GBIF](https://doi.org/10.15468/aomfnb) ("EOD – eBird Observation Dataset") | frequência de cada espécie por município e mês (2016 a 2025) | `gbif/` (dois downloads de consultas SQL, fora do git) | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |
| [Bird Album](https://birdalbum.com/) ([repositório](https://github.com/alchaincyf/huashu-bird-sticker)) | ilustração de cada espécie, **gerada por IA** (mídia secundária) | — (baixado do GitHub num commit fixo) | ilustrações [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/); dados MIT |
| [Wikimedia Commons](https://commons.wikimedia.org/) (via [Wikidata](https://www.wikidata.org/), imagem P18) | foto de cada espécie (mídia principal) | — (API) | uma licença por imagem; só entram CC0, domínio público, CC BY e CC BY-SA (`config/regras_midia.yaml`), com o autor e o link de cada foto. Dados do Wikidata: CC0 |
| [Wikipedia](https://en.wikipedia.org/) em inglês e em português (via [Wikidata](https://www.wikidata.org/), P225) | texto dos artigos de cada espécie (`raw_wikipedia`; ainda não entra na ficha) | — (API) | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/): texto reproduzido ou traduzido exige atribuição e a mesma licença; os atributos extraídos são fatos. Dados do Wikidata: CC0 |
| [iNaturalist](https://www.inaturalist.org/) | foto de cada espécie (mídia principal; a do Brasil tem preferência), de observações "research grade" | — (API, sem chave) | uma licença por foto; só entram CC0, CC BY e CC BY-SA (`config/regras_midia.yaml`), com o autor e o link de cada foto |

**Citações** (exigidas pela CC BY):
- Pacheco, J. F. et al. (2021). Annotated checklist of the birds of Brazil by the Brazilian Ornithological Records Committee — second edition. *Ornithology Research* 29. Dados: [10.5281/zenodo.5138368](https://doi.org/10.5281/zenodo.5138368).
- Tobias, J. A. et al. (2022). AVONET: morphological, ecological and geographical data for all birds. *Ecology Letters* 25. Dados: [10.6084/m9.figshare.16586228](https://doi.org/10.6084/m9.figshare.16586228).
- Şekercioğlu, Ç. H. et al. (2025). BIRDBASE: a global dataset of avian biogeography, conservation, ecology and life history traits. *Scientific Data*. Dados: [10.6084/m9.figshare.27051040](https://doi.org/10.6084/m9.figshare.27051040).
- IBGE (2024). Bioma Predominante por Município para Fins Estatísticos. Os biomas de cada espécie em `species_occurrence` são elaboração própria a partir desses dados, cruzados com a frequência do eBird.
- eBird Observation Dataset (EOD), Cornell Lab of Ornithology, via GBIF: [10.15468/aomfnb](https://doi.org/10.15468/aomfnb). Downloads das consultas: GBIF.org (29/11/2026), [10.15468/dl.bxrta4](https://doi.org/10.15468/dl.bxrta4) e [10.15468/dl.6md9da](https://doi.org/10.15468/dl.6md9da). As frequências são elaboração própria a partir desses dados.
- Ilustrações: "Bird stickers: huashu-bird-sticker by Huashu, CC BY 4.0", <https://github.com/alchaincyf/huashu-bird-sticker>. O crédito vai em cada ficha (`midia.ilustracao.credito` e `.link`).
- Fotos (iNaturalist e Wikimedia Commons): cada uma com o seu autor e a sua licença, em `midia.foto.credito`, `.licenca_url` e `.link`. Quem exibe a foto exibe o crédito junto.

A base gerada não é publicada: cada pessoa a reconstrói com as próprias chaves, porque ela contém trechos dos textos do WikiAves.

---

## Dados da v1

<details>
<summary>Backup e restauração</summary>

A v1 rodava em `mongo:7.0`. Em 20/11/2026, o banco inteiro foi exportado com `mongodump` (`v1_avesrag_mongo7_20261120.archive.gz`, guardado fora do repositório) e o volume antigo foi apagado.

As collections mais caras de coletar de novo foram restauradas como `legado_wikiaves` (1.925 espécies) e `legado_ebird` (5.572 municípios). Elas servem só de reserva: a v2 coleta tudo das fontes pelo `ingest`.

Para restaurar a partir do arquivo:

```bash
docker cp v1_avesrag_mongo7_20261120.archive.gz avesrag-mongodb:/tmp/v1.archive.gz
docker exec avesrag-mongodb mongorestore --gzip --archive=/tmp/v1.archive.gz \
  --nsInclude 'avesrag.wikiaves' --nsInclude 'avesrag.ebird' \
  --nsFrom 'avesrag.$c$' --nsTo 'avesrag.legado_$c$'
```

</details>

---

## Licença

Código: [MIT](LICENSE). Os dados de `data/raw/` seguem as licenças das fontes (acima).
