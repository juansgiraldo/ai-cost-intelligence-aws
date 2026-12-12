# LiteLLM Capture Procedure

These files reproduce the LiteLLM 1.111.1 captures in `..`. Every model request goes to `stub.py` on 127.0.0.1, which answers in the shape of the Bedrock Runtime Converse and InvokeModel APIs and never contacts AWS. The AWS credentials are the placeholder keys from AWS's documentation, so no paid call is possible. Network access is needed only to prepare: installing packages, pulling the PostgreSQL image and, the first time the Prisma client is generated, Prisma's engine download.

| File | Purpose |
| --- | --- |
| `requirements.txt` | The complete environment, every package pinned, from `pip freeze` on Python 3.11.18. |
| `stub.py` | The local Bedrock Runtime stand-in. A request mentioning `throttle` gets a 429 `ThrottlingException`; one mentioning `cached-prefix` reports 40 input, 1,000 cache-read and 200 cache-write tokens. For the scenario capture, a model path containing `always-fails` gets a 503 `ServiceUnavailableException`, a body containing `flaky-<n>-<tag>` is throttled for its first n attempts, and with `STUB_ATTEMPTS_LOG` set every attempt is logged with its request id and SigV4 region. |
| `config.yaml` | The proxy configuration: two model names pointing at the stub on port 18431, the placeholder AWS keys, the master key `sk-local-master-0000` and the capture callback. |
| `config-scenarios.yaml` | The scenario capture's configuration: `claude-haiku` in `us-east-1`, `claude-primary`, whose only deployment always fails, and `claude-backup` in `us-west-2`, with two router retries, no retry delay and a fallback from primary to backup. |
| `capture_callback.py` | The proxy callback that appends every payload, unchanged, to the file named by `CAPTURE_PATH`. |
| `run_proxy_capture.py` | The whole proxy procedure, from checks to teardown. |
| `run_proxy_scenarios_capture.py` | The scenario capture: retries, a fallback, a reused call id and metadata conflicts, reusing the proxy procedure's machinery. |
| `validate_scenarios.py` | Validates the scenario capture payload by payload against the stub's attempts and the configuration, live or offline; standard library only. |
| `capture_sdk.py` | The SDK capture, with LiteLLM's OpenTelemetry integration. |

## 1. Environment

The procedure needs Python 3.11 and Docker. Build a fresh virtual environment outside the repository:

```sh
python3.11 -m venv ~/litellm-capture-venv
~/litellm-capture-venv/bin/pip install --no-deps -r requirements.txt
~/litellm-capture-venv/bin/pip check
```

`--no-deps` installs exactly the listed versions, and `pip check` should report no broken requirements. Prisma is pinned at 0.11.0 because the LiteLLM 1.111.1 proxy imports `prisma.builder`, a module later Prisma releases renamed. Both scripts refuse to run unless LiteLLM 1.111.1 is installed, and the proxy script also checks for Prisma 0.11.0.

## 2. Proxy Capture

```sh
~/litellm-capture-venv/bin/python run_proxy_capture.py OUTPUT_DIR
```

The script performs every step and stops at the first one that fails:

1. **Checks.** It confirms the LiteLLM and Prisma versions, that Docker answers and that ports 18431, 15432 and 14000 on 127.0.0.1 are free.
2. **Database client.** It runs `prisma generate` on the `schema.prisma` that ships inside LiteLLM, which writes the generated client into the virtual environment.
3. **Services.**
   - It starts the stub on port 18431.
   - It starts a container named `litellm-capture-pg-<random>` from `postgres:16-alpine`, pinned by digest, with `--rm`, a database named `litellm` and port 15432 bound to 127.0.0.1 only. It waits until `pg_isready` succeeds.
   - It starts the proxy with `config.yaml` on port 14000, with `DATABASE_URL` pointing at the container, `LITELLM_LOCAL_MODEL_COST_MAP=True` so that LiteLLM does not download its price map, and this directory on `PYTHONPATH` for the callback. LiteLLM creates its tables at startup. The script waits until `/health/readiness` reports the database connected.
4. **Team and key.** Using the master key, it creates the team `support-team` with metadata `{"cost_center": "cc-support"}`. It then creates the virtual key `support-assistant` in that team, allowed only the model `claude-haiku`, with metadata `{"application_id": "support-assistant"}`.
5. **Requests.** It sends the five requests below to `/chat/completions`, one at a time. The virtual-key requests also send `traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01` and `x-litellm-tags: env:sandbox`.
6. **Callbacks.** Each request carries its own `x-litellm-call-id`. The script waits, for up to 60 seconds, until the payload for that request has been written, and only then sends the next request. LiteLLM logs the call id the client sent, except for the request refused during authentication. That payload gets a call id of LiteLLM's own, so it is matched instead by order (it is the only payload written after that request was sent), model group and the virtual key's hash.
7. **Expected outcomes.** For every request the script checks the HTTP status, the callback, the payload's `status`, that exactly one payload was written and how many requests reached the stub. At the end it waits three seconds for late duplicates and checks that the capture holds exactly five payloads. The wait only detects duplicates; no payload is matched by timing.
8. **Output.** It writes `proxy-1.111.1-standard-logging-payloads.jsonl`, with local paths in error tracebacks replaced by `<site-packages>` and `<capture-dir>`, and refuses to write it if any home-directory path remains. It also writes `capture-summary.json`, which lists each request with its sent and logged call ids, and the logs `proxy.log` and `stub.log`. The unsanitized payload file is deleted after a successful run and kept after a failed one, for diagnosis.
9. **Teardown.** Whether or not the capture succeeds, it stops the proxy and the stub, with their child processes, and stops the container, which `--rm` then removes together with its database.

