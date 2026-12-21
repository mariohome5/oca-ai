# Copyright 2026 VSL
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import base64
import io
import json
import logging
import os
import re

from markupsafe import Markup
from pdf2image import convert_from_bytes
from PIL import Image
from rapidfuzz import fuzz

from odoo import Command, api, fields, models
from odoo.exceptions import UserError

from ..services import llm_extractor

_logger = logging.getLogger(__name__)

_IMAGE_EXTENSIONS = ("pdf", "png", "jpg", "jpeg", "gif", "bmp")

#: Differences up to this amount between the lines and the printed totals are
#: supplier rounding; larger ones get an adjustment line that blocks posting.
_AI_ROUNDING_TOLERANCE = 0.02


class AccountMove(models.Model):
    _inherit = "account.move"

    ai_extraction_state = fields.Selection(
        [
            ("draft", "Not processed"),
            ("processing", "Processing"),
            ("done", "Done"),
            ("error", "Error"),
        ],
        string="AI Extraction State",
        default="draft",
        copy=False,
    )
    ai_raw_extraction = fields.Text(
        string="AI Raw Extraction",
        copy=False,
        readonly=True,
    )
    ai_extracted_tax = fields.Float(
        string="Extracted Tax Amount",
        copy=False,
        readonly=True,
    )
    ai_extracted_total = fields.Float(
        string="Extracted Total Amount",
        copy=False,
        readonly=True,
    )
    ai_extracted_untaxed = fields.Float(
        string="Extracted Untaxed Amount",
        copy=False,
        readonly=True,
    )
    ai_adjustment_amount = fields.Float(
        string="AI Adjustment Created",
        copy=False,
        readonly=True,
        help="Untaxed amount (in absolute value) of the adjustment line(s) "
        "created by the AI extraction so that the invoice matches the printed "
        "totals.",
    )
    ai_adjustment_pending = fields.Boolean(
        string="AI Adjustment Pending",
        compute="_compute_ai_adjustment_pending",
        help="An AI extraction adjustment line still has an amount: the invoice "
        "cannot be posted until it is distributed among the lines.",
    )

    @api.depends(
        "invoice_line_ids.ai_extraction_adjustment",
        "invoice_line_ids.price_subtotal",
    )
    def _compute_ai_adjustment_pending(self):
        for move in self:
            move.ai_adjustment_pending = bool(move._ai_pending_adjustment_lines())

    def _ai_pending_adjustment_lines(self):
        self.ensure_one()
        return self.invoice_line_ids.filtered(
            lambda line: (
                line.ai_extraction_adjustment
                and not self.currency_id.is_zero(line.price_subtotal)
            )
        )

    def _post(self, soft=True):
        for move in self:
            pending = move._ai_pending_adjustment_lines()
            if pending:
                raise UserError(
                    self.env._(
                        "%(move)s cannot be posted: the AI extraction adjustment "
                        "(%(amount)s) is still pending. Distribute it among the "
                        "invoice lines and leave the adjustment line at 0 or "
                        "delete it.",
                        move=move.display_name,
                        amount=", ".join(
                            f"{amount:.2f}"
                            for amount in pending.mapped("price_subtotal")
                        ),
                    )
                )
        to_log = self.filtered("ai_adjustment_amount")
        posted = super()._post(soft=soft)
        for move in to_log & posted:
            move.message_post(
                body=self.env._(
                    "AI extraction adjustment of %(amount).2f resolved by "
                    "%(user)s before posting. Posted untaxed amount %(untaxed).2f, "
                    "tax %(tax).2f (document: %(doc_untaxed).2f / %(doc_tax).2f).",
                    amount=move.ai_adjustment_amount,
                    user=self.env.user.name,
                    untaxed=move.amount_untaxed,
                    tax=move.amount_tax,
                    doc_untaxed=move.ai_extracted_untaxed,
                    doc_tax=move.ai_extracted_tax,
                )
            )
        return posted

    def _ai_connection(self, raise_if_missing=True):
        self.ensure_one()
        connection = (
            self.journal_id.ai_extraction_connection_id
            or self.company_id.ai_extraction_connection_id
        )
        if not connection.exists():
            if raise_if_missing:
                raise UserError(
                    self.env._(
                        "No AI Connection is configured for document extraction. "
                        "Configure one on the journal or in Accounting Settings."
                    )
                )
            return self.env["ai.connection"]
        return connection.sudo()

    def _ai_to_float(self, value):
        """Coerce an extracted amount to float, or None if not numeric."""
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.replace(",", ".").strip())
            except ValueError:
                return None
        return None

    def _ai_get_attachment(self):
        self.ensure_one()
        attachments = self.env["ir.attachment"].search(
            [
                ("res_model", "=", "account.move"),
                ("res_id", "=", self.id),
            ],
            order="create_date desc, id desc",
        )
        for attachment in attachments:
            if attachment.mimetype and attachment.mimetype.split("/")[-1] in (
                _IMAGE_EXTENSIONS
            ):
                return attachment
            if self._ai_file_extension(attachment.name) in _IMAGE_EXTENSIONS:
                return attachment
        return None

    def _ai_file_extension(self, filename):
        """Return the lower-cased file extension of ``filename``."""
        name = re.sub(r"\s+\(\d+\)$", "", filename or "")
        return name.rsplit(".", 1)[-1].lower()

    def _ai_is_processable(self, filename):
        """Whether the uploaded file can be handled by the AI extraction."""
        return self._ai_file_extension(filename) in _IMAGE_EXTENSIONS

    def _ai_find_processable_attachment(self, files_data):
        for file_data in files_data:
            if not self._ai_is_processable(file_data.get("name")):
                continue
            attachment = file_data.get("attachment")
            if attachment:
                return attachment
        return self._ai_get_attachment()

    def _extend_with_attachments(self, files_data, new=False):
        if not files_data:
            return False
        result = super()._extend_with_attachments(files_data, new=new)
        if result:
            return result
        if not all(
            self._ai_is_processable(file_data.get("name")) for file_data in files_data
        ):
            return result
        connection = self._ai_connection(raise_if_missing=False)
        attachment = self._ai_find_processable_attachment(files_data)
        if connection and attachment:
            self._extract_with_ai(attachment, connection=connection)
            return True
        self.message_post(
            body=self.env._(
                "The uploaded file is ready for AI extraction. "
                "Use 'Extract with AI' to fill the invoice."
            )
        )
        return True

    def action_extract_with_ai(self):
        self.ensure_one()
        if self.state != "draft":
            raise UserError(
                self.env._("AI extraction is only available on draft moves.")
            )
        if self.move_type not in (
            "in_invoice",
            "in_receipt",
            "out_invoice",
            "out_receipt",
        ):
            raise UserError(self.env._("AI extraction is only available on invoices."))
        attachment = self._ai_get_attachment()
        if not attachment:
            raise UserError(
                self.env._("Attach the invoice PDF or image to the chatter first.")
            )
        connection = self._ai_connection(raise_if_missing=True)
        self._extract_with_ai(attachment, connection=connection)
        return True

    def action_review_extraction(self):
        self.ensure_one()
        partner_name = None
        if self.ai_raw_extraction:
            try:
                data = json.loads(self.ai_raw_extraction)
                partner_name = data.get("partner_name")
            except (ValueError, TypeError):
                _logger.debug(
                    "Could not parse stored AI extraction for move %s",
                    self.id,
                    exc_info=True,
                )
        wizard = self.env["extraction.wizard"].create(
            {
                "move_id": self.id,
                "extracted_partner_name": partner_name or "",
                "partner_id": self.partner_id.id,
            }
        )
        return {
            "name": self.env._("Review AI Extraction"),
            "type": "ir.actions.act_window",
            "res_model": "extraction.wizard",
            "res_id": wizard.id,
            "view_mode": "form",
            "target": "new",
        }

    def _ai_resize_image_bytes(self, image, max_dimension=1280):
        """Convert PIL image to RGB, cap dimensions, and return PNG bytes."""
        rgb_image = image.convert("RGB")
        width, height = rgb_image.size
        if max(width, height) > max_dimension:
            ratio = max_dimension / max(width, height)
            rgb_image = rgb_image.resize(
                (
                    max(1, round(width * ratio)),
                    max(1, round(height * ratio)),
                )
            )
        buffer = io.BytesIO()
        rgb_image.save(buffer, format="PNG")
        return buffer.getvalue()

    def _ai_prepare_attachments(self, attachment):
        """Render the PDF pages (or the image) into resized PNG ir.attachment records.

        System parameter ``ai_document_extraction.max_pages`` caps how many PDF
        pages are sent (0 or unset: all). Vision servers often limit the images
        per prompt (vLLM ``--limit-mm-per-prompt``); the first pages carry the
        invoice header and totals.
        """
        self.ensure_one()
        data = attachment.with_context(bin_size=False).raw
        if not data:
            raise UserError(self.env._("The attachment is empty."))
        extension = self._ai_file_extension(attachment.name)
        if extension == "pdf" or (attachment.mimetype and "pdf" in attachment.mimetype):
            images = convert_from_bytes(
                data, dpi=200, last_page=self._ai_max_pages() or None
            )
            if not images:
                raise UserError(self.env._("The PDF could not be rendered."))
        else:
            with Image.open(io.BytesIO(data)) as image:
                images = [image.copy()]
        base_name = os.path.splitext(attachment.name or "document")[0]
        prepared = self.env["ir.attachment"]
        for index, page_image in enumerate(images, start=1):
            png_bytes = self._ai_resize_image_bytes(page_image)
            prepared |= self.env["ir.attachment"].new(
                {
                    "name": f"{base_name}_page_{index}.png",
                    "datas": base64.b64encode(png_bytes),
                    "mimetype": "image/png",
                }
            )
        return prepared

    def _ai_max_pages(self):
        value = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("ai_document_extraction.max_pages", "0")
        )
        try:
            return max(int(value), 0)
        except (TypeError, ValueError):
            return 0

    def _ai_run_extraction(self, connection, prompt, prepared_attachments, attempts):
        """Call the vision LLM and parse its JSON, retrying on unparsable output.

        Returns ``(data, raw_content)``.
        """
        taxes = self._ai_available_taxes()
        currencies = self._ai_available_currencies()
        last_error = None
        for _attempt in range(attempts):
            try:
                content = connection._run(
                    prompt=prompt,
                    system_prompt=llm_extractor.SYSTEM_PROMPT,
                    record=self,
                    attachments=prepared_attachments,
                )[0]
                data = llm_extractor.parse_and_validate(
                    content,
                    available_taxes=taxes,
                    available_currencies=currencies,
                )
                return data, content
            except ValueError as error:
                last_error = error
        raise last_error

    def _ai_extract_data(self, connection, prepared_attachments):
        """Run the vision LLM; re-read once if the lines do not add up.

        The arithmetic checks (lines vs ``amount_untaxed``, line VAT vs
        ``amount_tax``, base + tax vs total) and the re-read outcome are stored
        under ``ai_check`` so the chatter report can show them.
        """
        prompt = llm_extractor._build_user_prompt(
            self._ai_available_taxes(), self._ai_available_currencies()
        )
        data, content = self._ai_run_extraction(
            connection, prompt, prepared_attachments, attempts=2
        )
        issues = llm_extractor.consistency_issues(data, _AI_ROUNDING_TOLERANCE)
        check = {
            "issues": issues,
            "reread": bool(issues),
            "reread_issues": [],
            "reread_error": None,
            "reread_used": False,
        }
        if issues:
            try:
                reread, _content = self._ai_run_extraction(
                    connection,
                    llm_extractor.build_reread_prompt(prompt, content, issues),
                    prepared_attachments,
                    attempts=1,
                )
            except ValueError as error:
                check["reread_error"] = str(error)
            else:
                check["reread_issues"] = llm_extractor.consistency_issues(
                    reread, _AI_ROUNDING_TOLERANCE
                )
                if llm_extractor.inconsistency(reread) <= llm_extractor.inconsistency(
                    data
                ):
                    data = reread
                    check["reread_used"] = True
        data["ai_check"] = check
        return data

    def _match_partner(self, name, threshold):
        if not name:
            return None
        partners = self.env["res.partner"].search(
            [
                ("is_company", "=", True),
                "|",
                ("company_id", "=", False),
                ("company_id", "=", self.company_id.id),
            ],
            limit=1000,
        )
        best, best_score = None, 0
        for partner in partners:
            score = fuzz.token_sort_ratio(name, partner.name or "")
            if score > best_score:
                best, best_score = partner, score
        if best and best_score >= threshold:
            return best
        return None

    def _ai_get_line_account(self):
        self.ensure_one()
        group = (
            "income"
            if self.move_type in ("out_invoice", "out_receipt", "out_refund")
            else "expense"
        )
        account = self.env["account.account"].search(
            [
                ("internal_group", "=", group),
                ("company_ids", "in", self.company_id.id),
            ],
            limit=1,
        )
        if not account:
            account = self.env["account.account"].search(
                [("company_ids", "in", self.company_id.id)], limit=1
            )
        return account

    def _ai_available_taxes(self):
        """Taxes the LLM may assign to invoice lines, keyed for the prompt."""
        self.ensure_one()
        use = (
            "sale"
            if self.move_type in ("out_invoice", "out_receipt", "out_refund")
            else "purchase"
        )
        taxes = self.env["account.tax"].search(
            [
                ("type_tax_use", "=", use),
                ("amount_type", "!=", "group"),
                ("amount", ">=", 0.0),
                ("active", "=", True),
                "|",
                ("company_id", "=", self.company_id.id),
                ("company_id", "=", False),
            ]
        )
        return [
            {
                "id": tax.id,
                "name": tax.name,
                "amount": tax.amount,
                "amount_type": tax.amount_type,
            }
            for tax in taxes
        ]

    def _ai_available_currencies(self):
        return self.env["res.currency"].search([("active", "=", True)]).mapped("name")

    def _ai_resolve_tax(self, tax_id=None, tax_rate=None):
        """Resolve an LLM tax reference to an account.tax record."""
        self.ensure_one()
        available = self._ai_available_taxes()
        if tax_id:
            try:
                tax_id = int(tax_id)
            except (ValueError, TypeError):
                tax_id = None
            for tax in available:
                if tax["id"] == tax_id:
                    return self.env["account.tax"].browse(tax_id)
        if tax_rate:
            try:
                rate = float(tax_rate)
            except (ValueError, TypeError):
                return self.env["account.tax"]
            for tax in available:
                if tax["amount_type"] == "percent" and abs(tax["amount"] - rate) < 1e-9:
                    return self.env["account.tax"].browse(tax["id"])
        return self.env["account.tax"]

    def _ai_set_lines(self, lines, description=None):
        self.ensure_one()
        account = self._ai_get_line_account()
        commands = [(2, line.id) for line in self.line_ids]
        for line in lines:
            name = (line.get("name") or description or "").strip()
            quantity = self._ai_to_float(line.get("quantity"))
            price_unit = self._ai_to_float(line.get("price_unit"))
            if quantity is None and price_unit is None:
                continue
            tax = self._ai_resolve_tax(line.get("tax_id"), line.get("tax_rate"))
            commands.append(
                (
                    0,
                    0,
                    {
                        "name": name,
                        "account_id": account.id,
                        "quantity": quantity if quantity else 1.0,
                        "price_unit": price_unit if price_unit else 0.0,
                        "tax_ids": [(6, 0, tax.ids)] if tax else [],
                    },
                )
            )
        self.line_ids = commands

    def _apply_extraction(self, data):
        self.ensure_one()
        values = {}
        invoice_date = data.get("invoice_date")
        if invoice_date:
            try:
                values["invoice_date"] = fields.Date.to_date(invoice_date)
            except ValueError:
                _logger.debug(
                    "Invalid invoice_date extracted for move %s: %s",
                    self.id,
                    invoice_date,
                )
        else:
            self.message_post(
                body=self.env._(
                    "The invoice date could not be extracted; "
                    "please review the draft before posting."
                )
            )
        invoice_number = data.get("invoice_number")
        payment_reference = data.get("payment_reference")
        if invoice_number:
            values["ref"] = invoice_number
        elif payment_reference:
            values["ref"] = payment_reference
            self.message_post(
                body=self.env._(
                    "No invoice/receipt number found; payment reference was used."
                )
            )
        if payment_reference:
            values["payment_reference"] = payment_reference
        partner = None
        threshold = self.company_id.ai_fuzzy_match_threshold or 85
        if data.get("partner_name"):
            partner = self._match_partner(data["partner_name"], threshold)
            if partner:
                values["partner_id"] = partner.id
        currency_code = data.get("currency")
        if currency_code:
            currency = self.env["res.currency"].search(
                [("name", "=", str(currency_code).strip().upper())], limit=1
            )
            if currency and currency != self.company_id.currency_id:
                values["currency_id"] = currency.id
        if values:
            self.write(values)
        lines = data.get("lines") or []
        description = data.get("description")
        if lines:
            self._ai_set_lines(lines, description=description)
        else:
            untaxed = self._ai_to_float(data.get("amount_untaxed"))
            if untaxed and untaxed > 0:
                self._ai_set_lines([{"name": description or "", "price_unit": untaxed}])
        self.ai_extracted_untaxed = self._ai_to_float(data.get("amount_untaxed")) or 0.0
        self.ai_extracted_tax = self._ai_to_float(data.get("amount_tax")) or 0.0
        self.ai_extracted_total = self._ai_to_float(data.get("amount_total")) or 0.0
        self.ai_adjustment_amount = 0.0
        return partner

    def _ai_adjustment_account(self):
        self.ensure_one()
        return (
            self.company_id.ai_extraction_adjustment_account_id
            or self._ai_get_line_account()
        )

    def _ai_rate_candidates(self):
        """``(rate, taxes)`` the adjustment may use: line taxes first, then the rest.

        Rate 0 means "no tax", the same as a line extracted with tax_rate 0.
        """
        self.ensure_one()
        candidates = {}
        lines = self.invoice_line_ids.filtered(
            lambda line: line.display_type == "product"
        ).sorted(lambda line: -abs(line.price_subtotal))
        for line in lines:
            taxes = line.tax_ids.filtered(lambda tax: tax.amount_type == "percent")
            candidates.setdefault(sum(taxes.mapped("amount")), taxes)
        candidates.setdefault(0.0, self.env["account.tax"])
        for tax in self._ai_available_taxes():
            if tax["amount_type"] == "percent":
                candidates.setdefault(
                    float(tax["amount"]), self._ai_resolve_tax(tax_rate=tax["amount"])
                )
        return list(candidates.items())

    def _ai_solve_adjustment(self, base_diff, tax_diff):
        """Split the missing base/tax into at most two lines at existing rates.

        Returns ``(adjustments, tax_solved)`` where adjustments is a list of
        ``(untaxed_amount, taxes)``.
        """
        currency = self.currency_id
        candidates = self._ai_rate_candidates()
        if not currency.is_zero(base_diff):
            for rate, taxes in candidates:
                if abs(base_diff * rate / 100.0 - tax_diff) <= _AI_ROUNDING_TOLERANCE:
                    return [(base_diff, taxes)], True
        best = None
        for rate_1, taxes_1 in candidates:
            for rate_2, taxes_2 in candidates:
                if rate_1 == rate_2:
                    continue
                amount_1 = currency.round(
                    (100.0 * tax_diff - base_diff * rate_2) / (rate_1 - rate_2)
                )
                amount_2 = currency.round(base_diff - amount_1)
                implied_tax = amount_1 * rate_1 / 100.0 + amount_2 * rate_2 / 100.0
                if abs(implied_tax - tax_diff) > _AI_ROUNDING_TOLERANCE:
                    continue
                score = abs(amount_1) + abs(amount_2)
                if best is None or score < best[0]:
                    best = (score, [(amount_1, taxes_1), (amount_2, taxes_2)])
        if best:
            return [adj for adj in best[1] if not currency.is_zero(adj[0])], True
        return [(base_diff, candidates[0][1])], False

    def _ai_balance_with_document(self, data):
        """Make the invoice match the printed base and VAT without dropping lines.

        Supplier rounding (up to the tolerance) is absorbed in the largest line;
        any larger gap becomes adjustment line(s) on the adjustment account,
        which block posting until a user distributes them.
        """
        self.ensure_one()
        currency = self.currency_id
        doc_base = self._ai_to_float(data.get("amount_untaxed"))
        doc_tax = self._ai_to_float(data.get("amount_tax"))
        product_lines = self.invoice_line_ids.filtered(
            lambda line: line.display_type == "product"
        )
        report = {
            "doc_base": doc_base,
            "doc_tax": doc_tax,
            "doc_total": self._ai_to_float(data.get("amount_total")),
            "line_count": len(product_lines),
            "lines_base": self.amount_untaxed,
            "lines_tax": self.amount_tax,
            "rounding": 0.0,
            "rounding_line": "",
            "adjustments": [],
            "tax_solved": True,
            "status": "ok",
        }
        if doc_base is None or doc_tax is None:
            report["status"] = "no_document_totals"
            return report
        base_diff = currency.round(doc_base - self.amount_untaxed)
        if not currency.is_zero(base_diff) and abs(base_diff) <= _AI_ROUNDING_TOLERANCE:
            target = product_lines.filtered(lambda line: line.quantity == 1.0).sorted(
                lambda line: -abs(line.price_subtotal)
            )[:1]
            if target:
                target.price_unit = currency.round(target.price_unit + base_diff)
                report["rounding"] = base_diff
                report["rounding_line"] = target.name or ""
                base_diff = currency.round(doc_base - self.amount_untaxed)
        tax_diff = currency.round(doc_tax - self.amount_tax)
        if currency.is_zero(base_diff) and abs(tax_diff) <= _AI_ROUNDING_TOLERANCE:
            report["tax_rounding"] = tax_diff
        else:
            adjustments, report["tax_solved"] = self._ai_solve_adjustment(
                base_diff, tax_diff
            )
            account = self._ai_adjustment_account()
            self.write(
                {
                    "invoice_line_ids": [
                        Command.create(
                            {
                                "name": self.env._(
                                    "AI extraction adjustment (to be distributed)"
                                ),
                                "account_id": account.id,
                                "quantity": 1.0,
                                "price_unit": amount,
                                "tax_ids": [Command.set(taxes.ids)],
                                "ai_extraction_adjustment": True,
                            }
                        )
                        for amount, taxes in adjustments
                    ]
                }
            )
            self.ai_adjustment_amount = currency.round(
                sum(abs(amount) for amount, _taxes in adjustments)
            )
            report["adjustments"] = [
                (amount, ", ".join(taxes.mapped("name")) or "-", account.display_name)
                for amount, taxes in adjustments
            ]
            report["status"] = "adjusted"
        report["final_base"] = self.amount_untaxed
        report["final_tax"] = self.amount_tax
        return report

    def _ai_extraction_report(self, connection, data, report):
        """Chatter message documenting what the AI read and what was done."""
        check = data.get("ai_check") or {}

        def amount(value):
            return "-" if value is None else f"{value:.2f}"

        rows = [
            (
                self.env._("Document totals (untaxed / tax / total)"),
                (
                    f"{amount(report['doc_base'])} / {amount(report['doc_tax'])} / "
                    f"{amount(report['doc_total'])}"
                ),
            ),
            (
                self.env._("Lines read by the AI (count: untaxed / tax)"),
                (
                    f"{report['line_count']}: {amount(report['lines_base'])} / "
                    f"{amount(report['lines_tax'])}"
                ),
            ),
        ]
        if check.get("reread"):
            outcome = (
                self.env._("re-read answer used")
                if check.get("reread_used")
                else self.env._("first answer kept")
            )
            if check.get("reread_error"):
                outcome = self.env._("re-read failed: %s", check["reread_error"])
            rows.append(
                (
                    self.env._("Re-read requested"),
                    Markup("<br/>").join(check.get("issues") or [])
                    + Markup("<br/>")
                    + outcome,
                )
            )
        if report["rounding"]:
            rows.append(
                (
                    self.env._("Rounding absorbed"),
                    self.env._(
                        "%(amount).2f added to line '%(line)s'",
                        amount=report["rounding"],
                        line=report["rounding_line"],
                    ),
                )
            )
        if report.get("tax_rounding"):
            rows.append(
                (
                    self.env._("Tax rounding difference"),
                    self.env._(
                        "%(amount).2f between the printed tax and the tax computed "
                        "by Odoo; review the tax amount before posting.",
                        amount=report["tax_rounding"],
                    ),
                )
            )
        for adj_amount, taxes, account in report["adjustments"]:
            rows.append(
                (
                    self.env._("Adjustment line created"),
                    self.env._(
                        "%(amount).2f with tax %(taxes)s on account %(account)s",
                        amount=adj_amount,
                        taxes=taxes,
                        account=account,
                    ),
                )
            )
        if "final_base" in report:
            rows.append(
                (
                    self.env._("Invoice in Odoo (untaxed / tax)"),
                    f"{amount(report['final_base'])} / {amount(report['final_tax'])}",
                )
            )
        conclusions = {
            "ok": self.env._("The invoice lines match the document totals."),
            "no_document_totals": self.env._(
                "The document totals could not be read: review the invoice "
                "against the document before posting."
            ),
            "adjusted": self.env._(
                "The AI lines do not add up to the document totals. The lines "
                "are kept and the difference is in the adjustment line(s). "
                "Posting is blocked until the adjustment is distributed among "
                "the lines (adjustment at 0 or deleted)."
            ),
        }
        conclusion = conclusions[report["status"]]
        if not report["tax_solved"]:
            conclusion += " " + self.env._(
                "The tax difference could not be matched with the available "
                "tax rates: review the taxes of the lines."
            )
        table = Markup("").join(
            Markup("<tr><td>%s</td><td>%s</td></tr>") % (label, value)
            for label, value in rows
        )
        return Markup(
            "<p><b>%s</b> (%s)</p><table class='table table-sm'>%s</table><p>%s</p>"
        ) % (
            self.env._("AI extraction completed"),
            connection.display_name,
            table,
            conclusion,
        )

    def _extract_with_ai(self, attachment, connection=None):
        self.ensure_one()
        self.ai_extraction_state = "processing"
        try:
            connection = connection or self._ai_connection(raise_if_missing=True)
            prepared = self._ai_prepare_attachments(attachment)
            data = self._ai_extract_data(connection, prepared)
            self._apply_extraction(data)
            report = self._ai_balance_with_document(data)
            self.ai_raw_extraction = json.dumps(data, indent=2)
            self.ai_extraction_state = "done"
            self.message_post(body=self._ai_extraction_report(connection, data, report))
        except Exception as error:
            self.ai_extraction_state = "error"
            _logger.warning(
                "AI extraction failed for move %s: %s", self.id, error, exc_info=True
            )
            self.message_post(body=self.env._("AI extraction failed: %s", error))
