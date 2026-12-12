"""Multi Worker HTTP entry point."""

from ai_coding_harness.api.app import create_app
from ai_coding_harness.api.serve import serve_http
from ai_coding_harness.server.multi_runtime import get_settings, open_http_runtime


def main() -> None:
    settings = get_settings()
    serve_http(create_app(settings, open_http_runtime), settings)


if __name__ == "__main__":
    main()
