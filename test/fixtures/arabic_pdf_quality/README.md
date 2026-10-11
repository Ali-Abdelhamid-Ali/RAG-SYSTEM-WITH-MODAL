# Arabic text-layer PDF disagreement controls

These are synthetic, non-patient documents, visually checked against their
source strings during the 2026-10-04 extraction diagnostic. They test preservation
of numbers and negation, not medical correctness.

- `quartz-arabic.pdf`: CoreText/Quartz, Arabic-Indic numeric control.
- `fpdf-arabic.pdf`: FPDF2 2.8.5 + HarfBuzz/Arial, Arabic-Indic control.
- `fpdf-ascii.pdf`: same second producer, ASCII numeric control.
- `*-poppler.txt`: recorded default UTF-8 pdftotext output (Poppler 25.03.0).

The test deliberately expects parser disagreement to reject extraction; neither
parser is taken as the ground truth. Source PDFs remain unchanged. Diagnostics,
visual verification and known limitations are described in
`docs/implementation/extraction-quality-20261004.md`.
