# Operations guide

跨模块定位请先查仓库内的 [系统操作地图](../../docs/ops-map.md)。本手册保留发布与监控步骤，地图只做索引，不复制操作细节，也不新增生产权限。

## Recommended server layout

```text
/opt/investment-system/
  repo/
  env/staging.env
  env/production.env
  data/staging/
  data/production/
  releases/{environment}/{sha}/
  state/{environment}/
  backups/
```

Environment files, data and backups stay outside Git and use restrictive modes.
Use a separate loopback port and copied or synthetic data for staging. On a small
ECS, staging may run only during acceptance tests. It must not mount production
data read-write.

## Release flow

1. Receive a manifest with full source SHA and image digest.
2. Verify image origin, digest and API contract.
3. Confirm backup status without exposing data.
4. Deploy staging and run health, authentication and read-only API checks.
5. Require explicit approval for production.
6. Deploy production and run smoke tests.
7. Roll back only the image on startup failure; restore data separately.
8. Record the final digest and results.

## Monitoring and ownership

Monitor container health/restarts/OOM, HTTP health/latency/5xx, memory/disk,
SQLite integrity/backup status, scheduled jobs, LiteLLM health and external-model
timeouts/rate limits/budget errors. Never automatically retry a potentially
chargeable model request.

Use a fingerprint based on repository, environment, normalized error class,
route and top stack frame to deduplicate incidents. Application code, data and
research-rule issues go to the investment repository. Docker, resource, TLS,
network and deployment issues go to this repository. Include deployment SHA,
environment, time, trace ID and redacted logs only.
