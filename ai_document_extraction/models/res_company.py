# Copyright 2026 VSL
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import fields, models


class ResCompany(models.Model):
    _inherit = "res.company"

    ai_extraction_connection_id = fields.Many2one(
        "ai.connection",
        string="AI Document Extraction Connection",
    )
    ai_fuzzy_match_threshold = fields.Integer(
        string="AI Partner Match Threshold",
        default=85,
    )
    ai_extraction_adjustment_account_id = fields.Many2one(
        "account.account",
        string="AI Extraction Adjustment Account",
        check_company=True,
        help="Account of the adjustment line created when the lines read by the "
        "AI do not add up to the document totals. Use a suspense account that "
        "must be zero at closing. Empty: the expense/income account of the lines.",
    )
