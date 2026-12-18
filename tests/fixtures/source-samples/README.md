# Source Samples

These files are examples of the three evidence formats as their producers publish or emit them, and of the S3 event that announces a delivered file. They are kept so that the input profiles, and the registration contract in `docs/raw-object-registration.md`, can be checked against something other than our own synthetic data. None of them is a real export from an AWS account, and none is used by the example scenarios or their expected answers. `docs/source-compatibility.md` explains what each one shows. The samples published by AWS and the payloads written by LiteLLM keep their own licences, listed in `THIRD-PARTY-NOTICES.md` at the top of the repository.

Every sample has one of three evidence levels, and a level is never upgraded without new evidence:

| Level | Meaning |
| --- | --- |
| Official example | Published by the producer in its documentation. It shows the documented shape, often with placeholders, and proves nothing about what a live system writes. |
| Local emitter observation | Written by the actual producing software, run locally with mocked provider responses. It validates that software's output at the recorded version, not the provider's behavior or billing. |
| Sanitized real export | Taken from a real account and sanitized. **No sample has this level yet.** |

A sample from an AWS-owned sample repository is an official example of the weaker, secondary kind: AWS published it, but not as reference documentation.

## Bedrock Model Invocation Logs

All were retrieved on 30 November 2026 and are reproduced unchanged. The examples were extracted programmatically from the published pages, not retyped, and the sample file is byte-identical to its upstream file.