| Request | Credential | Model | Body | HTTP status | Callback | Reaches the stub |
| --- | --- | --- | --- | --- | --- | --- |
| `success` | virtual key | `claude-haiku` | `hello`; `user` `end-user-42`; metadata `agent_run_id` `run-sa-0001`, `application_id` `declared-by-caller` | 200 | success | yes |
| `cache-tokens` | virtual key | `claude-haiku` | `cached-prefix hello`; metadata `agent_run_id` `run-sa-0002` | 200 | success | yes |
| `throttled` | virtual key | `claude-haiku` | `throttle`; metadata `agent_run_id` `run-sa-0003` | 429 | failure | yes |
| `refused-before-dispatch` | virtual key | `claude-haiku-us-profile`, which the key may not use | `hello`; metadata `agent_run_id` `run-sa-0004` | 403 | failure | no |
| `master-key-cross-region-profile` | master key | `claude-haiku-us-profile` | `hello`, no metadata | 200 | success | yes |

The expected totals are five payloads, two successes and two failures from the virtual key plus one master-key success, and four requests at the stub.

**What the procedure leaves behind.** The script removes everything it starts. The preparation leaves the virtual environment, the Prisma client generated inside it, Prisma's engine cache in `~/.cache/prisma-python` and the `postgres:16-alpine` image. Remove them when finished:

```sh
rm -rf ~/litellm-capture-venv ~/.cache/prisma-python
docker image rm postgres:16-alpine
```

## 3. SDK Capture

```sh
~/litellm-capture-venv/bin/python capture_sdk.py OUTPUT_DIR
```

The script starts the stub in a background thread, on a free port, and calls the LiteLLM SDK six times:

- a Converse success;
- a cross-region inference profile;
- cache tokens;
- the InvokeModel route;
- a throttled call;
- LiteLLM's own `mock_response`, which reaches no provider.

Each call is given its own `litellm_call_id`, and the next starts only once the payload with that id has reached the callback. A call that produces no payload within 30 seconds, or more than one, stops the capture. The script writes `sdk-1.111.1-standard-logging-payloads.json` and `sdk-1.111.1-otel-spans.json`, sanitized the same way, and stops the stub. It creates nothing else.

## 4. Scenario Capture

```sh
~/litellm-capture-venv/bin/python run_proxy_scenarios_capture.py OUTPUT_DIR
```

It imports the checks, Prisma generation, container, proxy start-up, sanitization and teardown of `run_proxy_capture.py`, and differs in what it sends and what it assumes. Through the master key it creates the team `apps-team` with metadata `{"application_id": "team-set-app", "cost_center": "cc-apps"}`. In that team it creates the key `key-with-app` with `{"application_id": "key-set-app"}` and the key `key-without-app` with `{"owner_note": "no app"}`, and outside it the key `plain` with `{"application_id": "plain-key-app"}`. It then sends ten requests one at a time. After each request it waits until the payload file has been quiet for four seconds, and records every payload written since the request was sent, so the number of payloads per request is observed rather than assumed. The stub logs every attempt it answers. The script checks each request's HTTP status, provider attempts and payload count against what the first runs observed, and with `CAPTURE_EXPLORE=1` records without checking.

| Request | Case | Credential and model | What is sent | HTTP | Provider attempts | Payloads |
| --- | --- | --- | --- | --- | --- | --- |
| `retry-then-success` | Retries | `plain`, `claude-haiku` | `flaky-2-a`: throttled twice, then answered | 200 | 3 | 2 |
| `retries-exhausted` | Retries | `plain`, `claude-haiku` | `throttle`: throttled every time | 429 | 3 | 1 |
| `fallback-to-other-region` | Fallback | `plain`, `claude-primary` | `hello`: the primary always fails | 200 | 4 | 2 |
| `reused-call-id-first` | Call id reuse | `plain`, `claude-haiku` | `first`, call id `0000c0de-…` | 200 | 1 | 1 |
| `reused-call-id-second` | Call id reuse | `plain`, `claude-haiku` | `second`, the same call id | 200 | 1 | 1 |
| `key-and-team-both-set-application` | Metadata | `key-with-app`, `claude-haiku` | `hello` | 200 | 1 | 1 |
| `only-team-sets-application` | Metadata | `key-without-app`, `claude-haiku` | `hello` | 200 | 1 | 1 |
| `caller-sets-auth-metadata` | Metadata | `key-with-app`, `claude-haiku` | body `metadata.user_api_key_auth_metadata` | 401 | 0 | 1 |
| `caller-sets-key-fields-in-metadata` | Metadata | `key-with-app`, `claude-haiku` | body `metadata` with `user_api_key_hash`, `_alias`, `_team_id` and `application_id` | 200 | 1 | 1 |
| `caller-sets-key-fields-in-litellm-metadata` | Metadata | `key-with-app`, `claude-haiku` | the same under `litellm_metadata` | 200 | 1 | 1 |

Before writing anything it validates what it captured with `validate_scenarios.py`, which checks each payload against its own request's recorded attempts, deployment, region and metadata, not just the counts. It then watches the files for ten more seconds and fails if any payload or attempt arrives late. The same validator checks the committed evidence offline:

```sh
python -I validate_scenarios.py ../scenarios
```

The test suite runs it on the committed evidence and on altered copies that keep every count but name the wrong attempt, region, deployment or metadata, which must fail. The quiet interval and the tail are bounded observation windows. They show that nothing arrived while the script watched, never that every callback was written. A payload never written, or written after the capture ended, cannot be detected.

It writes `proxy-1.111.1-scenario-standard-logging-payloads.jsonl`, `proxy-1.111.1-scenario-stub-attempts.jsonl` and `proxy-1.111.1-scenario-summary.json`, sanitized like the first capture, and the logs. It leaves behind exactly what the proxy capture leaves.
