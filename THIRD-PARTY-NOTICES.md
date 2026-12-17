# Third-Party Notices

This project is licensed under the GNU Affero General Public License, version 3 only (`AGPL-3.0-only`), except for the material listed here. Each item below keeps its own licence and copyright notice and is not relicensed under the AGPL. All of it is test evidence under `tests/fixtures/source-samples/`, reproduced unchanged so that the input profiles and the registration contract can be checked against something other than this project's own synthetic data. None of it is installed with the package, and none of it is used by the demo, the example scenarios or their expected answers. `tests/fixtures/source-samples/README.md` records where each file came from, when it was retrieved and what it shows.

## Contents

- [AWS Sample Repository](#aws-sample-repository)
- [AWS Documentation Examples](#aws-documentation-examples)
- [LiteLLM Output](#litellm-output)
- [Other Material](#other-material)

## AWS Sample Repository

`tests/fixtures/source-samples/bedrock/aws-samples-log-lake-20250618T191959438Z.json.gz` is byte-identical to a file in [aws-samples/sample-log-lake-for-compliance](https://github.com/aws-samples/sample-log-lake-for-compliance), at commit `8dd5720d4b731854a617b5d164f694ff6751b140`. That repository is licensed under the MIT No Attribution licence:

```text
MIT No Attribution

Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.

Permission is hereby granted, free of charge, to any person obtaining a copy of
this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to
use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
the Software, and to permit persons to whom the Software is furnished to do so.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```

## AWS Documentation Examples

These files reproduce, unchanged, JSON examples published on docs.aws.amazon.com. Copyright Amazon.com, Inc. or its affiliates. The [AWS Site Terms](https://aws.amazon.com/terms/) state that code on docs.aws.amazon.com is licensed under [MIT-0](https://github.com/aws/mit-0) and the documentation itself under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). The examples are reproduced as code; if any is regarded as documentation, it is shared under CC BY-SA 4.0, with the attribution below.

| File | Source |
| --- | --- |
| `tests/fixtures/source-samples/bedrock/aws-docs-log-entry-format.json` | Amazon Bedrock User Guide, [Log entry format](https://docs.aws.amazon.com/bedrock/latest/userguide/model-invocation-logging.html#model-invocation-log-format) |
| `tests/fixtures/source-samples/bedrock/aws-docs-request-metadata.json` | Amazon Bedrock User Guide, [Per-request metadata tagging](https://docs.aws.amazon.com/bedrock/latest/userguide/cost-mgmt-request-metadata.html) |
| `tests/fixtures/source-samples/bedrock/aws-docs-distillation-invoke-model.json` | Amazon Bedrock User Guide, [model distillation, option 2](https://docs.aws.amazon.com/bedrock/latest/userguide/distillation-data-prep-option-2.html) |
| `tests/fixtures/source-samples/s3-eventbridge/aws-docs-object-created.json` | Amazon S3 User Guide, [EventBridge event message structure](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ev-events.html), "Object created" |
| `tests/fixtures/source-samples/s3-eventbridge/aws-docs-object-created-multipart-upload.json` | Amazon S3 User Guide, [EventBridge event message structure](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ev-events.html), "Object created (CompleteMultipartUpload)" |
| `tests/fixtures/source-samples/cur2/aws-docs-export-manifest.json` | AWS Data Exports User Guide, [manifest example](https://docs.aws.amazon.com/cur/latest/userguide/dataexports-manifest.html) |

The Bedrock and CUR examples were retrieved on 30 November 2026, and the S3 examples on 17 December 2026. Trailing spaces at the ends of lines were removed from the S3 examples, which are otherwise unchanged.

## LiteLLM Output

Four files under `tests/fixtures/source-samples/litellm/` are output written by LiteLLM 1.111.1 while it ran locally against a stub: `proxy-1.111.1-standard-logging-payloads.jsonl`, `scenarios/proxy-1.111.1-scenario-standard-logging-payloads.jsonl`, `sdk-1.111.1-standard-logging-payloads.json` and `sdk-1.111.1-otel-spans.json`. The error tracebacks inside them quote lines of LiteLLM's source code, which is distributed under this licence:

```text
MIT License

Copyright (c) 2023 Berri AI

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

None of the quoted code comes from LiteLLM's `enterprise` directory, which has a different licence. The capture scripts, stub and configuration in `litellm/capture/`, and the stub's attempt log and the summary in `litellm/scenarios/`, are part of this project.

## Other Material

- **Placeholder credentials.** The capture configuration uses the example access key `AKIAIOSFODNN7EXAMPLE` and its secret key from AWS's documentation, and the tests use the made-up key `AKIATESTNOTAREALKEY0`. Neither is a real credential.
- **`.gitignore`** starts from GitHub's Python template, which is published under CC0 1.0.
- **Dependencies.** No third-party package is included in this repository. The optional `agent` and `bedrock` extras install packages, pinned in `constraints/`, under the MIT, BSD, Apache 2.0, PSF and MPL 2.0 licences. Each keeps its own licence.
