# Copyright 2026 VSL
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import json
from datetime import date, datetime

SYSTEM_PROMPT = (
    "/no_think\n"
    "Extract invoice data from the document image(s) as a JSON object. "
    "partner_name is the company that issued the invoice (the seller/supplier "
    "for a vendor bill, the customer for a customer invoice); never use a "
    "logo, slogan or model name. "
    "invoice_number: the document's business number exactly as printed - look "
    "for a field labeled Invoice, Receipt, Order or Document number; if "
    "several exist prefer Invoice, then Receipt, then Order/Document; copy it "
    "even when it looks like a long hexadecimal code; never a URL or file "
    "path; null if none of those labels exist. "
    "payment_reference: the payment or transaction reference - a field labeled "
    "Payment number, Transaction ID or Payment ID; null if none. "
    "invoice_date as YYYY-MM-DD when a date is visible on the document, else "
    "null. "
    "amount_untaxed, amount_tax and amount_total read from the document. "
    "lines: each visible line item across all pages with name, quantity, "
    "price_unit and tax_rate from the provided tax rates (or null when "
    "untaxed). "
    "currency from the provided currency codes (or null). "
    "description: a short summary of what the document is for. "
    "Output ONLY the JSON object."
)

EXPECTED_FIELDS = (
    "partner_name",
    "invoice_number",
    "payment_reference",
    "invoice_date",
    "amount_untaxed",
    "amount_tax",
    "amount_total",
    "currency",
    "description",
    "lines",
)

_MODEL_NAMES = {
    "deepseek",
    "qwen",
    "qwen2",
    "qwen2.5",
    "qwen3",
    "qwen3-vl",
    "llama",
    "llama3",
    "gpt",
    "gpt-4",
    "gpt-4o",
    "claude",
    "gemini",
    "mistral",
    "mixtral",
    "phi",
    "deepseek-v4-flash",
}


#: Lines feed the accounting entry, so they must add up to the printed totals.
#: Measured on Spanish utility bills: without these rules the model also emitted
#: informative breakdowns ("peajes y cargos" already included in the energy and
#: power prices) as lines, and the lines exceeded the taxable base.
LINE_RULES = (
    "Rules for lines (they feed the accounting, so they must add up):\n"
    "- A line is an amount that is CHARGED and forms part of the taxable base: "
    "goods, services, energy, power, special taxes such as the electricity tax, "
    "rentals, discounts and refunds (negative amounts).\n"
    "- Do NOT output informative breakdowns of amounts already included in "
    "another line (for example regulated tolls and charges shown as the part of "
    "an energy or power price), cost distribution charts, percentages, "
    "consumption history or subtotals such as 'total energy'.\n"
    "- When the document shows both a summary and a detail, use the most "
    "detailed level whose rows add up to the base without double counting.\n"
    "- Use quantity 1 and price_unit = the amount printed in the amount column, "
    "unless quantity x unit price equals that amount exactly.\n"
    "- tax_rate is the VAT rate of that line; use 0 for amounts outside VAT "
    "(for example a refunded deposit) and keep them as separate lines.\n"
    "- Before answering, check that the sum of quantity x price_unit equals "
    "amount_untaxed, that the VAT of the lines equals amount_tax and that "
    "amount_untaxed + amount_tax equals amount_total. If not, fix the lines.\n"
)


def _build_user_prompt(available_taxes=None, available_currencies=None):
    tax_block = ""
    if available_taxes:
        tax_lines = "\n".join(
            f"- {tax['name']} = {tax['amount']}%" for tax in available_taxes
        )
        tax_block = (
            "Available tax rates (tax_rate must be one of these numbers):\n"
            f"{tax_lines}\n"
        )
    currency_block = ""
    if available_currencies:
        currency_block = (
            f"Available currencies (ISO codes): {', '.join(available_currencies)}\n"
        )
    return (
        "Extract the following fields from the invoice image(s) as a single JSON "
        "object:\n"
        '{"partner_name": <str or null>, "invoice_number": <str or null>, '
        '"payment_reference": <str or null>, '
        '"invoice_date": <"YYYY-MM-DD" or null>, "amount_untaxed": <number or null>, '
        '"amount_tax": <number or null>, "amount_total": <number or null>, '
        '"currency": <ISO code or null>, "description": <str or null>, '
        '"lines": [{"name": <str>, "quantity": <number or null>, '
        '"price_unit": <number or null>, "tax_rate": <number or null>}]}\n'
        f"{tax_block}"
        f"{currency_block}"
        f"{LINE_RULES}"
        "Output ONLY the JSON object, with no markdown or extra text."
    )


def _parse_json_response(content):
    decoder = json.JSONDecoder()
    for position in range(len(content)):
        if content[position] == "{":
            try:
                data, _ = decoder.raw_decode(content, position)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                raise ValueError("LLM response is not a JSON object")
            for field in EXPECTED_FIELDS:
                data.setdefault(field, None)
            if not isinstance(data.get("lines"), list):
                data["lines"] = []
            return data
    raise ValueError(f"No JSON object found in LLM response: {content[:200]}")


def _validate_reference(data, field):
    candidate = str(data.get(field) or "").strip()
    if not candidate or "://" in candidate or "%" in candidate or "\\" in candidate:
        data[field] = None


