"""Load the repo's .env so the web server and the Kafka workers start with the same settings."""

from pathlib import Path

from dotenv import load_dotenv

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


def load_env(path: Path = ENV_FILE) -> None:
    """Load variables from .env. Variables already set (by the shell or Docker Compose) win."""
    load_dotenv(path)
