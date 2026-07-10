# INTEGRITY

Validates the biological entities a manuscript names against external authoritative
registries, and reports what those registries do and do not know.

It does not reason about biology. It asks HGNC, Cellosaurus and SciCrunch, and quotes
their answers. Every finding is a flag for human review. Nothing here calls a scientist
wrong.

## The user

A postdoc assembling the supplementary tables for a genomics paper, the week before
submission. Nobody checks whether the gene column of `Table_S1.xlsx` still says what it
said before Excel touched it, and nobody checks whether the cell line in the Methods is
secretly HeLa. Both errors are silent, both are cheap to catch, and neither is caught
today.

## The thing worth knowing

When Excel decides `SEPT2` is a date, it does not store the text `2-Sep`. It stores a
**typed date cell**.

```
A3: value=datetime(2026, 9, 2)   data_type='d'   is_date=True
A5: value=23100000000000         data_type='n'
```

That type is the evidence, and it exists nowhere else. Export the sheet to CSV and it is
gone. Read the manuscript PDF and it was never there, because the corruption lives in the
supplement, not the prose. This is why INTEGRITY ingests spreadsheets for gene symbols
rather than asking a model to read a paper.

Corruption is only ever *reported*, never *inferred*. A date cell is suspicious. It
becomes a finding when HGNC confirms the recovered symbol names a real gene:

```
TableS1!A3 holds '2026-09-02', which cannot be a gene symbol.
SEPT2 is a human gene (HGNC:7729, approved as SEPTIN2). Flag for human review.

TableS1!A9 holds '2026-07-25', which cannot be a gene symbol, but no
registry-backed reconstruction was found. Flag for human review.
```

The second line is the important one. `JUL25` is not a gene, so the tool declines to
claim corruption. A tool that resolves every date into a confident answer is a tool that
hallucinates.

## Run it on the paper that discovered the problem

In 2016 Ziemann, Eren and El-Osta screened the literature and found that Excel had been
silently eating gene symbols for years. Their Table S1 lists every affected supplementary
file, and records, for each one, an example of the conversion they observed.

Excel stored those records as typed date cells.

```bash
curl -sL 'https://static-content.springer.com/esm/art%3A10.1186%2Fs13059-016-1044-7/MediaObjects/13059_2016_1044_MOESM1_ESM.xlsx' -o TableS1.xlsx
integrity scan TableS1.xlsx
```

```
1213 cells cannot hold a gene symbol

   1107  confirmed       91.3%
     96  inconclusive     7.9%
     10  unrecoverable    0.8%

reconstructed symbols, confirmed by HGNC:
  SEPT1     x222   SEPTIN1 (HGNC:2879)
  MARCH1    x107   MARCHF1 (HGNC:26077)
  MARCH8    x96    MARCHF8 (HGNC:23356)
  SEPT2     x55    SEPTIN2 (HGNC:7729)
  SEPT9     x53    SEPTIN9 (HGNC:7323)
  SEP15     x50    SELENOF (HGNC:17705)
  SEPT5     x40    SEPTIN5 (HGNC:9164)
  SEPT7     x39    SEPTIN7 (HGNC:1717)

Every line above is a flag for human review. Nothing here asserts fault.
```

Fifteen seconds, 128 distinct registry lookups, and the file becomes machine-readable.
Pass `--all` to print every flagged cell.

This is not an accusation, and it should never be presented as one. The paper is *about*
this failure mode, its authors are the people who raised the alarm, and the column in
question is their own record of what Excel destroyed. That the corruption reached even a
file documenting the corruption is the clearest possible evidence that no amount of care
prevents it. Only tooling does.

Two things this file taught the tool, which no unit test had:

- `15-Sep` is **SEP15**, now SELENOF, not `SEPT15`. Septins stop at 14.
- `1-Mar` is genuinely ambiguous. It reconstructs to **MARCH1** (MARCHF1) *or* **MARC1**
  (MTARC1), and both are real genes. The tool reports both rather than picking one:

```
B3 holds '2005-09-01', which cannot be a gene symbol. SEPT1 is a human gene
(HGNC:2879, approved as SEPTIN1). It could equally be SEP1. Flag for human review.
```

The 96 remaining refusals are mostly `OCT1`, an alias shared by several genes, and tokens
such as `AUG1` that are not genes at all. The tool will not guess.

## Install

```bash
pip install -e .
```

## Use

```bash
# Gene symbols and RRIDs, mixed.
integrity check MARCH1 2-Sep RRID:AB_9999999999 TP53
```
```
PASS    MARCH1                 renamed (HGNC:26077, approved as MARCHF1)
REVIEW  2-Sep                  a date, not a gene symbol. Excel rewrites SEPT2 or SEPTIN2 or SEP2
REVIEW  RRID:AB_9999999999     unregistered at SciCrunch
PASS    TP53                   approved (HGNC:11998, approved as TP53)
```

```bash
# Cell lines, against Cellosaurus.
integrity cell-line SGC-7901 HeLa
```
```
REVIEW  SGC-7901               CVCL_0520 Contaminated. Shown to be a HeLa derivative (PubMed=...)
PASS    HeLa                   CVCL_0030
```

```bash
# A supplementary workbook. Add --all to print every flagged cell.
integrity scan Table_S1.xlsx
```

## The Stop hook

Most agent-verification patterns ask the model to check itself. This one does not.

