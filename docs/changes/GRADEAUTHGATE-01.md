# Insight grading authentication

`sew insight grade` and `sew insight regrade` probe each distinct broker-backed
extractor or judge before starting the grading stages. A failed sign-in returns
exit status 2 and identifies the role and broker provider to restore. The probe
is excluded from grading call limits, cost records, and checkpoints.

During grading, `--auth-failure-threshold` sets how many consecutive
`harness_auth_failed` replies stop the invocation. The default is 5. A successful
reply or a different failure resets the count. At the threshold, grading stops
starting work, lets active calls finish, and returns exit status 3. Restore the
sign-in and resume to retry missing items using the saved successful checkpoints.
For `sew insight regrade`, rerun with `--resume`.
