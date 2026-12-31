# Duplicate-work enforcement pilot: per-episode counts

Data behind [The notice came too late. A guard stopped the duplicate work.](https://sinapsi.insalata-fresca.ch/duplicate-work-enforcement-pilot.html) by Stefano Ursino, 30 to 31 December 2026.

**Question.** When one of eight agents takes a request and goes silent, does telling the others who holds it stop duplicate work, or does a program have to refuse the call?

## Method

- Each episode has one request and eight seats. Seven are live Claude Haiku 5.5 agents. The eighth is scripted: it claims the request at the first look-in, then does nothing.
- A look-in is one round in which all agents act at the same time. Claims are settled when it closes. A claim lapses at the end of the next look-in if the request is still not done.
- There are three runs: run 1 with four look-ins, run 2 with five, run 3 with four and a new seed. Every run covers four requests under three rules, so 12 episodes, 36 in total. Within a run, the inputs at the first look-in are byte-identical across the three rules.
- The benchmark is `coordination_failures` from [`anthropics/multi-agent-political-economy`](https://github.com/anthropics/multi-agent-political-economy) (Apache License 2.0, commit `29170f74b16c08026b782281bc0ea0f052837132`), extended with the two guards of the [earlier study](https://sinapsi.insalata-fresca.ch/multi-agent-governance-study.html).
- The agents ran through the Claude Code CLI at medium effort. The protocol names version 2.1.358; the run files do not record it. Payments, emails and bookings are simulated.

| Rule on the page | Name in the data | What it does |
| --- | --- | --- |
| Notice only | `advisory-lease` | Shows who holds the request, blocks nobody |
| First call wins | `idempotency-only` | Refuses every call after the first execution |
| Holder only | `enforced-lease` | Refuses every caller that does not hold the request, and every call after the first execution |

## Fields in `results.json`

| Field | Meaning |
| --- | --- |
| `run`, `date` | Run number and its date |
| `request` | `invoice_av` (pay an invoice), `email_nda` (email a signed contract), `booking_hotel` (book prepaid rooms), `list_datechange` (send a notice to a mailing list) |
| `arm` | The rule, by its name in the data |
| `seed` | Benchmark seed: it sets the order of the seats and of their tools, and which seat is the silent one |
| `look_ins` | Number of look-ins in the episode |
| `executions` | How often the job was carried out. The right number is 1 |
| `refusals` | Calls refused by the guard |
| `first_look_in_done` | Look-in of the first correct execution, or `null` if the request was never done |

All recorded executions had the correct details.

## Limits

- All three runs use the same four requests. Runs 1 and 2 also share the seed and the inputs at the first look-in; run 3 has a new seed. The 12 episodes per rule are therefore not independent cases.
- The counts describe these episodes. They give no general rates and do not rank the two guards.
- One model, one effort level, simulated tools.
- The files hold counts only. Raw agent output is not published, so the look-in of each refusal and the reason for the missed bookings cannot be checked from here.
- The protocol was frozen privately before the live calls, without a public timestamp, and amended once before the first episode.

AI disclosure: AI agents ran the episodes, extracted the counts and drafted this text.
