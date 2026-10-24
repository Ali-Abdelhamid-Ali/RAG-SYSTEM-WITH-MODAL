# Grounded citation repair (commissioning 43)

Commissioning 43 returned a grounded Vault answer with no source identifiers or
citations after one successful generation. The content-free regression fixture
`test/scr/integrations/fixtures/grounded_commission43.json` retains the observed
failure and manifest, including the authorized chunk ID; it contains no question,
prompt, excerpt, answer, credential or inference replay.

The root causes are **(a), partially, and (c)**. The existing pinned template
already requested source identifiers, but the assembler supplied only opaque IDs,
without S-labels or an explicit marker format. There was no extraction/fallback
step: `SqlResultSealer` encrypted raw answer bytes, and `view_answer` projected
only those bytes. This was not an existing extractor stripping a supported
marker format (b).

`scr/runner/prompt.py` now adds explicit `[S1]` guidance and a label/ID pair for
each excerpt, in reranked order. The existing pinned prefix and deployment pins
remain unchanged; the full assembled prompt, including guidance and labels, is
bound by `assembled_prompt_digest` and the fresh generation permit. An empty
grounded prompt is refused. Existing negotiated no-evidence decisions still
select general before generation; unnegotiated empty evidence still refuses.

`scr/runner/dispatcher.py` saves only the exact selected prompt IDs and assembled
digest in `ack_json.prompt_evidence`. It retains **all** text/rerank dependencies
in the manifest and SQL ledger for authorization, even when only a subset reaches
the prompt. It saves no prompt or excerpt text in this metadata.

`scr/exchange/results.py` validates that snapshot against the frozen manifest
and extracts `[S1]`, `(S1)`, `S1:` and `«S1»` markers. Authorized marker references
produce `model-asserted` citations. With no recognized authorized markers, every
actual prompt excerpt produces an `evidence-derived` citation, in prompt rank
order. Unknown labels never become source IDs. Missing, empty, duplicate, foreign,
question-only or digest-mismatched evidence refuses sealing. No citation path
calls generation or changes the model's answer text.

New grounded ciphertext decrypts to `assistant-answer-v1\n` followed by canonical
JSON with `answer`, `citations` and the ordered `evidence` IDs. Citations contain
`label`, `dependency_id` and `attribution`. The existing AES-GCM result envelope,
AAD/provenance binding, receipt behavior and retention bounds remain intact.
Neither citations nor the answer are put in the cleartext result transport,
Raven reference card, realtime events or logs.

The only Bridge runtime edit is `vault.py:view_answer`: after its existing live
authorization and AEAD verification, it validates the structured payload against
authorized manifest dependencies and projects `answer_mode` and `citations`.
Malformed structured payloads deny access. Historical plain-text Vault entries
remain readable through their existing live gates; no citations are invented for
them because their exact prompt subset was not recorded. General views explicitly
return `citations: []`. No old answer is regenerated or resealed by this change.

The checked-in acceptance harness's `positive()` / `student_a_view` predicate
requires ready status, matching Vault ID, nonce, course, chapter and lesson in
answer text. It does not implement commissioning 43's separate >=1 citation
check. The regression test preserves that exact content predicate on synthetic
text and additionally requires >=1 authorized structured citation; neither the
harness nor its requirements were weakened. The offline end-to-end test proves
the actual new ciphertext reaches the native Vault view with its citations.

Roll out the Press reader before enabling new grounded ciphertext producers,
then roll the RAG gateway/sealer and dispatcher together. A new sealer paired
with an old dispatcher refuses absent prompt-evidence metadata. No SQL or outer
wire schema, key, model, Modal image, template pin or acceptance operator code changes are
required. RAG roll required: **yes** (gateway and dispatcher). Operator image
rebuild: **no**. Press redeploy required: **yes**. Live commissioning remains a
separate operator action; no live question was submitted during this repair.

Reproduce offline checks from the repository root:

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" -m pytest test/scr/integrations/test_v2_runner.py test/scr/integrations/test_v2_general_status.py test/scr/integrations/test_evidence.py test/contracts/assistant_v2/test_general_status.py test/end_to_end/test_a0_offline_flow.py bridge/tests -q
"$PY" -m pytest test bridge/tests -q
"$PY" -m pytest test/boundaries/test_tracked_inputs.py -q
"$PY" -m ruff check scr/runner/prompt.py scr/runner/dispatcher.py scr/exchange/results.py bridge/raven_chat_bridge/vault.py test/contracts/assistant_v2/test_general_status.py test/end_to_end/test_a0_offline_flow.py test/scr/integrations/test_evidence.py test/scr/integrations/test_v2_runner.py bridge/tests/test_v2_runtime.py
make lint-ratchet PY="$PY"
git diff --check
```

The targeted/Bridge run passed **652** tests. The single full run completed with
**7,635 passed, 282 skipped, 3 xfailed, 1 xpassed, 4 subtests passed**, and one
inherited failure: main had force-tracked the ignored adoption-actor note. Its
contents are preserved in the published native deployment prerequisites document;
the ignored standalone file was removed. The complete affected tracking suite
then passed **33** tests. No timing failures or tests were waived, and the full
suite was not repeated under `briefs/wp/land-fast.txt`. Changed-file Ruff,
the **105/105** ratchet and both worktree/staged whitespace checks passed.