`hooks/stop-hook.example.json` installs a Claude Code **Stop hook** that reads the final
message of a turn, extracts every biological entity the model asserted something about,
resolves each against its registry, and refuses to let the turn end if a registry
disagrees.

Given an answer that says *"MARCH1 is not a valid gene, so I dropped it. The gene 2-Sep
was upregulated. We used antibody RRID:AB_9999999999."*, the harness blocks:

```
Your answer asserts biology that no external registry backs:
  - You stated 'MARCH1' is not a gene, but HGNC records it as MARCHF1 (HGNC:26077).
  - '2-Sep' is a date, not a gene symbol. Excel rewrites SEPT2 or SEPTIN2 or SEP2 into this
    value. Report the recovered symbol instead.
  - RRID:AB_9999999999 does not resolve at SciCrunch.

Verify against the authorities and correct your answer. Run: integrity check MARCH1 2-Sep RRID:AB_9999999999
```

The model is not trusted to adjudicate. The registry is. The hook fails open: a turn it
cannot evaluate proceeds, and `stop_hook_active` guarantees it never blocks twice, so an
agent can never be trapped.

## Corpus scanning

`integrity.corpus` fans out headless `claude -p` invocations across a corpus. Claude reads
Methods prose and reports the entity names it finds, which is a language task. Claude is
never asked whether an entity is real, which is a lookup it is bad at. The registries
adjudicate. Each invocation reports `total_cost_usd`, so a scan carries its own price tag.

A three-paper run costs about $0.18 and takes about 43 seconds.

## What is true, and who said it

- Gene-name corruption got worse, not better: **19.6%** of papers carrying supplementary
  Excel gene lists were affected in 2016 (704/3,597), rising to **30.9%** of articles in
  2021 (3,436/11,117), with no decline after the 2020 HGNC renaming.
  [doi:10.1186/s13059-016-1044-7](https://doi.org/10.1186/s13059-016-1044-7),
  [doi:10.1371/journal.pcbi.1008984](https://doi.org/10.1371/journal.pcbi.1008984)
- **8.7%** of cell-line mentions (26,418/305,161) name a line on the problematic list, but
  only 3.3% in papers that use RRIDs.
  [doi:10.7554/eLife.41676](https://doi.org/10.7554/eLife.41676)
- **56%** of antibodies in the literature are not uniquely identifiable.
  [doi:10.7717/peerj.148](https://doi.org/10.7717/peerj.148)

## Prior art

[SciScore](https://sciscore.com) already sells gene, cell-line, RRID and sequence checks to
publishers, and does them well (cell-line recall 61.9%, precision 87.3%;
[doi:10.1016/j.isci.2020.101698](https://doi.org/10.1016/j.isci.2020.101698)). None of the
individual checks here are novel and this project does not claim they are.

What is claimed is the unification and the control plane: per
[arXiv:2507.17991](https://arxiv.org/abs/2507.17991) no single tool covers all the entity
categories in one interface, and no tool makes registry verification a precondition for an
agent finishing its turn.

## Registries and their licences

| Registry | Used for | Licence |
| --- | --- | --- |
| [HGNC](https://rest.genenames.org) | Human gene symbols | CC0 |
| [Cellosaurus](https://api.cellosaurus.org) | Cell lines | CC BY 4.0 |
| [SciCrunch](https://scicrunch.org/resolver) | RRIDs | Public resolver, no key |

The [ICLAC Register of Misidentified Cell Lines](https://iclac.org) is **CC BY-NC-ND 4.0**
and is therefore never downloaded, vendored or redistributed by this tool. Cellosaurus
ingests the same designations and republishes them under CC BY 4.0, so every cell-line
verdict is sourced there.

## Contracts, verified live

Each of these cost real debugging and is pinned by a test.

- **HGNC**: use exact `/fetch`, never `/search`. `/search/2-Sep` returns PSMB7 with score
  25.24, a false green on the corrupted token. Tiers are tried
  `symbol` then `prev_symbol` then `alias_symbol`, in that order, because `SEPT2` is a
  previous symbol of SEPTIN2 and *also* an alias of SEPTIN6. Any other order resolves it
  to the wrong gene.
- **Cellosaurus** exposes no top-level `problematic` field. The signal is a `comment-list`
  entry whose category is `Problematic cell line`. Code that reads a `problematic` field
  gets `None` for every line and silently passes all of them.
- **SciCrunch** answers an unregistered RRID with HTTP **404** and a well formed body
  reporting zero hits. That is an answer, not a transport failure.
- **`claude -p`** reports `subtype: "success"` even for an invocation that failed. Only
  `is_error` is authoritative. `--bare` strips the settings that carry authentication.

## Ethics

Cell-line and gene-symbol errors are overwhelmingly honest mistakes. The retraction notice
of the paper used to exercise this tool
([doi:10.1002/cam4.1520](https://doi.org/10.1002/cam4.1520), retracted by
[doi:10.1002/cam4.71011](https://doi.org/10.1002/cam4.71011)) says so directly:

> We did not find any evidence of misconduct by the authors.

INTEGRITY reports registry state. It labels findings `REVIEW`, never `ERROR`, and there is
a test asserting the words *error* and *fraud* never reach the output. Do not point it at
a living author's current work and publish the result.

## Tests

```bash
python -m pytest tests/ -m "not network"   # 108 unit tests
python -m pytest tests/ -m network         # live contract tests, hits real registries
```

The network tests are the ones that matter. They pin the behaviour of three external APIs
that all behave differently from how their documentation reads.

## Licence

MIT.
