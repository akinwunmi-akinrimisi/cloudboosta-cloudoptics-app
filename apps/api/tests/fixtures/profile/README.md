# Workload profile fixtures (plan Task 7)

Hand-made series and hand-computed expected features for `tests/test_profile_features.py`.
Each series is described, not listed: `start`, `period` (s), `length` (points), a `default`
value (`null` = no point) and `rules` that set the value of every point whose UTC weekday
(Monday = 0) and hour match; `points` sets single points by offset. Metric keys follow
`plan.series_key`; the account and Region are made up.

Expected values were worked out by hand from the patterns (the arithmetic is in each
fixture's `working` lines) and checked to 1e-9.

- `diurnal_web.json`: an Auto Scaling group behind an ALB, 28 days. Weekdays 09:00-16:59 UTC
  100 requests an hour, every other hour 10. Minute tier: 1 a minute, ten minutes at 101.
- `spiky_worker.json`: a Lambda function fed by an SQS queue, 28 days. 3,600 messages at
  02:00-02:59 UTC each day, none otherwise; minute tier 60 a minute in that hour.
  The queue's depth and age have points from 00:00 on the first day, so the queue existed
  and its first two hours are zero messages (YEAR-DEMAND review round 1 S2). No series of
  the function has a point before 02:00, so its concurrency is read over 670 hours.
