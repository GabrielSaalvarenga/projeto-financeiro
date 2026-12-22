"""Leitor do PDF da fatura Cesama (Juiz de Fora). Regras fixas, sem IA.

Dois modelos: o antigo (até a referência 09/2026) e o "Documento auxiliar de nota fiscal de água e saneamento
eletrônica" (a partir de 10/2026), que não informa as datas das leituras nem a tarifa fixa.

Extrai mês de referência, vencimento, total, leituras do hidrômetro (atual/anterior com datas), consumo,
média, itens da conta (água, esgoto, Fundo Municipal de Saneamento) e o histórico de consumo.
A fatura não destaca impostos. Nome, endereço e matrícula não são lidos.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import pdfplumber

DATE = r"(\d{2}/\d{2}/\d{4})"
NUM = r"(\d{1,3}(?:\.\d{3})*,\d{1,2})"
ITEMS = {"ÁGUA": "water", "ESGOTO": "sewer"}


def _n(s: str | None) -> float | None:
    return float(s.replace(".", "").replace(",", ".")) if s else None


def _d(s: str | None) -> str | None:
    return datetime.strptime(s, "%d/%m/%Y").date().isoformat() if s else None


def parse(path: Path) -> dict:
    with pdfplumber.open(path) as pdf:
        t = "\n".join(p.extract_text() or "" for p in pdf.pages)
    fields = _parse_nf(t) if re.search(r"M[ÊE]S DE REFER[ÊE]NCIA", t) else _parse_old(t)
    return {"provider": "cesama", "unit": "m3", "file": path.name, **fields}


def _item_name(name: str) -> str:
    return "Fundo Municipal de Saneamento" if name.startswith("FUNDO MUNIC") else name.title()


def _parse_nf(t: str) -> dict:
    """Modelo de nota fiscal eletrônica (referência 10/2026 em diante)."""
    out: dict = {}
    # quadro do topo: "<matrícula> 03/2031 02/05/2031 R$ 82,50" (referência, emissão, total)
    m = re.search(rf"DATA DE EMISS[ÃA]O\s+TOTAL A PAGAR\s*\n.*?\b(\d{{2}})/(\d{{4}})\s+{DATE}\s+R\$\s*{NUM}", t)
    if m:
        out["ref_month"], out["issue_date"], out["amount"] = f"{m[2]}-{m[1]}", _d(m[3]), _n(m[4])
    # canhoto: "03/2031 15/05/2031 R$ 82,50" (referência, vencimento, total); a palavra PIX pode cair no meio
    m = re.search(rf"VENCIMENTO\s+TOTAL A PAGAR\s*\n(?:.*\n)??.*?\b(\d{{2}})/(\d{{4}})\s+{DATE}\s+R\$\s*{NUM}", t)
    if m:
        out.setdefault("ref_month", f"{m[2]}-{m[1]}")
        out.setdefault("amount", _n(m[4]))
        out["due_date"] = _d(m[3])

    # "200 212 30 12 12 9" (leitura anterior, atual, dias, consumo medido, faturado, médio)
    m = re.search(r"DADOS DO CONSUMO.*?^(\d+) (\d+) (\d+) (\d+) (\d+) (\d+)\s*$", t, re.S | re.M)
    if m:
        out["meter_prev"], out["meter"], out["days"], out["consumption"], _, out["avg_m3"] = map(int, m.groups())
    m = re.search(rf"Pr[óo]xima leitura:\s*{DATE}", t)
    if m:
        out["next_read"] = _d(m.group(1))

    # tabela de serviços: "ÁGUA 50,00 0,00 0,00 0,00" (valor e as colunas de IBS/CBS), até a linha TOTAL
    other = []
    table = re.search(r"DESCRI[ÇC][ÃA]O\s+VALOR R\$.*?\n(.*?)^TOTAL\b", t, re.S | re.M)
    for name, val in re.findall(r"^([^\W\d].*?)\s+(-?[\d.]+,\d{2})(?:\s+-?[\d.]+,\d{2})*\s*$",
                                table.group(1) if table else "", re.M):
        if name in ITEMS:
            out[ITEMS[name]] = _n(val)
        else:
            other.append({"item": _item_name(name), "valor": _n(val)})
    out["other_items"] = other
    out["other_fees"] = round(sum(i["valor"] for i in other), 2)

    # "Hidrômetro Referência 02/2031 01/2031 … MÉDIA" e, embaixo, "<hidrômetro> Consumo 8 10 … 9"
    m = re.search(r"Refer[êe]ncia((?:\s+\d{2}/\d{4})+)\s+M[ÉE]DIA\s*\n.*?Consumo((?: \d+)+)", t)
    months, used = (re.findall(r"(\d{2})/(\d{4})", m[1]), m[2].split()) if m else ([], [])
    # só com um consumo para cada mês + a média: faltando algum, não dá para saber de qual mês é cada número
    out["history"] = ({f"{y}-{mo}": int(c) for (mo, y), c in zip(months, used)} if len(used) == len(months) + 1 else {})
    return out


def _parse_old(t: str) -> dict:
    """Modelo antigo (até a referência 09/2026)."""
    out: dict = {}
    m = re.search(r"Refer[êe]ncia\s+Categoria\s*\n\s*(\d{2})/(\d{4})", t)
    if m:
        out["ref_month"] = f"{m.group(2)}-{m.group(1)}"
    m = re.search(rf"VENCIMENTO:\s*{DATE}\s+TOTAL:\s*{NUM}", t)
    if m:
        out["due_date"], out["amount"] = _d(m.group(1)), _n(m.group(2))

    # "81 6 75 30/10/2026 30/09/2026" (atual, consumo, anterior, datas de emissão/próxima leitura)
    # "30/09/2026 31/08/2026"           (data da leitura atual, data da leitura anterior)
    m = re.search(rf"Pr[óo]xima Leitura\s*\n\s*(\d+)\s+(\d+)\s+(\d+)\s+{DATE}\s+{DATE}\s*\n\s*{DATE}\s+{DATE}", t)
    if m:
        out["meter"], out["consumption"], out["meter_prev"] = int(m.group(1)), int(m.group(2)), int(m.group(3))
        d1, d2 = _d(m.group(4)), _d(m.group(5))
        out["issue_date"], out["next_read"] = min(d1, d2), max(d1, d2)
        out["read_date"], out["read_prev_date"] = _d(m.group(6)), _d(m.group(7))
        out["days"] = (datetime.fromisoformat(out["read_date"]) - datetime.fromisoformat(out["read_prev_date"])).days

    other = []
    for line in t.splitlines():
        im = re.match(r"\s*([A-ZÁÉÍÓÚÂÊÔÃÕÇ][A-ZÁÉÍÓÚÂÊÔÃÕÇ .]+?)\s+(\d{1,3}(?:\.\d{3})*,\d{1,2})\b", line)
        if not im or "VENCIMENTO" in im.group(1) or "TOTAL" in im.group(1):
            continue
        name, val = im.group(1).strip(), _n(im.group(2))
        if name in ITEMS:
            out[ITEMS[name]] = val
        else:
            other.append({"item": _item_name(name), "valor": val})
    out["other_items"] = other
    out["other_fees"] = round(sum(i["valor"] for i in other), 2)

    m = re.search(r"M[ée]dia\s+0*(\d+)", t)
    out["avg_m3"] = int(m.group(1)) if m else None
    m = re.search(r"TRF_FIXA\s+\d+\s+[\d.]+\s+[\d.]+\s+([\d.]+)", t)
    out["fixed_fee"] = float(m.group(1)) if m else None  # tarifa fixa (água + esgoto), cobrada mesmo sem consumo
    out["history"] = {f"{y}-{mo}": int(c) for mo, y, c in re.findall(r"\b(\d{2})/(\d{4})\s+0*(\d+)\s*$", t, re.M)}
    return out
