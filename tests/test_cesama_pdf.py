"""Fatura da Cesama nos dois modelos, com PDFs montados aqui mesmo (todos os dados são inventados)."""
import os
import tempfile
from pathlib import Path

os.environ["FIN_DATA_DIR"] = tempfile.mkdtemp()

import pytest  # noqa: E402

from financas.db import session  # noqa: E402
from financas.importers import bills_folder, cesama_pdf, utilities  # noqa: E402

NEW = """DOCUMENTO AUXILIAR DE NOTA FISCAL DE ÁGUA E SANEAMENTO ELETRÔNICA
COMPANHIA: COMPANHIA DE SANEAMENTO MUNICIPAL - CESAMA
FULANA DE TAL Nro DE MATRÍCULA MÊS DE REFERÊNCIA DATA DE EMISSÃO TOTAL A PAGAR
111222333 03/2031 02/05/2031 R$ 1.080,50
RUA INVENTADA, 10 CEP: Roteiro VENCIMENTO
Bairro: LUGAR NENHUM IDENTIFICADOR 000000.000000 15/05/2031
(LEI N. 8010 DE 26/12/1991).
DESCRIÇÃO DOS SERVIÇOS / LANÇAMENTOS
DESCRIÇÃO VALOR R$ IBS M IBS E CBS
0,00 % 0,00 % 0,00 %
ÁGUA 1.050,00 0,00 0,00 0,00
ESGOTO 30,00 0,00 0,00 0,00
FUNDO MUNICIPAL DE SANEAMENTO 2,50 0,00 0,00 0,00
JUROS/MULTA 1,00 0,00 0,00 0,00
DEVOLUÇÃO -3,00 0,00 0,00 0,00
TOTAL 1.080,50 0,00 0,00 0,00
RETENÇÕES FEDERAIS
PIS ( 0,65% ) COFINS ( 3,00% IRPJ ( 0,00% ) CSLL ( 1,00% ) TFS ( 0,00% ) TFU ( 0,00% )
0,00 0,00 0,00 0,00 0,00 0,00
DADOS DO CONSUMO UNIDADES ATENDIDAS
LEITURA LEITURA NÚMERO CONSUMO CONSUMO CONSUMO Tipo de consumo faturado: Unidades Atendidas
ANTERIOR ATUAL DE DIAS MEDIDO FATURADO MÉDIO (m3)
2 - medido RUN001
200 212 30 12 15 9
Próxima leitura: 01/06/2031
HISTÓRICO DE CONSUMO INFORMAÇÕES SOBRE A QUALIDADE DA ÁGUA
Hidrômetro Referência 02/2031 01/2031 12/2030 MÉDIA
X00XX0000000 Consumo 8 10 11 9 ANÁLISES 296 296 296 296 296 296
MÊS DE REFERÊNCIA VENCIMENTO TOTAL A PAGAR
PIX
03/2031 15/05/2031 R$ 1.080,50"""

OLD = """Leitura Atual/Data Consumo Leitura Anterior/Data Data Próxima Leitura
212 12 200 30/05/2031 02/05/2031
30/04/2031 31/03/2031
Referência Categoria
03/2031 B1 X00XX0000000
ÁGUA 50,00 01/2031 0000010
ESGOTO 30,00 02/2031 0000008
FUNDO MUNIC.DE SANEA 2,50
VENCIMENTO:15/05/2031 TOTAL: 82,50
Média 00009
RUN TRF_FIXA 1 16.2100 9.9700 26.1800"""


def make_pdf(path: Path, text: str) -> Path:
    """PDF de uma página com uma linha de texto por linha de `text` (sem depender de outra biblioteca)."""
    esc = lambda s: s.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")  # noqa: E731
    body = "BT /F1 8 Tf 12 TL 20 800 Td " + " ".join(f"({esc(ln)}) Tj T*" for ln in text.splitlines()) + " ET"
    stream = body.encode("cp1252")
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj%s endobj\n" % (i, o)
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    path.write_bytes(out + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref)
    return path


def test_new_layout(tmp_path):
    b = cesama_pdf.parse(make_pdf(tmp_path / "a.pdf", NEW))
    assert (b["ref_month"], b["issue_date"], b["due_date"], b["amount"]) == ("2031-03", "2031-05-02", "2031-05-15", 1080.50)
    assert (b["meter_prev"], b["meter"], b["days"], b["consumption"], b["avg_m3"]) == (200, 212, 30, 12, 9)
    assert b["next_read"] == "2031-06-01" and b["water"] == 1050.0 and b["sewer"] == 30.0
    assert b["other_items"] == [{"item": "Fundo Municipal de Saneamento", "valor": 2.5},
                                {"item": "Juros/Multa", "valor": 1.0}, {"item": "Devolução", "valor": -3.0}]
    assert b["other_fees"] == 0.5 and utilities.total_gap(b) == 0
    assert b["history"] == {"2031-02": 8, "2031-01": 10, "2030-12": 11}
    assert not any(x in str(b) for x in ("FULANA", "INVENTADA", "111222333", "X00XX"))  # dados pessoais não são lidos


def test_new_layout_history_with_missing_month_is_skipped(tmp_path):
    b = cesama_pdf.parse(make_pdf(tmp_path / "a.pdf", NEW.replace("Consumo 8 10 11 9", "Consumo 8 11 9")))
    assert b["history"] == {} and b["amount"] == 1080.50


def test_old_layout_still_works(tmp_path):
    b = cesama_pdf.parse(make_pdf(tmp_path / "a.pdf", OLD))
    assert (b["ref_month"], b["issue_date"], b["due_date"], b["amount"]) == ("2031-03", "2031-05-02", "2031-05-15", 82.5)
    assert (b["meter_prev"], b["meter"], b["days"], b["consumption"], b["avg_m3"]) == (200, 212, 30, 12, 9)
    assert (b["read_prev_date"], b["read_date"], b["next_read"]) == ("2031-03-31", "2031-04-30", "2031-05-30")
    assert (b["water"], b["sewer"], b["other_fees"], b["fixed_fee"]) == (50.0, 30.0, 2.5, 26.18)
    assert b["history"] == {"2031-01": 10, "2031-02": 8} and utilities.total_gap(b) == 0


@pytest.mark.parametrize("copies", [1, 2])
def test_same_bill_sent_twice_is_one_record(tmp_path, copies):
    base = bills_folder.ensure(tmp_path / "contas")
    for i in range(copies):
        make_pdf(base / "entrada" / f"segundaVia{i}.pdf", NEW)
    with session() as conn:
        res = bills_folder.import_folder(conn, base, min_age=0)
        n = conn.execute("SELECT COUNT(*) FROM utility_bills WHERE provider='cesama' AND ref_month='2031-03'").fetchone()[0]
    assert all(r["ok"] for r in res) and len(res) == copies and n == 1


def test_new_layout_total_that_does_not_add_up_goes_to_review(tmp_path):
    base = bills_folder.ensure(tmp_path / "contas")
    make_pdf(base / "entrada" / "conta.pdf", NEW.replace("ESGOTO 30,00", "ESGOTO 20,00"))
    with session() as conn:
        (r,) = bills_folder.import_folder(conn, base, min_age=0)
    assert not r["ok"] and "não fecha" in r["message"] and (base / "revisar" / "conta.pdf").exists()