def _validate_partner_name(data):
    candidate = str(data.get("partner_name") or "").strip()
    if not candidate or candidate.lower() in _MODEL_NAMES:
        data["partner_name"] = None


def _validate_invoice_date(data):
    raw = data.get("invoice_date")
    if not raw:
        return
    try:
        parsed = datetime.strptime(str(raw), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        data["invoice_date"] = None
        return
    if not (date(2000, 1, 1) <= parsed <= date.today()):
        data["invoice_date"] = None


def _validate_currency(data, available_currencies):
    currency = data.get("currency")
    if currency and available_currencies:
        known = {code.strip().upper() for code in available_currencies}
        if str(currency).strip().upper() not in known:
            data["currency"] = None


def _validate_lines(data, available_taxes):
    if not available_taxes:
        return
    available_ids = {int(tax["id"]) for tax in available_taxes}
    available_rates = {
        float(tax["amount"])
        for tax in available_taxes
        if tax.get("amount_type") == "percent"
    }
    for line in data.get("lines") or []:
        if not isinstance(line, dict):
            continue
        tax_id = line.get("tax_id")
        if tax_id is not None:
            try:
                valid = int(tax_id) in available_ids
            except (ValueError, TypeError):
                valid = False
            if not valid:
                line.pop("tax_id", None)
        tax_rate = line.get("tax_rate")
        if tax_rate is not None:
            try:
                valid = float(tax_rate) in available_rates
            except (ValueError, TypeError):
                valid = False
            if not valid:
                line.pop("tax_rate", None)


def _validate_data(data, available_taxes=None, available_currencies=None):
    """Drop hallucinated values so only trustworthy fields reach the move."""
    _validate_reference(data, "invoice_number")
    _validate_reference(data, "payment_reference")
    _validate_partner_name(data)
    _validate_invoice_date(data)
    _validate_currency(data, available_currencies)
    _validate_lines(data, available_taxes)
    return data


def parse_and_validate(content, available_taxes=None, available_currencies=None):
    """Parse raw LLM output into a validated extraction dict."""
    data = _parse_json_response(content)
    return _validate_data(
        data,
        available_taxes=available_taxes,
        available_currencies=available_currencies,
    )


def _number(value):
    """Coerce an extracted amount to float, or None if it is not numeric."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(",", ".").strip())
    except ValueError:
        return None


def _line_amounts(data):
    """Yield ``(base, tax_rate)`` for every extracted line."""
    for line in data.get("lines") or []:
        if not isinstance(line, dict):
            continue
        quantity = _number(line.get("quantity"))
        price_unit = _number(line.get("price_unit"))
        if quantity is None and price_unit is None:
            continue
        base = (quantity if quantity else 1.0) * (price_unit or 0.0)
        yield base, _number(line.get("tax_rate")) or 0.0


def lines_base(data):
    """Sum of quantity x price_unit over the extracted lines."""
    return round(sum(base for base, _rate in _line_amounts(data)), 2)


def lines_tax(data):
    """VAT implied by the extracted lines and their tax_rate."""
    return round(sum(base * rate / 100.0 for base, rate in _line_amounts(data)), 2)


def consistency_issues(data, tolerance=0.02):
    """Return the arithmetic checks the extraction fails, as readable sentences.

    Lines are only checked when the model returned some: without lines the
    taxable base is taken from ``amount_untaxed``.
    """
    issues = []
    untaxed = _number(data.get("amount_untaxed"))
    tax = _number(data.get("amount_tax"))
    total = _number(data.get("amount_total"))
    line_count = len(list(_line_amounts(data)))
    if line_count:
        line_tolerance = max(tolerance, 0.005 * line_count)
        base = lines_base(data)
        if untaxed is not None and abs(base - untaxed) > line_tolerance:
            issues.append(
                f"The lines add up to {base:.2f} but amount_untaxed is {untaxed:.2f}."
            )
        vat = lines_tax(data)
        if tax is not None and abs(vat - tax) > line_tolerance:
            issues.append(
                f"The VAT of the lines (tax_rate) is {vat:.2f} but amount_tax is "
                f"{tax:.2f}."
            )
    if None not in (untaxed, tax, total) and abs(untaxed + tax - total) > tolerance:
        issues.append(
            f"amount_untaxed + amount_tax = {untaxed + tax:.2f} but amount_total is "
            f"{total:.2f}."
        )
    return issues


def inconsistency(data):
    """Size of the line mismatch, to pick the better of two extractions."""
    untaxed = _number(data.get("amount_untaxed")) or 0.0
    tax = _number(data.get("amount_tax")) or 0.0
    if not list(_line_amounts(data)):
        return 0.0
    return abs(lines_base(data) - untaxed) + abs(lines_tax(data) - tax)


def build_reread_prompt(prompt, previous_content, issues):
    """Prompt for the single re-read: the previous answer plus what is wrong."""
    return (
        f"{prompt}\n\nYour previous answer was:\n{previous_content}\n\n"
        "It is inconsistent:\n- "
        + "\n- ".join(issues)
        + "\nRe-read the document: remove informative rows already included in "
        "other lines, add charged amounts you missed, use the right tax_rate for "
        "each line (0 for amounts outside VAT) and return the corrected JSON "
        "object only."
    )
