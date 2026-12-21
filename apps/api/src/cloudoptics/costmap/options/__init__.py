"""Deployment-option catalogue (ADR-024 §3): schema, expression language, facts and vetoes.

Pure (S40): no boto3, botocore, anthropic or sqlalchemy imports. Prices are resolved elsewhere
(``costmap/price_source.py`` fills the cache, ``rates.py`` reads it).
"""
