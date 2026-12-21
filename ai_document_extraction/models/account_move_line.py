# Copyright 2026 VSL
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import fields, models


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    ai_extraction_adjustment = fields.Boolean(
        string="AI Extraction Adjustment",
        copy=False,
        readonly=True,
        help="Line created by the AI extraction to cover the difference between "
        "the lines read and the document totals. While it has an amount the "
        "invoice cannot be posted.",
    )
