# Example Scenarios

Each directory here is a small, self-contained scenario: a `scenario.json` manifest, its four reference files and its evidence. Each one shows how the program handles one evidence or billing problem. All data is synthetic. Run any of them with the installed command:

```sh
ai-cost-intelligence run --input examples/scenarios/ownership-conflict --output ./output/ownership-conflict
```

Every scenario starts from the same base: one fictional Bedrock account in October 2026, one model, two requests estimated at 0.20 and 0.40 USD, one complete invocation log, one final invoiced bill of 0.60, and two owners identified by IAM role. Each scenario isolates one main problem in that base. Most cannot show their problem with the base alone, so they also carry supporting changes, such as an extra request, a second model or extra bill lines. The table lists both, so that every difference from the base can be accounted for.

| Scenario | Main problem | Supporting changes | What the report shows |
| --- | --- | --- | --- |
| `duplicate-evidence-files` | One invocation record is delivered in two log files. | The log is split into two files, a third request is added, and the bill rises to 0.80 to match. | The copy is a replay, counted once. The estimate equals the bill. |
| `gateway-disagrees-bill-matches` | The gateway reports fewer output tokens than the provider log and the bill. | A gateway source is added, both requests pass through the gateway, and ownership comes from the gateway's application identity instead of IAM roles. | The comparison matches, and financial review is still required. |
| `missing-price` | The rate card lacks an output price. | The second request uses a second, larger model with its own token counts and input rate, and the bill becomes 0.65. | The estimate is unknown, nothing is compared, and the cost-share allocation is blocked. |
| `usage-declared-incomplete` | The logs are declared incomplete. | The bill rises to 0.80, more than the logs explain. | The bill is not compared with partial usage, and nothing is allocated. |
| `malformed-record-in-complete-source` | One in-period log line is cut off. | A valid previous-month line is added to the same file. | The source becomes incomplete. The previous-month line is only excluded. |
| `revisions-listed-out-of-order` | Three bills are listed out of order. | Two provisional bills are added before the final one. | The `supersedes` chain decides, and the final bill is active. |
| `correction-after-final` | An invoiced correction supersedes the final bill. | The original final bill overcharges 5,000 output tokens (0.62). | The corrected bill is active and `adjusted`. |
| `unclassified-charge` | The bill adds a charge of an unknown type. | The bill also adds an identified tax line. | The tax is identified. The unknown charge is the residual and requires review. |
| `ownership-conflict` | Two mappings in force give one role to two applications. | The second request is made through a batch-worker role session, and a third application is added. | The request is in conflict. No financial review, but its share stays unallocated. |
| `provisional-only` | The only bill is provisional. | None: the bill's rows have no invoice id and the revision is declared not final. | It is compared and allocated, and flagged provisional without requiring review. |
| `delivered-litellm-gateway` | The gateway evidence is LiteLLM 1.111.1 logging payloads from two gateway deployments, and the provider logs are gzip files as Bedrock delivers them. | The manifest is `scenario-manifest/v2`, with a trusted gateway declaration per deployment. One deployment owns requests through governed administrator metadata, the other through an explicit key mapping. A refused call is added, and R1's caller declares another application. | Both requests correlate and are attributed: R1 by its governed application, R2 by its key. The refusal is excluded, and the caller's declaration does not decide. |
| `delivered-cur-export` | The bill is two CUR 2.0 export executions as delivered to S3: a provisional one in one gzip chunk and a final one in two, each with its AWS manifest. | The manifest is `scenario-manifest/v2`. A first, provisional bill is added. The final bill adds an excluded S3 row, and its output line costs 0.3000000003, so the allocation's monetary unit is 0.0000000001. | Every delivery check passes. The bill and allocation keep 0.3000000003 exactly. Both provisional rows are replaced, yet both charges appear in both bills. |

**`delivered-cur-export`** is run like any other:

```sh
ai-cost-intelligence run --input examples/scenarios/delivered-cur-export --output ./output/delivered-cur-export
```

Its `scenario.json` maps each local chunk to the S3 object URI it was delivered under, and names each execution's AWS manifest. The chunks are gzip-compressed CSV, so `gunzip -c sources/cur/cur-2026-10-final/bedrock-cur-00001.csv.gz` prints one. Like everything here, the chunks and manifests are synthetic. They were written for this scenario in the layout AWS documents for delivered exports, and were not copied from a real export. The bucket, account ids, execution ids and invoice id are fictional, and an AWS manifest carries no synthetic marker of its own, so `scenario.json` declares it.

**`delivered-litellm-gateway`** is run the same way. Each of its two `litellm/` files is JSON Lines in the form the reference capture callback writes: one wrapper object per line, holding LiteLLM's payload unchanged. Its `scenario.json` declares, for each gateway, the namespace, the LiteLLM version, the account and region of each routed deployment, and where authenticated application identity comes from, because the payloads cannot state any of these. The payloads are synthetic: they follow the layout of the LiteLLM 1.111.1 payloads captured locally, with fictional keys, hashes, call ids, request ids and addresses, and none comes from a real gateway. `gunzip -c sources/bedrock/invocations-2026-10.jsonl.gz` prints the provider logs.

The hand-calculated answers are in `tests/expected/scenarios/`, and `docs/testing.md` explains each scenario and the rules it demonstrates.
