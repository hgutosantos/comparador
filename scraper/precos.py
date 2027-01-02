"""Leitura de preços a partir do texto de um card de produto.

Regras (as mesmas do botão de captura, em docs/captura.html):
- Reais: "R$ 9,90", "R$ 1.234,56" e "40.46 BRL" (G2G em português).
- Dólar: "US$ 5.55", "$5.55", "5.55 USD", "USD 5.55".
- Parcelas não são preço. "ou em até 3x de R$ 7,42", "3x de R$ 5,00" e
  "3x R$ 5,00 sem juros" são ignoradas. Se o card mostrar SÓ a parcela,
  o preço vira o total (3 x 5,00 = 15,00).
- Quantidade no nome não é parcela: "Atacado até 200X R$ 9,90" e
  "Claude Team 6.25X R$ 420,00" continuam valendo 9,90 e 420,00.
"""
import re

_NUM = r"(\d[\d.,]*\d|\d)"

INSTALLMENT_RE = re.compile(
    r"(?P<pre>\b(?:ou|em)\s+(?:at[eé]\s+)?)?"
    r"(?<![\d.,])(?P<n>\d{1,2})\s*[xX]\s*(?P<de>de\s*)?"
    r"(?:R\$|US\$|\$)\s*" + _NUM.replace("(", "(?P<v>", 1) +
    r"(?P<sj>\s*(?:sem|s/)\s*juros)?",
    re.I,
)

PRICE_RES = {
    "BRL": re.compile(r"R\$\s*" + _NUM + r"|" + _NUM + r"\s*BRL\b"),
    "USD": re.compile(r"(?:US\$|USD|\$)\s*" + _NUM + r"|" + _NUM + r"\s*USD\b"),
}


def to_number(s):
    """'1.234,56' / '1,234.56' / '40.46' / '9,90' / '1.234' -> float."""
    s = str(s).strip()
    lc, ld = s.rfind(","), s.rfind(".")
    if lc > ld:                                   # vírgula decimal (padrão BR)
        return float(s.replace(".", "").replace(",", "."))
    if ld > lc and lc < 0 and re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        return float(s.replace(".", ""))          # "1.234" = mil duzentos...
    return float(s.replace(",", ""))


def split_installments(text):
    """Tira as parcelas do texto. Devolve (texto_sem_parcelas, [total_de_cada_parcelamento])."""
    totals = []

    def repl(m):
        if not (m.group("pre") or m.group("de") or m.group("sj")):
            return m.group(0)                     # "200X R$ 9,90": quantidade, não parcela
        try:
            totals.append(round(int(m.group("n")) * to_number(m.group("v")), 2))
        except ValueError:
            pass
        return " "

    return INSTALLMENT_RE.sub(repl, text or ""), totals


def detect_currency(text):
    t = text or ""
    if re.search(r"R\$\s*\d|\d\s*BRL\b", t):
        return "BRL"
    if re.search(r"US\$\s*\d|USD|\$\s*\d", t):
        return "USD"
    return "BRL"


def parse_prices(text, currency="BRL"):
    """Todos os preços do texto, sem as parcelas. Só parcela no card -> o total."""
    clean, totals = split_installments(text)
    vals = []
    for m in PRICE_RES.get(currency, PRICE_RES["BRL"]).finditer(clean):
        raw = m.group(1) or m.group(2)
        try:
            v = to_number(raw)
        except ValueError:
            continue
        if v > 0:
            vals.append(v)
    if not vals and totals:
        vals = [min(totals)]
    return vals


def best_price(text, currency="BRL"):
    """(preço atual, preço riscado ou None). O menor valor do card é o preço atual."""
    vals = parse_prices(text, currency)
    if not vals:
        return None, None
    lo, hi = min(vals), max(vals)
    return lo, (hi if hi > lo else None)