| File | Level | Source | Notes |
| --- | --- | --- | --- |
| `bedrock/aws-docs-log-entry-format.json` | Official example | Bedrock User Guide, [Log entry format](https://docs.aws.amazon.com/bedrock/latest/userguide/model-invocation-logging.html#model-invocation-log-format) | The reference example. Its `requestId` is a placeholder that is not hexadecimal, and the bodies are empty objects. |
| `bedrock/aws-docs-request-metadata.json` | Official example | Bedrock User Guide, [Per-request metadata tagging](https://docs.aws.amazon.com/bedrock/latest/userguide/cost-mgmt-request-metadata.html) | AWS calls it abbreviated. Its `input` and `output` are `"...": "..."` placeholders, so it has no token counts. |
| `bedrock/aws-docs-distillation-invoke-model.json` | Official example | Bedrock User Guide, [model distillation, option 2](https://docs.aws.amazon.com/bedrock/latest/userguide/distillation-data-prep-option-2.html) | Its `accountId` is the placeholder `XXXXX`. |
| `bedrock/aws-samples-log-lake-20250618T191959438Z.json.gz` | Official example (secondary) | [aws-samples/sample-log-lake-for-compliance](https://github.com/aws-samples/sample-log-lake-for-compliance/blob/8dd5720d4b731854a617b5d164f694ff6751b140/log_lake/deploy_from_here/demo_data/bedrock/20250618T191959438Z_14e8eb987f077da5_bedrock_invocation_log.json.gz), MIT-0 licence. Upstream path `log_lake/deploy_from_here/demo_data/bedrock/20250618T191959438Z_14e8eb987f077da5_bedrock_invocation_log.json.gz`, added in commit `8dd5720d4b731854a617b5d164f694ff6751b140` and unchanged at `110201d96fdb83cf870350738c634c80b6108fcd`, the repository head on 30 November 2026. SHA-256 `6c52561ffb324d500f56323fd5795141f070c9f661f19080c2380a8d78353a89` (2,790 bytes), identical to the upstream file at both commits; decompressed, `220b7db0938b2ca63cb6523e74d4896138a79cda5ea4cbad49c0485e159d16c6`. | The original gzipped file: two newline-terminated records, a full inference-profile ARN as `modelId`, and `inferenceRegion`. Its authors scrubbed the identities. It looks like a real delivery, but we did not obtain it from an account, so it is not a real export. |

## LiteLLM Logging Payloads

LiteLLM 1.111.1 on Python 3.11.18 ran locally on 30 November 2026 against `litellm/capture/stub.py`, a local server that answers in the shape of the Bedrock Runtime Converse and InvokeModel APIs. No request left the machine, no model was called and the AWS credentials were the placeholder keys from AWS's own documentation. The payloads are LiteLLM's `StandardLoggingPayload` objects exactly as its callbacks received them. The only change is that local filesystem paths inside error tracebacks were replaced with `<site-packages>` or `<capture-dir>`.

| File | Level | How it was produced |
| --- | --- | --- |
| `litellm/proxy-1.111.1-standard-logging-payloads.jsonl` | Local emitter observation | The LiteLLM proxy (`litellm --config litellm/capture/config.yaml`), with a throwaway PostgreSQL 16 container for virtual keys and teams (Prisma client 0.11.0) and `litellm/capture/capture_callback.py` as a callback. A team and a virtual key restricted to one model were created through the proxy's admin API. Five calls were then sent: a success, a success with prompt-cache tokens, a call the stub throttled, a call the proxy refused before dispatch because the key may not use the model, and a master-key call to a cross-region inference profile. |
| `litellm/sdk-1.111.1-standard-logging-payloads.json` | Local emitter observation | `litellm/capture/capture_sdk.py`: the LiteLLM SDK without the proxy, covering Converse, a cross-region inference profile, cache tokens, the InvokeModel route and a throttled call, plus one call answered by LiteLLM's own `mock_response`, which reaches no provider. |
| `litellm/sdk-1.111.1-otel-spans.json` | Local emitter observation | The spans from LiteLLM's OpenTelemetry integration during the SDK capture. Only the first success and the throttled failure were exported, so this file is incomplete. |

The captures do not cover streaming responses, LiteLLM's own storage integrations (S3, GCS and others), retries or fallbacks, guardrails, cache tokens on the InvokeModel route, or any provider other than Bedrock.

**Reproducibility.** `litellm/capture/README.md` documents the procedure, and the capture is now scripted: `requirements.txt` pins the whole environment, `run_proxy_capture.py` performs the proxy capture from checks to teardown, and `capture_sdk.py` the SDK capture. The committed files above are the original captures of 30 November 2026, kept unchanged at their evidence level:

- The proxy file came from the same configuration, callback, team, key and five requests, run step by step with `curl` rather than by the script, against a Converse-only version of the stub whose Converse answers were the same.
- The SDK files came from an earlier `capture_sdk.py` that waited a fixed second after each call instead of waiting for the call's payload, and whose output was sanitized by hand. That earlier script is not included.

**Verification of the scripts (30 November 2026).** A new virtual environment was built from `requirements.txt` with `pip install --no-deps`, and `pip check` found no broken requirements. Both scripts were run in it, and their output was compared with the committed files:

- **Proxy:** five payloads, each matched to its request, and four requests at the stub. The proxy, stub and container were all gone afterwards.
- **SDK:** six payloads, each matched by call id.
- **Findings:** identical in every payload. The comparison covered status, model, model group and route, token counts including the cache detail, error class and normalized error, presence of the provider request id, key alias, key metadata, team alias, the caller-declared application id and whether the trace id came from `traceparent`.
- **Field structure:** identical, except for the HTTP request headers that the proxy records under `requester_metadata.headers` and `requester_custom_headers`. These differ because the script sends its own `user-agent` and an `x-litellm-call-id`, and `urllib` adds `accept-encoding` and `connection` where `curl` sent `accept`.

The recaptures were not committed, because they add no evidence beyond the files above.

### Scenario Capture (1 December 2026)

A second, separate capture recorded what the proxy logs when a request is retried, falls back to another deployment, reuses a client call id or meets conflicting metadata. It ran `litellm/capture/run_proxy_scenarios_capture.py` in a fresh environment built from the same `requirements.txt`, with LiteLLM 1.111.1 on Python 3.11.18, against the same stub. The proxy used `litellm/capture/config-scenarios.yaml`, which adds router retries, a model group whose only deployment always fails and a fallback from it to a group in `us-west-2`. Every model request went to the stub on 127.0.0.1, and the credentials were AWS's placeholder keys. The files above were not touched.

| File | Level | How it was produced |
| --- | --- | --- |
| `litellm/scenarios/proxy-1.111.1-scenario-standard-logging-payloads.jsonl` | Local emitter observation | The callback's output for ten requests: 12 payloads, written exactly as for the first capture and sanitized the same way. |
| `litellm/scenarios/proxy-1.111.1-scenario-stub-attempts.jsonl` | Local emitter observation | Every provider attempt the stub answered: path, HTTP status, the `x-amzn-RequestId` it issued, the region in the attempt's SigV4 credential scope and its flaky tag. This is the ground truth the payloads are compared with. |
| `litellm/scenarios/proxy-1.111.1-scenario-summary.json` | Derived | For each request: the HTTP status and LiteLLM response headers the client received, the stub's attempts and a digest of every payload written during the request's window, with whether its call id matched the one sent. |

Requests were sent one at a time. After each, the script waited until the payload file had been quiet for four seconds, so the number of payloads per request was observed, not assumed. The run that produced these files checked the counts that two earlier exploratory runs had observed, and matched them. The original five-request capture was rerun against the extended stub and passed every one of its checks. The keys, the team and the call ids are throwaway local values. No key appears in any file. `litellm/capture/validate_scenarios.py` checks every committed payload against the stub's attempts, the configured deployments and the captured metadata outcomes, and `tests/unit/test_litellm_capture_evidence.py` runs it offline. A later live rerun with that validation active passed and was not committed.

## S3 Events Through EventBridge

Both files were retrieved on 17 December 2026 from the S3 User Guide's [EventBridge event message structure](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ev-events.html) page. They were extracted programmatically from the page's code blocks, not retyped. The only change is that trailing spaces at the ends of lines were removed and a final newline added; the JSON is otherwise unchanged.

| File | Level | Source | Notes |
| --- | --- | --- | --- |
| `s3-eventbridge/aws-docs-object-created.json` | Official example | The "Object created" example. SHA-256 `255937c459697d721d8ffef90dae8bcbc71edc8f305a8ae8b9e5c64b71ee30ec` (1,061 bytes). | Reason `PutObject`, event version `1.3`, with a version id, size, ETag and sequencer. The bucket carries `aws-generated-tags`, a field registration ignores. The key, `example-key`, has no characters that would show whether keys are URL-encoded. |
| `s3-eventbridge/aws-docs-object-created-multipart-upload.json` | Official example | The "Object created (CompleteMultipartUpload)" example. SHA-256 `57a4e1dc4d7dcd31702355cafb0da8f4969d98ee5298e2f1a9b7ee68c92f4a8d` (897 bytes). | Reason `CompleteMultipartUpload`, event version `1.3`, with a `multipart-upload-event-data` block holding only the upload id. Its ETag ends in `-9`, the multipart form that is not an MD5 digest of the content. |

The examples show the documented shape only. The account ids, bucket, key, version ids and request ids are placeholders, and nothing here shows what a live bucket sends, how often an event is repeated, or whether a real key is URL-encoded.

## CUR 2.0 Data Exports

| File | Level | Source | Notes |
| --- | --- | --- | --- |
| `cur2/aws-docs-export-manifest.json` | Official example | AWS Data Exports User Guide, [manifest example](https://docs.aws.amazon.com/cur/latest/userguide/dataexports-manifest.html), retrieved 30 November 2026 | The manifest of one export execution. It lists two columns and one Parquet data file. |

**There is no row-level CUR sample.** None was found in the material searched on 30 November 2026: the CUR 2.0 table dictionary and its column pages, the Data Exports delivery and manifest pages, the Data Exports API reference, the Bedrock cost-management pages, two AWS blog posts on Bedrock cost attribution and the AWS sample repository `sample-cur-iam-principal-bedrock-tracking`. They give column definitions, an example manifest and aggregated query results, but no data file or rows. Row-level compatibility therefore cannot be shown from this material, and no rows have been invented here. `docs/source-compatibility.md` links each source.
