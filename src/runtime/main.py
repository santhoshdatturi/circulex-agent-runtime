import asyncio
import logging

from runtime.worker.temporal_worker import run_worker


def main() -> None:
    """CLI entrypoint invoked by `circulex-agent-runtime.service`."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
