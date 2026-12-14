"""Keep tests away from the developer's real services.

app.main and the stream workers load the repo's .env, which may point at a local Postgres or Kafka. Tests
must not read or write those, so blank both before any app module is imported; load_env never overrides a
variable that is already set. Tests that need a database or Kafka set them up explicitly.
"""

import os

os.environ["DATABASE_URL"] = ""
os.environ["KAFKA_BOOTSTRAP_SERVERS"] = ""
