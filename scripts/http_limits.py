"""Bound external HTTP response bodies before decoding or parsing them."""

MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def read_http_body(response, *, truncate=False) -> bytes:
    data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        if truncate:
            return data[:MAX_RESPONSE_BYTES]
        raise ValueError("HTTP response exceeds 2 MiB")
    return data
