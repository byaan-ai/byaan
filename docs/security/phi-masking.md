# Remove PII

**Remove PII** removes personal identifiers from query results before they reach a model. It runs on the machine that runs Byaan and applies to both the in-app agent and MCP clients.

It is off by default and set per datasource, under **Remove PII** in the datasource's schema view.

| Mode | Identifier fields | Free text |
| --- | --- | --- |
| Off | Unchanged | Unchanged |
| Smart | Hidden | Names, dates of birth, addresses, phone numbers, emails and record numbers are replaced; everything else is kept |
| Strict | Hidden | Hidden |

```text
before  "Fatima called from 555-410-2296. Pain 4/10, Lachman negative, continue Eliquis."
after   "[NAME] called from [PHONE]. Pain 4/10, Lachman negative, continue Eliquis."
```

A change applies to the next query. Agents and MCP clients have no tool that can change the mode.

## Setup

Smart mode uses a local model, [`knowledgator/gliner-pii-base-v1.0`](https://huggingface.co/knowledgator/gliner-pii-base-v1.0) (Apache-2.0), pinned to one revision. Install it once:

```bash
uv sync --extra phi --inexact
uv run --extra phi python -m server.services.phi.detector --download
```

The model runs in one background process shared by all Byaan processes of the same user. It uses about 1.4 GB of memory, starts on first use and exits after 15 idle minutes. Smart mode needs macOS or Linux.

Without the model, Smart mode hides free text instead of returning it unmasked. The published Docker images do not include it.

## How it works

1. **Field names.** Fields such as `firstName`, `dob` or `phone_number` are hidden at any depth, including JSON stored in a string.
2. **Query tracing.** `SELECT first_name AS x` and `{$project: {x: "$firstName"}}` are followed, so `x` is hidden too, including numbers and object keys computed from an identifier. Counts stay visible. A query that cannot be traced is refused, as are `PIVOT` and functions that turn fields into rows, such as `jsonb_each`.
3. **Text.** Patterns find phone numbers, emails, SSNs, dates of birth and HL7 patient segments. The local model finds names and addresses. Names found in a result's fields are also removed from its text.
4. **Medical terms.** Terms such as "Baker cyst" and "Lachman negative" are kept. Add your own words, such as a product name, under **Words that are never names**.

Sample rows and values are removed from schemas while masking is on, and the values in saved dashboard filters are replaced by their count.

## Check that it works

Each result carries `"phi_masking": "smart"` or `"strict"`. Every masked or withheld query also adds a line to `server/.data/remove-pii.log`, with counts only:

```json
{"time": "2026-01-05T10:00:00+00:00", "tool": "execute_sql_query", "source": "…", "mode": "smart", "status": "masked", "removed": {"HIDDEN": 4, "NAME": 2}, "ms": 160}
```

Set `BYAAN_REMOVE_PII_LOG` to write it elsewhere.

If the settings cannot be read or masking fails, the result is withheld. While masking is on, tool errors are not sent to telemetry.

Manual **Redact** rules apply over MCP as well, in every mode.

## Benchmark

```bash
uv run --extra phi python -m server.evals.phi.run --details
```

The notes are invented. These 75 were written after the rules were final and were not used to adjust them:

| | Identifiers caught | Other words wrongly removed |
| --- | --- | --- |
| Patterns only | 10 of 58 | 0 of 562 |
| Model only | 57 of 58 | 27 of 562 (4.8%) |
| Smart mode | 57 of 58 (98.3%) | 17 of 562 (3.0%) |

The miss was "bill" in "good morning its bill did you get my message". Words removed by mistake were mostly rare medical names, such as "Schatzker". On a 4-core CPU limit, a short note takes about 70 ms and 50 rows with long notes about 4 seconds; repeated text is cached.

This is a small synthetic set. Measure on your own data before relying on it.

## Limits

- Smart mode will miss some names. Use Strict where a miss is not acceptable.
- This is not HIPAA de-identification. Visit dates, record IDs, ages and states are kept, and Safe Harbor covers more identifier types than this feature does.
- It guards against accidental exposure, not a determined attacker: filters still run on real values, so repeated queries can confirm a guess.
- It covers the SQL, MongoDB, DuckDB, DynamoDB and Databricks query tools, saved queries, dashboard filter options and schema samples. It does not cover skill APIs, external MCP servers, dashboard screenshots, saved monitor findings, or what a user types into a chat.
- Dashboards shown to users are not masked.

Smart mode is weaker on call transcripts, above all when they are stored word by word. Use Strict for datasources that hold them.
