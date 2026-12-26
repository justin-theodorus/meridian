# Prometheus targets

The recorder runs on an instance of its own, so the stack's Prometheus has to be told where it is.
Write the private address of its metrics port to `recorder.yml` in this directory, which git ignores:

```yaml
- targets: ["10.0.0.5:9464"]
```

Prometheus picks up a new or changed file without a restart. Without the file it scrapes no recorder.
The port has no authentication, so it must be reachable only over a private network.
