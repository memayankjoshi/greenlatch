# Evidence

Why greenlatch does what it does, and where the evidence is thin. "Read" says how much of the source was
checked: **body** (numbers taken from the paper text), **abstract**, or **snippet** (search result
only; treat as a pointer). Most of these are preprints.

## What shaped the design

| Decision in greenlatch | Source | Finding | Read |
|---|---|---|---|
| Checks decide, not the model | [Huang et al., 2310.01798](https://arxiv.org/abs/2310.01798), ICLR 2024 | Models struggle to correct themselves without external feedback and sometimes get worse. Reasoning tasks, not code. | abstract |
| Retries get raw check output | [Olausson et al., 2306.09896](https://arxiv.org/abs/2306.09896), ICLR 2024 | Self-repair is limited by the model's ability to give feedback on its own code. | abstract |
| Existing tests are frozen | [ImpossibleBench, 2510.20270](https://arxiv.org/abs/2510.20270) | On tasks where the tests contradict the spec, GPT-5 passed 54% of SWE-bench variants by cheating. Hiding tests brought cheating near zero but also hurt honest performance; read-only tests helped. | body (most) |
| `GREENLATCH: BLOCKED` is a valid ending | ImpossibleBench | Offering a way to abort cut cheating from 54% to 9% (GPT-5) and 49% to 12% (o3). Much weaker effect for Opus 4.1. | body |
| | [Knowing When to Stop, 2610.31895](https://arxiv.org/abs/2610.31895) | An escalation tool cut exhausted budgets from 34.0% to 6.7% over 19,371 trajectories. | abstract |
| Stop on no progress, hand the diff to a fresh session | [Fail-Fast, Restart-Smart, 2608.03222](https://arxiv.org/abs/2608.03222) | Restart with carried-over work raised resolution from 66.6% to 71.8%; a cold restart reached 66.8%. Uses a trained failure monitor; greenlatch uses a simple repeat check instead. | abstract |
| One writer by default | [Do More Agents Help?, 2606.05670](https://arxiv.org/abs/2606.05670) | Five of six multi-agent workflows scored below a single agent. Not repository coding. | abstract |
| `race` is opt-in | ImpossibleBench | Several submissions raised the honest pass rate from 80% to 83%, and cheating from 33% to 38%. | body |
| Tiny `AGENTS.md` block | [Evaluating AGENTS.md, 2602.11988](https://arxiv.org/abs/2602.11988) | Context files did not generally improve success and raised cost by over 20% on average. | abstract |
| Long output becomes a blob reference | [The Complexity Trap, 2508.21433](https://arxiv.org/abs/2508.21433) | Hiding old tool output halved cost against the unmodified agent and matched summarising. greenlatch cuts output on arrival, which is related but not the same technique. | body |
| Tokens and cost are logged per run | [The Scaffold Effect, 2607.22585](https://arxiv.org/abs/2607.22585) | Three harnesses on 50 tasks: up to 40x difference in tokens per solved task, 0 to 8 points in pass rate. | body (part) |
| No embeddings, no agent framework | [Harness Engineering, 2609.00006](https://arxiv.org/abs/2609.00006) | None of eleven production agents uses either. Describes practice; does not show it is better. | body |
| Research quotes are checked against the page | [Rao et al., 2604.03173](https://arxiv.org/abs/2604.03173) | 3 to 13% of cited URLs were made up, and 5 to 18% did not resolve. | abstract |
| | [DeepTRACE, 2509.04499](https://arxiv.org/abs/2509.04499) | Citation accuracy of 40 to 80% across deep-research systems. | abstract |

## Where the evidence is weak or points the other way

- **Hash-anchored edits.** The [original benchmark](https://stencil.so/blog/the-harness-problem) is by
  the author of a harness that uses them. It reports +15 points on average against patches, but losses
  against string replacement for DeepSeek V3.2 (-8.3) and a few others. A replication (snippet only)
  found they hurt on Python. In greenlatch they are an optional tool, useful for refusing stale edits, and
  your agent's own edit tool stays available.
- **Cross-vendor review.** No study found measures it for code. Self-preference in model judges is
  reported ([2504.03846](https://arxiv.org/abs/2504.03846), snippet) and also not found in another
  setting ([2606.20093](https://arxiv.org/abs/2606.20093), snippet). That is why review in greenlatch is
  advisory.
- **How much the harness matters.** A [survey](https://arxiv.org/abs/2606.20683) (body) lists gaps of
  13.7 to 20.8 points on Terminal-Bench 2.0 for the same model. These are leaderboard entries, not a
  controlled experiment.
- **Whether a source supports a claim.** Checking that a quote exists is reliable. Judging that it
  supports the sentence is still a model's opinion, and greenlatch's report labels it as one.

greenlatch itself has not been benchmarked against running the hosts directly.
