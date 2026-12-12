"""A LiteLLM proxy callback that writes every standard logging payload unchanged.

Each payload is appended as one JSON line to the file named by CAPTURE_PATH, tagged
with the callback that produced it. Configure it in the proxy's `litellm_settings` as
`callbacks: ["capture_callback.handler"]`, with this directory on PYTHONPATH.
"""

import json
import os

from litellm.integrations.custom_logger import CustomLogger


class PayloadWriter(CustomLogger):
    def _write(self, callback: str, kwargs: dict) -> None:
        record = {
            "callback": callback,
            "standard_logging_object": kwargs.get("standard_logging_object"),
        }
        with open(os.environ["CAPTURE_PATH"], "a", encoding="utf-8") as file:
            file.write(json.dumps(record, default=str, sort_keys=True) + "\n")

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        self._write("success", kwargs)

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        self._write("failure", kwargs)


handler = PayloadWriter()
