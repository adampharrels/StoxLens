"""Kafka streaming for live market data.

One ingestor process holds the single Alpaca connection a free account allows and publishes every bar to
Kafka. Downstream consumers (storage, intraday alerts, the browser WebSocket gateway) read the topic
independently, so adding a consumer never touches the ingestor. Streaming is optional: without
KAFKA_BOOTSTRAP_SERVERS the app keeps its direct Alpaca connection for the live chart.
"""
