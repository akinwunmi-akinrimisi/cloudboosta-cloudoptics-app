"""Cost map S5b workload profile (ADR-024 §2): query plan, features, calibration, Lambda memory.

Pure (S40): no AWS, database or model calls. The job that reads CloudWatch and stores the
profile is ``costmap/profile_jobs.py``, outside this package, through ``costmap/cw_reader.py``.
"""
