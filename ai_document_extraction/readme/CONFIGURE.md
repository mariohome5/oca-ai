1. Create or configure an *AI Connection* under *Settings > Technical > AI > AI
   Connections* using your preferred vision-capable AI connection provider.
2. Link the AI connection either:
   - Per journal: in *Accounting > Configuration > Journals*, open a purchase or
     sales journal and set **AI Document Extraction Connection** under the
     *Advanced Settings* tab.
   - Company-wide: in *Accounting > Configuration > Settings*, under the **AI
     Document Extraction** section, select the default **AI Connection** and
     adjust the **Partner Match Threshold** (default: `85`).
3. For PDF rendering via `pdf2image`, make sure `poppler-utils` (`pdftoppm`) is
   installed on the system.
4. Optionally set the **Adjustment Account** in the same section. It receives
   the adjustment line created when the lines read by the AI do not add up to
   the document totals (see *Usage*). Use a suspense account that must be zero
   at closing, for example `555000` in the Spanish chart. When empty, the
   expense/income account of the lines is used.
5. The system parameter `ai_document_extraction.max_pages` caps how many PDF
   pages are sent to the model (`0` or unset: all). Keep it at or below the
   image limit of the vision server (vLLM `--limit-mm-per-prompt`).
