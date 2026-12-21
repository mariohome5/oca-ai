1. Go to *Accounting > Vendors > Bills* (or *Customers > Invoices*).
2. Upload a single-page or multi-page PDF or image invoice, or attach it to a
   draft invoice and click **Extract with AI**.
3. When extraction finishes, *AI Extraction State* becomes **Done** and the
   partner, invoice date, reference, currency, and invoice lines are populated.
4. If the partner could not be matched automatically, click **Review
   Extraction** to select the partner and apply it to the draft move.

## Lines checked against the document totals

The printed totals (untaxed amount, tax and total) are read far more reliably
than the line detail: vision models tend to add informative breakdowns (for
example tolls and charges already included in an energy price) as extra lines,
or to drop rows of dense detail pages. The module therefore keeps the lines,
for analytic accounting, but never lets them change the taxable base:

1. **Arithmetic checks.** The extraction is checked: lines vs untaxed amount,
   VAT of the lines (their `tax_rate`) vs tax amount, and untaxed + tax vs total.
2. **One re-read.** If a check fails, the model is asked once more with its
   previous answer and the failed checks. The answer with the smaller mismatch
   is used.
3. **Rounding.** A difference of up to 0.02 is supplier rounding and is added
   to the largest line.
4. **Adjustment line.** A larger difference becomes one or two lines named
   *AI extraction adjustment (to be distributed)* on the adjustment account,
   with the tax rates needed so that the invoice untaxed amount and tax equal
   the document. A banner warns about it and **the invoice cannot be posted**
   while an adjustment line has an amount: distribute it among the lines and
   leave the adjustment line at 0 or delete it.
5. **Chatter report.** Every extraction posts a table with the document
   totals, what the lines read by the AI add up to, whether a re-read was
   requested and why, the rounding absorbed and the adjustment created, and
   the resulting invoice amounts. When an invoice with an adjustment is posted,
   a second message records who resolved it and the posted amounts. The raw
   extraction, including the checks (`ai_check`), stays in the *AI Extraction*
   tab.
