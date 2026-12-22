"""Índices de mercado públicos do Banco Central, para calcular e projetar a renda fixa.

- CDI diário (SGS 12) e CDI anualizado de hoje (SGS 4389)
- IPCA mensal (SGS 433)
- Projeções do Boletim Focus (mediana anual de IPCA e Selic)

Só consulta (GET) em api.bcb.gov.br e olinda.bcb.gov.br, sem enviar nada seu. Guarda uma cópia em
<pasta de dados>/mercado.json e só busca de novo depois de 12 h; sem internet, usa a última cópia.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote

import requests

from .config import DATA_DIR

LOG = logging.getLogger("financas.mercado")
CACHE = DATA_DIR / "mercado.json"
MAX_AGE = 12 * 3600
SGS = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{n}/dados"
FOCUS = "https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/odata/ExpectativasMercadoAnuais"


def _sgs(n: int, start: date) -> dict[str, float]:
    """Série do SGS a partir de `start` (até 10 anos por consulta): {AAAA-MM-DD: valor}."""
    out: dict[str, float] = {}
    a = start
    while a <= date.today():
        b = min(date.today(), a.replace(year=a.year + 9))
        r = requests.get(SGS.format(n=n), timeout=20, params={
            "formato": "json", "dataInicial": a.strftime("%d/%m/%Y"), "dataFinal": b.strftime("%d/%m/%Y")})
        r.raise_for_status()
        for row in r.json():
            d = datetime.strptime(row["data"], "%d/%m/%Y").date()
            out[d.isoformat()] = float(row["valor"])
        a = b + timedelta(days=1)
    return out


def _focus() -> dict[str, dict[str, float]]:
    """Mediana mais recente do Focus por ano: {"IPCA": {"2026": 5.1, ...}, "Selic": {...}, "data": ...}."""
    q = {"$top": 60, "$format": "json", "$orderby": "Data desc", "$select": "Indicador,Data,DataReferencia,Mediana",
         "$filter": "(Indicador eq 'IPCA' or Indicador eq 'Selic') and baseCalculo eq 0"}
    # o OData do BC não aceita espaço como "+" (o que o requests faz): monta a URL com %20
    r = requests.get(FOCUS + "?" + "&".join(f"{k}={quote(str(v), safe=',()')}" for k, v in q.items()), timeout=20)
    r.raise_for_status()
    rows = r.json()["value"]
    out: dict = {"IPCA": {}, "Selic": {}}
    latest = {ind: max(x["Data"] for x in rows if x["Indicador"] == ind) for ind in out}
    for x in rows:
        if x["Data"] == latest[x["Indicador"]]:
            out[x["Indicador"]][x["DataReferencia"]] = float(x["Mediana"])
    out["data"] = max(latest.values())
    return out


def _fetch(since: date) -> dict:
    cdi_now = _sgs(4389, date.today() - timedelta(days=15))
    last = max(cdi_now)
    return {"buscado_em": time.time(), "desde": since.isoformat(),
            "cdi": _sgs(12, since), "cdi_hoje": cdi_now[last], "cdi_hoje_data": last,
            "ipca": {k[:7]: v for k, v in _sgs(433, since.replace(day=1) - timedelta(days=62)).items()},
            "focus": _focus()}


def load(since: date | None = None, refresh: bool = False) -> dict | None:
    """Índices para calcular desde `since` (data da aplicação mais antiga). None se nunca deu para buscar."""
    since = since or date.today() - timedelta(days=400)
    cached = None
    try:
        cached = json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    fresh = (cached and time.time() - cached.get("buscado_em", 0) < MAX_AGE
             and cached.get("desde", "9999") <= since.isoformat())
    if fresh and not refresh:
        return cached
    try:
        data = _fetch(min(since, date.fromisoformat(cached["desde"])) if cached else since)
    except Exception:  # noqa: BLE001 — sem internet ou BC fora do ar: segue com a última cópia
        LOG.warning("Não deu para atualizar os índices do Banco Central", exc_info=True)
        return cached
    try:
        CACHE.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass
    return data
