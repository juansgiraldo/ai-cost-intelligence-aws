"""Reading a client error's code and HTTP status, as botocore records them."""


def error_code(error: BaseException) -> tuple[str, int]:
    """The error's code and HTTP status, or empty values when it carries none."""
    response = getattr(error, "response", None)
    if not isinstance(response, dict):
        return "", 0
    details = response.get("Error")
    metadata = response.get("ResponseMetadata")
    code = details.get("Code") if isinstance(details, dict) else None
    status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
    return (code if isinstance(code, str) else ""), (status if isinstance(status, int) else 0)
