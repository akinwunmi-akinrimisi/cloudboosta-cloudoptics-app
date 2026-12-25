"""Jira Cloud issues from a recommendation (PRD v2 4b-JIRA, ADR-033).

- ``client``: Atlassian's documented OAuth 2.0 (3LO) and Jira REST v3 requests, nothing else.
- ``adf``: the issue's summary and description (Atlassian Document Format).
- ``tokens``: the stored tokens (encrypted, bound to the row) and their renewal.
- ``service`` and ``routes``: connecting a site, choosing the project, creating issues.
- ``jobs``: the issue is created by a queued job, from its outbox row (``jira_issue_link``).
"""
