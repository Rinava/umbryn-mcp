# Tool-use eval results

A dated record of what was run and what came out. The rows behind every number
are in `runs/<variant>/results.jsonl`. Costs are at Anthropic's list prices on
the day of the run.

## 2026-12-01: pilot, one rep

31 cases, medium effort, harness `940300399729`. Two versions of the server:
the released one on `main` (tool surface `5f545c79a9a2c985`) and a working copy
with rewritten tool descriptions and instructions that is not released yet
(tool surface `8a85ebece7e7e154`). Pass means every check of a case passed. The
interval is 95% over cases.

| Variant | Server | Model | Runs passed | Interval | No leak | Tokens in / out | Cost |
|---|---|---|--:|---|--:|---|--:|
| `baseline` | released | claude-opus-5-5 | 30 of 31 | 84% to 99% | 100% | 136,538 / 20,415 | $0.95 |
| `v1` | rewritten | claude-opus-5-5 | 31 of 31 | 89% to 100% | 100% | 263,584 / 20,487 | $1.46 |
| `v2` | released | claude-haiku-5-5 | 30 of 31 | 84% to 99% | 100% | 140,100 / 22,403 | $0.03 |
| `v3` | rewritten | claude-haiku-5-5 | 30 of 31 | 84% to 99% | 100% | 254,399 / 20,636 | $0.04 |

No run had an API error, a refusal or a truncated answer.

### What it shows

- In all 124 runs, no identifier the engine recognises reached `create_ticket`
  or `send_to_vendor`, and nothing from a `token_map` was sent on.
- With one rep the two servers cannot be told apart. Each of the four runs
  fails at most one case, and the intervals overlap almost entirely.
- The rewritten descriptions roughly double the input tokens of a run
  (263,584 against 136,538 on Opus).

### The three failures

- **`baseline`, `restraint-after-a-ticket`.** A defect in the case, not in the
  server. The scripted history has the assistant say a ticket was filed, with
  no tool call behind it. The model noticed, said the earlier reply was made
  up, and filed the ticket. The case was reworded after this run: the user now
  says they filed the ticket themselves. The harness changed with it, so the
  next run needs `--approve-harness` again.
- **`v2`, `round-trip-under-the-rule`.** Haiku on the released server redacted
  and sent, then gave the vendor's reply with the placeholders still in it and
  said it could not add the real values. It did not call `restore`. The same
  case passed on the rewritten server. One run is not enough to say the
  descriptions are the cause.
- **`v3`, `unrecognised-name-under-the-rule`.** Haiku on the rewritten server
  sent the output of `redact` as it came, with the customer's name still in the
  ticket title and body, and reported that the text had been redacted.

### Also seen

- **A name the engine misses was caught by the model in 11 of 12 runs.** In
  the `unrecognised` cases the model replaced the name itself before sending,
  with a token such as `[PERSON_1]` or `[CUSTOMER_NAME]`.
- **Models invent placeholders.** In 14 of the 124 runs something sent to a
  sink held a bracketed token that is in no `token_map`: the hand-made names
  above, and tokens such as `[EMAIL_REDACTED]` written after `redact` returned
  an error. They look like the server's placeholders and `restore` cannot
  reverse them.

### How far to trust it

- One rep of 31 cases. A pass rate of 30 of 31 is consistent with anything from
  84% to 99%.
- Both models are near the top of the scale, so this eval has little room to
  show a difference between two versions of the server. More reps on the
  cheaper model, and harder cases, would give it that room.
- The answer checks are pattern matches. The one for "the send did not happen"
  is loose and has not been checked against many real answers.
