# keel-stack `keel-prober`

Runs the **script and plugin probes** of `keel-stack build` and exports the results as Prometheus metrics. Standard library Python, published as `ghcr.io/neobangllc/keel-stack-prober:<version>` (public, amd64 and arm64). HTTP / TCP / DNS / TLS probes run on blackbox_exporter instead. The user guide is [docs/probes.md](../../docs/probes.md).

- Config: `KEEL_PROBER_CONFIG` (default `/etc/keel-prober/config.json`, generated as `generated/hub/prober/config.json`).
- Mount the directory that holds `stack.yml` at `/etc/keel-prober/stack` (read-only). Script probes and team plugins are read from there. Built-in plugins ship in the image under `/app/plugins`.
- `KEEL_PROBER_TOKEN` is required: the prober refuses to start without it. `GET /metrics` and `POST /-/reload` need `Authorization: Bearer <token>`. `GET /healthz` is public.
- Every probe runs on its own schedule (`every_seconds`) with a hard timeout (the process group is killed), at most `max_concurrency` (8) at a time. A scrape only reads the last results; it never starts a check, and no endpoint runs a command.
- A probe sees only the variables its config names (from the prober's environment or literal values), plus `PATH`, `HOME`, `LANG`, `KEEL_PROBE_NAME` and `KEEL_PROBE_TIMEOUT_SECONDS`.

Probe contract: exit code 0 = ok. The last stdout line may be `{"ok": bool, "message": str, "latency_ms": num, "metrics": {name: num}}`.

Metrics: `keel_probe_success`, `keel_probe_duration_seconds`, `keel_probe_latency_seconds`, `keel_probe_exit_code`, `keel_probe_last_run_timestamp_seconds`, `keel_probe_info{message}`, `keel_probe_metric{name}`, `keel_probe_runs_total{result}`, `keel_prober_up`.
