"""Regras de fusão por campo (Especificação > Regras de derivação e fusão).

Uma função pura por campo: recebe os dados já carregados da espécie e devolve um
`Campo` (valor + proveniência) ou `None` quando nenhuma fonte tem valor. Nenhuma
função lê o banco; os cortes e mapeamentos vêm de `config/`.

Itens do `b01` e do `b02` cuja evidência não foi encontrada no texto de entrada
são descartados aqui (`itens_validos`); extrações com `validacao.ok = false`
(as `sem_texto`) não contribuem.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from avesrag_builder.core.models import Prov
from avesrag_builder.core.regras_ficha import RegrasFicha
from avesrag_builder.core.regras_fusao import RegrasFusao, Wikipedia
from avesrag_builder.core.regras_midia import RegrasMidia
from avesrag_builder.core.regras_silhueta import RegrasSilhueta
from avesrag_builder.core.vocabulario import RegrasBico, Vocabulario
from avesrag_builder.ingest import birdalbum as ba

B01 = "b01_aparencia"
B02 = "b02_comportamento"
B03 = "b03_textos_busca"

# Fontes que entram numa união, na ordem em que aparecem no `_prov.fonte`.
ORDEM_FONTES = (
    "avonet",
    "birdalbum",
    "birdbase",
    "cbro",
    "ebird",
    "ibge",
    "wikiaves",
    "wikipedia",
)

# reference_type do Bird Album -> do que a ilustração partiu.
REFERENCIA_BIRDALBUM = {"photo": "foto", "reference-board": "quadro", "": "descricao"}


@dataclass(frozen=True)
class Campo:
    valor: Any
    prov: Prov


@dataclass
class DadosEspecie:
    """Tudo o que a fusão precisa de uma espécie, já lido do banco."""

    species_id: str
    nome_cientifico: str
    nome_comum: str | None = None
    wikiaves: dict[str, Any] = field(default_factory=dict)  # `dados` do raw_wikiaves
    cbro: dict[str, Any] | None = None
    avonet: dict[str, Any] | None = None
    birdbase: dict[str, Any] | None = None
    # rótulo -> doc: `b01_aparencia` (WikiAves), `b01_aparencia@wikipedia_en` (ciclo 3b)
    extracoes: dict[str, dict[str, Any]] = field(default_factory=dict)
    ocorrencia: dict[str, Any] | None = None  # doc de species_occurrence
    birdalbum: dict[str, Any] | None = None  # `dados` do raw_birdalbum
    birdalbum_por: str | None = None  # como casou: "ebird" ou "nome"
    inaturalist: dict[str, Any] | None = None  # `dados` do raw_inaturalist
    commons: dict[str, Any] | None = None  # `dados` do raw_commons
    overrides: dict[str, dict[str, Any]] = field(default_factory=dict)  # correções manuais

    @property
    def pagina(self) -> dict[str, Any]:
        return self.wikiaves.get("pagina") or {}

    @property
    def lista(self) -> dict[str, Any]:
        return self.wikiaves.get("lista") or {}


def _texto(valor: Any) -> str | None:
    if valor is None:
        return None
    texto = str(valor).strip()
    return texto or None


def _numero(valor: Any) -> float | None:
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    return numero if numero > 0 else None  # NaN também sai aqui (NaN > 0 é falso)


def fonte_unida(fontes: Iterable[str]) -> str:
    unicas = set(fontes)
    return "+".join(f for f in ORDEM_FONTES if f in unicas)


def ordenar(vocab: Vocabulario, atributo: str, valores: Iterable[str]) -> list[str]:
    """Sem repetição, na ordem do vocabulário; valor desconhecido vai para o fim
    (o `validate` é quem acusa)."""
    ordem = {v: i for i, v in enumerate(vocab.valores(atributo))}
    return sorted(set(valores), key=lambda v: (ordem.get(v, len(ordem)), v))


# ---------------------------------------------------------------------------
# Extrações
# ---------------------------------------------------------------------------


def ref(extracao: dict[str, Any]) -> str:
    return f"{extracao['prompt']}@{extracao['versao']}"


def _utilizavel(extracao: dict[str, Any] | None) -> bool:
    return bool(extracao) and bool((extracao.get("validacao") or {}).get("ok"))


def itens_validos(extracao: dict[str, Any] | None, campo: str) -> tuple[list[dict[str, Any]], int]:
    """Itens do campo com evidência encontrada e quantos foram descartados."""
    if not _utilizavel(extracao):
        return [], 0
    nao_encontradas = set(extracao["validacao"].get("evidencias_nao_encontradas") or [])
    itens = (extracao.get("saida") or {}).get(campo) or []
    validos = [it for it in itens if it.get("evidencia") not in nao_encontradas]
    return validos, len(itens) - len(validos)


@dataclass
class Descartes:
    """Itens descartados por evidência não encontrada, por prompt."""

    por_prompt: dict[str, int] = field(default_factory=dict)

    def somar(self, prompt: str, n: int) -> None:
        if n:
            self.por_prompt[prompt] = self.por_prompt.get(prompt, 0) + n

    @property
    def total(self) -> int:
        return sum(self.por_prompt.values())


def _valores_llm(
    d: DadosEspecie, prompt: str, campo: str, descartes: Descartes, chave: str = "valor"
) -> list[str]:
    itens, descartados = itens_validos(d.extracoes.get(prompt), campo)
    descartes.somar(prompt, descartados)
    return [it[chave] for it in itens if it.get(chave)]


def _prov_llm(d: DadosEspecie, prompt: str) -> Prov:
    return Prov(fonte="wikiaves", metodo="llm", ref=ref(d.extracoes[prompt]))


# ---------------------------------------------------------------------------
# Identidade e taxonomia
# ---------------------------------------------------------------------------


def nomes_pt(d: DadosEspecie) -> Campo | None:
    nome = _texto(d.lista.get("nome_comum")) or _texto(d.nome_comum)
    return Campo([nome], Prov(fonte="wikiaves")) if nome else None


def nomes_en(d: DadosEspecie) -> Campo | None:
    nome = _texto((d.cbro or {}).get("English Name"))
    if nome:
        return Campo([nome], Prov(fonte="cbro"))
    nome = _texto(d.pagina.get("nome_ingles"))
    return Campo([nome], Prov(fonte="wikiaves", metodo="reserva")) if nome else None


def taxonomia(d: DadosEspecie) -> Campo | None:
    """Ordem, família e gênero da mesma linha de uma única fonte, nunca misturados."""
    cbro = d.cbro or {}
    trio = {
        "ordem": _texto(cbro.get("Ordem")),
        "familia": _texto(cbro.get("Família")),
        "genero": _texto(cbro.get("Gênero")),
    }
    if all(trio.values()):
        return Campo(trio, Prov(fonte="cbro"))
    classificacao = d.pagina.get("classificacao_cientifica") or {}
    trio = {
        "ordem": _texto(classificacao.get("Ordem")),
        "familia": _texto(classificacao.get("Família")),
        "genero": _texto(d.nome_cientifico.split(" ")[0]),
    }
    if all(trio.values()):
        return Campo(trio, Prov(fonte="wikiaves", metodo="reserva"))
    return None


def status_ocorrencia(d: DadosEspecie) -> Campo | None:
    status = _texto((d.cbro or {}).get("Status"))
    return Campo(status, Prov(fonte="cbro")) if status else None


def iucn(d: DadosEspecie, vocab: Vocabulario) -> Campo | None:
    bruto = _texto((d.birdbase or {}).get("2024 IUCN Red List category"))
    valor = vocab.normalizar("iucn", bruto) if bruto else None
    if valor:
        return Campo(valor, Prov(fonte="birdbase"))
    bruto = _texto(d.pagina.get("estado_de_conservacao"))
    valor = vocab.normalizar("iucn", bruto) if bruto else None
    return Campo(valor, Prov(fonte="wikiaves", metodo="reserva")) if valor else None


def midia(d: DadosEspecie) -> Campo | None:
    """Só o link para a página do WikiAves. A foto do WikiAves não entra na ficha:
    o Termo de Uso proíbe a reprodução (B8); a foto vem do iNaturalist ou do Commons."""
    url = _texto(d.pagina.get("url"))
    return Campo({"url_wikiaves": url}, Prov(fonte="wikiaves")) if url else None


INAT_FOTO = "https://www.inaturalist.org/photos/{id}"


def _https(url: Any) -> str | None:
    texto = _texto(url)
    return texto if texto and texto.startswith("https://") else None


def _uma_foto_inaturalist(f: dict[str, Any], regras: RegrasMidia) -> dict[str, Any] | None:
    """A foto, se tiver licença aceita, autor e URL https."""
    licenca = regras.licenca_inaturalist(f.get("licenca"))
    autor = _texto(f.get("autor")) or _texto(f.get("login"))
    url = _https(f.get("url"))
    if licenca is None or not regras.autor_valido(autor) or url is None:
        return None
    valor = {
        "url": regras.url_inaturalist(url),
        "autor": autor,
        "licenca": licenca.nome,
        "licenca_url": licenca.url,
        "fonte": "inaturalist",
        "link": INAT_FOTO.format(id=f["id"]),
        "credito": regras.credito(autor, licenca.nome, "inaturalist"),
    }
    if local := _texto(f.get("local")):
        valor["local"] = local
    return valor


def _foto_inaturalist(fotos: list[dict[str, Any]], regras: RegrasMidia) -> dict[str, Any] | None:
    """A primeira foto válida da lista (licença aceita, autor, URL https)."""
    for f in fotos:
        if valor := _uma_foto_inaturalist(f, regras):
            return valor
    return None


def _foto_commons(c: dict[str, Any], regras: RegrasMidia) -> dict[str, Any] | None:
    """A P18, se for foto, com licença aceita, autor legível e URLs https."""
    licenca = regras.licenca_commons(c.get("licenca"))
    autor = regras.texto_autor_commons(c.get("artista"))
    url, pagina = _https(c.get("url")), _https(c.get("pagina"))
    if licenca is None or url is None or pagina is None or not regras.autor_valido(autor):
        return None
    if regras.nao_e_foto_commons(c.get("categorias") or [], c.get("artista")):
        return None
    return {
        "url": url,
        "autor": autor,
        "licenca": licenca.nome,
        # Licença portada para um país: vale a URL que o Commons informa.
        "licenca_url": _https(c.get("licenca_url")) or licenca.url,
        "fonte": "commons",
        "link": pagina,
        "credito": regras.credito(autor, licenca.nome, "commons"),
    }


def foto(d: DadosEspecie, regras: RegrasMidia) -> Campo | None:
    """Foto principal (`midia.foto`): a primeira fonte da ordem do regras_midia.yaml
    com uma foto válida. Nunca a do WikiAves (B8)."""
    for fonte, metodo in regras.ordem:
        valor = None
        if fonte == "inaturalist" and d.inaturalist:
            lista = "fotos_brasil" if metodo == "brasil" else "fotos_mundo"
            valor = _foto_inaturalist(d.inaturalist.get(lista) or [], regras)
        elif fonte == "commons" and d.commons:
            valor = _foto_commons(d.commons, regras)
        if valor:
            return Campo(
                valor, Prov(fonte=fonte, metodo=metodo, ref=f"regras_midia@{regras.versao}")
            )
    return None


def fotos_candidatas(d: DadosEspecie, regras: RegrasMidia) -> list[tuple[str, dict[str, Any]]]:
    """Todas as fotos válidas que a curadoria pode escolher: (origem, foto), na ordem das
    regras. Origem: `brasil`, `mundo` (iNaturalist) ou `p18` (Commons). Sem repetir o link."""
    vistos: set[str] = set()
    saida: list[tuple[str, dict[str, Any]]] = []
    for fonte, metodo in regras.ordem:
        if fonte == "inaturalist" and d.inaturalist:
            lista = "fotos_brasil" if metodo == "brasil" else "fotos_mundo"
            achadas = [_uma_foto_inaturalist(f, regras) for f in d.inaturalist.get(lista) or []]
        elif fonte == "commons" and d.commons:
            achadas = [_foto_commons(d.commons, regras)]
        else:
            continue
        for foto in achadas:
            if foto and foto["link"] not in vistos:
                vistos.add(foto["link"])
                saida.append((metodo, foto))
    return saida


def galeria(d: DadosEspecie, principal: dict[str, Any] | None, regras: RegrasMidia) -> Campo | None:
    """`midia.fotos`: a principal e as outras fotos válidas do iNaturalist do Brasil, até
    `regras.galeria`. Sem principal não há galeria; só com a principal, também não."""
    if principal is None or regras.galeria < 2:
        return None
    fotos = [principal]
    for f in (d.inaturalist or {}).get("fotos_brasil") or []:
        if len(fotos) >= regras.galeria:
            break
        valor = _uma_foto_inaturalist(f, regras)
        if valor and valor["link"] not in {x["link"] for x in fotos}:
            fotos.append(valor)
    if len(fotos) < 2:
        return None
    return Campo(
        fotos, Prov(fonte="inaturalist", metodo="galeria", ref=f"regras_midia@{regras.versao}")
    )


def ilustracao(d: DadosEspecie, repo: str, ref: str) -> Campo | None:
    """Ilustração do Bird Album (mídia secundária): só com arquivo, licença CC BY e
    o selo de qualidade do próprio projeto."""
    b = d.birdalbum or {}
    arquivo = _texto(b.get("sticker_file"))
    if not arquivo or b.get("sticker_license") != ba.LICENCA_FONTE:
        return None
    if str(b.get("meets_quality_bar")).strip().lower() != "true":
        return None
    referencia = REFERENCIA_BIRDALBUM.get((b.get("reference_type") or "").strip())
    if referencia is None:
        return None
    valor = {
        "url": ba.url_raw(repo, ref, arquivo),
        "credito": ba.CREDITO,
        "licenca": ba.LICENCA,
        "link": ba.link_repositorio(repo),
        "gerada_por_ia": True,
        "referencia": referencia,
    }
    return Campo(valor, Prov(fonte="birdalbum", metodo=d.birdalbum_por))


# Da `species_occurrence` para a ficha: tudo menos os municípios (que ficam lá) e o que é
# só da etapa; listas vazias ficam de fora (a ficha não aceita campo vazio).
CAMPOS_OCORRENCIA = ("biomas", "brasil", "regioes", "mais_frequente", "meses", "fonte")


def ocorrencia(d: DadosEspecie) -> Campo | None:
    occ = d.ocorrencia
    if not occ:
        return None
    valor: dict[str, Any] = {"n_municipios": len(occ.get("municipios") or [])}
    for campo in CAMPOS_OCORRENCIA:
        if occ.get(campo):
            valor[campo] = occ[campo]
    return Campo(valor, Prov(fonte="gbif_ebird+ibge", ref=(occ.get("fonte") or {}).get("doi")))


# ---------------------------------------------------------------------------
# Atributos de aparência (b01)
# ---------------------------------------------------------------------------


def comprimento_cm(d: DadosEspecie, regras: RegrasFusao, descartes: Descartes) -> Campo | None:
    extracao = d.extracoes.get(B01)
    if not _utilizavel(extracao):
        return None
    comp = (extracao.get("saida") or {}).get("comprimento_cm")
    if not comp:
        return None
    if comp.get("evidencia") in set(extracao["validacao"].get("evidencias_nao_encontradas") or []):
        descartes.somar(B01, 1)
        return None
    medidas = [m for m in (_numero(comp.get("min")), _numero(comp.get("max"))) if m]
    if not medidas:
        return None
    valor = regras.arredondar_comprimento(sum(medidas) / len(medidas))
    return Campo(valor, _prov_llm(d, B01))


def massa_g(d: DadosEspecie) -> tuple[float, str] | None:
    """Average Mass do BIRDBASE; senão, Mass do AVONET."""
    for fonte, dados, coluna in (
        ("birdbase", d.birdbase, "Average Mass"),
        ("avonet", d.avonet, "Mass"),
    ):
        massa = _numero((dados or {}).get(coluna))
        if massa:
            return massa, fonte
    return None


def massa(d: DadosEspecie) -> Campo | None:
    """`perfil.massa_g`: Average Mass do BIRDBASE; senão, Mass do AVONET (em gramas)."""
    achada = massa_g(d)
    if achada is None:
        return None
    valor, fonte = achada
    return Campo(round(valor, 1), Prov(fonte=fonte, metodo="massa"))


def dieta(d: DadosEspecie, regras: RegrasFicha) -> Campo | None:
    """`perfil.dieta`: o texto da dieta pela tabela de `config/regras_ficha.yaml`."""
    achada = regras.dieta(
        _texto((d.avonet or {}).get("Trophic.Niche")),
        _texto((d.birdbase or {}).get("Primary Diet")),
    )
    if achada is None:
        return None
    texto, fonte = achada
    return Campo(texto, Prov(fonte=fonte, metodo="dieta", ref=f"regras_ficha@{regras.versao}"))


def tamanho(
    d: DadosEspecie, comprimento: Campo | None, regras: RegrasFusao, vocab: Vocabulario
) -> Campo | None:
    if comprimento is not None:
        faixas = regras.tamanho_por_comprimento(comprimento.valor)
        prov = Prov(fonte="wikiaves", metodo="comprimento", ref=comprimento.prov.ref)
        return Campo(ordenar(vocab, "tamanho", faixas), prov)
    massa = massa_g(d)
    if massa is None:
        return None
    valor, fonte = massa
    faixas = regras.tamanho_por_massa(valor)
    return Campo(ordenar(vocab, "tamanho", faixas), Prov(fonte=fonte, metodo="massa"))


def cores_por_parte(
    d: DadosEspecie, vocab: Vocabulario, descartes: Descartes, prefixo: str = ""
) -> Campo | None:
    """Os pares (parte, cor) do b01; com `prefixo="femea_"`, os da fêmea."""
    itens, descartados = itens_validos(d.extracoes.get(B01), f"{prefixo}cores_por_parte")
    descartes.somar(B01, descartados)
    pares = {(it["parte"], it["cor"]) for it in itens if it.get("parte") and it.get("cor")}
    if not pares:
        return None
    ordem_parte = {p: i for i, p in enumerate(vocab.partes())}
    ordem_cor = {c: i for i, c in enumerate(vocab.valores("cores"))}
    ordenados = sorted(
        pares, key=lambda pc: (ordem_parte.get(pc[0], 99), ordem_cor.get(pc[1], 99), pc)
    )
    valor = [{"parte": p, "cor": c} for p, c in ordenados]
    return Campo(valor, _prov_llm(d, B01))


def cores(
    d: DadosEspecie,
    por_parte: Campo | None,
    vocab: Vocabulario,
    descartes: Descartes,
    prefixo: str = "",
) -> Campo | None:
    """Cores do b01 mais toda cor que aparece em `cores_por_parte` (da mesma plumagem)."""
    valores = _valores_llm(d, B01, f"{prefixo}cores", descartes)
    if por_parte is not None:
        valores += [item["cor"] for item in por_parte.valor]
    if not valores:
        return None
    return Campo(ordenar(vocab, "cores", valores), _prov_llm(d, B01))


def lista_llm(
    d: DadosEspecie,
    prompt: str,
    atributo: str,
    vocab: Vocabulario,
    descartes: Descartes,
    prefixo: str = "",
) -> Campo | None:
    """Atributo que só vem do LLM (`marcas`, `cauda`, `o_que_fazia`, `atividade`)."""
    valores = _valores_llm(d, prompt, f"{prefixo}{atributo}", descartes)
    if not valores:
        return None
    return Campo(ordenar(vocab, atributo, valores), _prov_llm(d, prompt))


PREFIXO_FEMEA = "femea_"  # o mesmo de `extract/contratos.py`


def femea(d: DadosEspecie, vocab: Vocabulario, descartes: Descartes) -> Campo | None:
    """`atributos.femea`: a plumagem da fêmea, quando o b01 (3.0) a separou (B19).

    Só existe se o texto disse que a fêmea difere do macho; a referência fica nos campos
    de cor de `atributos`. As extrações antigas (2.0) não têm os campos `femea_*`."""
    por_parte = cores_por_parte(d, vocab, descartes, PREFIXO_FEMEA)
    plumagem = {
        "cores": cores(d, por_parte, vocab, descartes, PREFIXO_FEMEA),
        "cores_por_parte": por_parte,
        "marcas": lista_llm(d, B01, "marcas", vocab, descartes, PREFIXO_FEMEA),
    }
    valor = {k: c.valor for k, c in plumagem.items() if c is not None}
    if not valor:
        return None
    return Campo(valor, _prov_llm(d, B01))


# ---------------------------------------------------------------------------
# Wikipedia: só completa (ciclo 3b, §3.2)
# ---------------------------------------------------------------------------

COMPLETOU = "completou"  # o campo estava vazio no WikiAves e veio da Wikipedia
CONFIRMOU = "confirmou"  # o WikiAves já tinha o valor, e a Wikipedia também traz
FICOU_FORA = "ficou_fora"  # a Wikipedia traz, mas o campo já tinha valor do WikiAves


@dataclass(frozen=True)
class NotaWikipedia:
    """Uma linha do `reports/fuse_wikipedia.tsv`."""

    campo: str
    acao: str
    valores: tuple[str, ...]


def _da_wikipedia(campo: Campo | None, ext: dict[str, Any], metodo: str = "llm") -> Campo | None:
    if campo is None:
        return None
    return Campo(campo.valor, Prov(fonte="wikipedia", metodo=metodo, ref=ref(ext)))


def _pares(campo: Campo | None) -> list[tuple[str, str]]:
    return [(x["parte"], x["cor"]) for x in (campo.valor if campo else [])]


def _rotulos(pares: Iterable[tuple[str, str]]) -> tuple[str, ...]:
    return tuple(f"{p}:{c}" for p, c in pares)


def _comparar_lista(
    nome: str, wa: Campo | None, wp: Campo | None, notas: list[NotaWikipedia]
) -> None:
    if wa is None or wp is None:
        return
    ja = set(wa.valor)
    if iguais := tuple(v for v in wp.valor if v in ja):
        notas.append(NotaWikipedia(nome, CONFIRMOU, iguais))
    if fora := tuple(v for v in wp.valor if v not in ja):
        notas.append(NotaWikipedia(nome, FICOU_FORA, fora))


def completar_com_wikipedia(
    d: DadosEspecie,
    campos: dict[str, Campo | None],
    regras: RegrasFusao,
    vocab: Vocabulario,
    descartes: Descartes,
) -> tuple[dict[str, Campo | None], list[NotaWikipedia]]:
    """Os atributos do WikiAves completados pela extração da Wikipedia, campo a campo.

    Só entra o que o WikiAves deixou vazio (`regras.wikipedia.completar`); nas partes do
    corpo, só a parte sem cor, e com `pares_so_com_cores_da_ficha`, só com uma cor que a
    ficha já tem. Sem a regra ou sem extração válida, devolve `campos` como veio. As notas
    dizem o que a Wikipedia completou, confirmou e o que ficou de fora."""
    cfg: Wikipedia | None = regras.wikipedia
    ext = d.extracoes.get(cfg.extracao) if cfg else None
    if cfg is None or not _utilizavel(ext):
        return campos, []
    dw = replace(d, extracoes={B01: ext})
    dw_descartes = Descartes()
    wp_pares = cores_por_parte(dw, vocab, dw_descartes)
    wp = {
        "comprimento_cm": _da_wikipedia(comprimento_cm(dw, regras, dw_descartes), ext),
        "cores_por_parte": _da_wikipedia(wp_pares, ext),
        "cores": _da_wikipedia(cores(dw, wp_pares, vocab, dw_descartes), ext),
        "marcas": _da_wikipedia(lista_llm(dw, B01, "marcas", vocab, dw_descartes), ext),
        "cauda": _da_wikipedia(lista_llm(dw, B01, "cauda", vocab, dw_descartes), ext),
        "femea": _da_wikipedia(femea(dw, vocab, dw_descartes), ext),
    }
    descartes.somar(cfg.extracao, dw_descartes.total)
    saida = dict(campos)
    notas: list[NotaWikipedia] = []
    completar = set(cfg.completar)

    # Cores e partes: primeiro as cores (vazias, vêm inteiras com as partes da Wikipedia);
    # senão, as partes sem cor, só com as cores que a ficha já tem.
    if "cores" in completar and saida.get("cores") is None and wp["cores"] is not None:
        saida["cores"] = wp["cores"]
        notas.append(NotaWikipedia("cores", COMPLETOU, tuple(wp["cores"].valor)))
        if saida.get("cores_por_parte") is None and wp["cores_por_parte"] is not None:
            saida["cores_por_parte"] = wp["cores_por_parte"]
            notas.append(
                NotaWikipedia("cores_por_parte", COMPLETOU, _rotulos(_pares(wp["cores_por_parte"])))
            )
    else:
        _comparar_lista("cores", campos.get("cores"), wp["cores"], notas)
        if "cores_por_parte" in completar and wp["cores_por_parte"] is not None:
            atuais = _pares(saida.get("cores_por_parte"))
            partes = {p for p, _ in atuais}
            na_ficha = set((saida.get("cores") or Campo([], Prov(fonte="-"))).valor)
            novos, fora, iguais = [], [], []
            for par in _pares(wp["cores_por_parte"]):
                if par in atuais:
                    iguais.append(par)
                elif par[0] not in partes and (
                    not cfg.pares_so_com_cores_da_ficha or par[1] in na_ficha
                ):
                    novos.append(par)
                else:
                    fora.append(par)
            if novos:
                saida["cores_por_parte"] = _juntar_pares(
                    saida.get("cores_por_parte"), novos, ext, vocab
                )
                notas.append(NotaWikipedia("cores_por_parte", COMPLETOU, _rotulos(novos)))
                if not cfg.pares_so_com_cores_da_ficha and saida.get("cores") is not None:
                    todas = [*saida["cores"].valor, *(c for _, c in novos)]
                    saida["cores"] = Campo(ordenar(vocab, "cores", todas), saida["cores"].prov)
            if iguais:
                notas.append(NotaWikipedia("cores_por_parte", CONFIRMOU, _rotulos(iguais)))
            if fora:
                notas.append(NotaWikipedia("cores_por_parte", FICOU_FORA, _rotulos(fora)))

    for nome in ("comprimento_cm", "marcas", "cauda", "femea"):
        if wp[nome] is None:
            continue
        if nome in completar and saida.get(nome) is None:
            saida[nome] = wp[nome]
            valor = wp[nome].valor
            notas.append(NotaWikipedia(nome, COMPLETOU, _resumo(valor)))
        elif nome in ("marcas", "cauda"):
            _comparar_lista(nome, campos.get(nome), wp[nome], notas)
        elif nome == "femea":
            notas.append(NotaWikipedia(nome, FICOU_FORA, _resumo(wp[nome].valor)))

    if saida.get("comprimento_cm") is not None and saida["comprimento_cm"] is not campos.get(
        "comprimento_cm"
    ):
        comp = saida["comprimento_cm"]
        faixas = regras.tamanho_por_comprimento(comp.valor)
        saida["tamanho"] = Campo(
            ordenar(vocab, "tamanho", faixas),
            Prov(fonte="wikipedia", metodo="comprimento", ref=comp.prov.ref),
        )
    return saida, notas


def _resumo(valor: Any) -> tuple[str, ...]:
    """O valor de um campo como texto, para o relatório."""
    if isinstance(valor, dict):  # femea
        partes = []
        for k, v in valor.items():
            itens = _rotulos(_pares(Campo(v, Prov(fonte="-")))) if k == "cores_por_parte" else v
            partes.append(f"{k}=" + ", ".join(itens))
        return tuple(partes)
    if isinstance(valor, list):
        return tuple(str(v) for v in valor)
    return (str(valor),)


def _juntar_pares(
    atual: Campo | None, novos: list[tuple[str, str]], ext: dict[str, Any], vocab: Vocabulario
) -> Campo:
    pares = set(_pares(atual)) | set(novos)
    ordem_parte = {p: i for i, p in enumerate(vocab.partes())}
    ordem_cor = {c: i for i, c in enumerate(vocab.valores("cores"))}
    ordenados = sorted(
        pares, key=lambda pc: (ordem_parte.get(pc[0], 99), ordem_cor.get(pc[1], 99), pc)
    )
    if atual is None:
        prov = Prov(fonte="wikipedia", metodo="llm", ref=ref(ext))
    else:
        prov = Prov(
            fonte=fonte_unida([atual.prov.fonte, "wikipedia"]),
            metodo="complemento",
            ref=f"{atual.prov.ref}+{ref(ext)}",
        )
    return Campo([{"parte": p, "cor": c} for p, c in ordenados], prov)


# ---------------------------------------------------------------------------
# Bico
# ---------------------------------------------------------------------------


def bico_tipo(d: DadosEspecie, familia: str | None, bico: RegrasBico) -> Campo | None:
    """Família; senão, nicho trófico do AVONET; senão, dieta principal do BIRDBASE."""
    tipo = bico.tipo_por_familia(familia) if familia else None
    if tipo:
        return Campo(tipo, Prov(fonte="regra_familia"))
    for fonte, origem, dados, coluna in (
        ("dieta_avonet", "avonet.trophic_niche", d.avonet, "Trophic.Niche"),
        ("dieta_birdbase", "birdbase.primary_diet", d.birdbase, "Primary Diet"),
    ):
        dieta = _texto((dados or {}).get(coluna))
        tipo = bico.tipo_por_dieta(origem, dieta) if dieta else None
        if tipo:
            return Campo(tipo, Prov(fonte=fonte))
    return None


def bico_medido(d: DadosEspecie, bico: RegrasBico) -> Campo | None:
    """Comprimento e espessura do bico pelas medidas do AVONET, relativas à massa.

    Sem as três medidas, ou com a medida inferida pelo AVONET (`Inference`), não preenche:
    a ficha segue com o perfil do `bico_tipo`."""
    dados = d.avonet or {}
    if _texto(dados.get("Inference")) == "YES":
        return None
    culmen, fundo, massa = (
        _numero(dados.get(c)) for c in ("Beak.Length_Culmen", "Beak.Depth", "Mass")
    )
    if not culmen or not fundo or not massa:  # `_numero` já recusa zero e negativo
        return None
    escala = massa ** (1 / 3)
    valor = {
        "comprimento": bico.classe_medida("comprimento", culmen / escala),
        "espessura": bico.classe_medida("espessura", fundo / escala),
    }
    return Campo(valor, Prov(fonte="avonet", metodo="medida"))


def silhueta(taxonomia: Campo | None, regras: RegrasSilhueta) -> Campo | None:
    """Silhueta do retrato (plano_retrato.md §3.1): gênero, família ou ordem, pelas regras."""
    if taxonomia is None:
        return None
    return Campo(regras.da_taxonomia(taxonomia.valor), Prov(fonte="regra_taxonomia"))


def forma_medida(
    d: DadosEspecie, comprimento: Campo | None, silhueta: RegrasSilhueta
) -> Campo | None:
    """Proporções medidas (plano_retrato.md §3.1b): a cauda pelo `Tail.Length` do AVONET
    em % do `comprimento_cm` da ficha.

    Sem a medida, com a medida inferida pelo AVONET (`Inference`) ou sem o comprimento,
    não preenche."""
    dados = d.avonet or {}
    if comprimento is None or _texto(dados.get("Inference")) == "YES":
        return None
    cauda_mm = _numero(dados.get("Tail.Length"))
    if not cauda_mm:
        return None
    razao = cauda_mm / (comprimento.valor * 10) * 100
    valor = {"cauda": silhueta.classe_medida("cauda", razao)}
    return Campo(valor, Prov(fonte="avonet", metodo="medida"))


# ---------------------------------------------------------------------------
# Comportamento (b02 + planilhas)
# ---------------------------------------------------------------------------


def ambiente(d: DadosEspecie, vocab: Vocabulario, descartes: Descartes) -> Campo | None:
    """União do habitat do AVONET (mapeado) com o b02."""
    do_llm = _valores_llm(d, B02, "ambiente", descartes)
    habitat = _texto((d.avonet or {}).get("Habitat"))
    do_avonet = (vocab.mapear("avonet.habitat", habitat) if habitat else None) or []
    if not do_llm and not do_avonet:
        return None
    valor = ordenar(vocab, "ambiente", [*do_avonet, *do_llm])
    if do_llm and do_avonet:
        prov = Prov(
            fonte=fonte_unida(["avonet", "wikiaves"]), metodo="uniao", ref=ref(d.extracoes[B02])
        )
    elif do_llm:
        prov = _prov_llm(d, B02)
    else:
        prov = Prov(fonte="avonet", metodo="mapeamento")
    return Campo(valor, prov)


def onde_estava(d: DadosEspecie, vocab: Vocabulario, descartes: Descartes) -> Campo | None:
    """b02; sem valor, a locomoção do AVONET."""
    valores = _valores_llm(d, B02, "onde_estava", descartes)
    if valores:
        return Campo(ordenar(vocab, "onde_estava", valores), _prov_llm(d, B02))
    estilo = _texto((d.avonet or {}).get("Primary.Lifestyle"))
    reserva = vocab.mapear("avonet.primary_lifestyle", estilo) if estilo else None
    if not reserva:
        return None
    return Campo(ordenar(vocab, "onde_estava", reserva), Prov(fonte="avonet", metodo="reserva"))


def grupo(d: DadosEspecie, vocab: Vocabulario, descartes: Descartes) -> Campo | None:
    """b02; sem valor, as colunas sociais do BIRDBASE marcadas com 1."""
    valores = _valores_llm(d, B02, "grupo", descartes)
    if valores:
        return Campo(ordenar(vocab, "grupo", valores), _prov_llm(d, B02))
    mapa = vocab.arquivo.mapeamentos["birdbase.social"].valores
    reserva: list[str] = []
    for coluna in mapa:
        if _numero((d.birdbase or {}).get(coluna)) == 1:
            reserva += vocab.mapear("birdbase.social", coluna) or []
    if not reserva:
        return None
    return Campo(ordenar(vocab, "grupo", reserva), Prov(fonte="birdbase", metodo="reserva"))
