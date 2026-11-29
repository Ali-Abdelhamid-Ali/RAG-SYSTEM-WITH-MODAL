# Question bank load configuration

Export and build with `python -m tools.load.question_bank.export_chunks --out chunks.jsonl` and
`python -m tools.load.question_bank.build chunks.jsonl --out questions.jsonl --count 5000 --seed 7 --typo-rate 0.05`.
The export must run in the API container. Course identifiers and available resources must be checked against the server.

Mount the JSONL into the k6 container and set `QUESTIONS_FILE` to its container path. The existing runner does not
forward or mount that variable automatically. With multiple k6 scenarios set `QUESTIONS_SCENARIO_OFFSETS` to a JSON
map of every scenario name to its distinct starting index. Set `QUESTIONS_OFFSET_RAVEN` to the size of each mobile
range: Raven starts at that offset within each scenario. Scenario offsets must be separated by at least twice that
value; the bank must contain enough rows for every planned iteration. Exhaustion and multiple bank questions in one
channel/iteration fail explicitly. Reserve unused ranges even when only one channel is used.

Mobile and burst select `lessons` when the exported resource has an LMS lesson; otherwise they search the course.
The API cannot select a public library file by its resource ID. Raven selects the matching course from its menu and
fails if the course title cannot be matched uniquely; it does not select a lesson. Other specialized journey probes
with explicit questions retain their existing behavior and are not bank-driven load questions.
