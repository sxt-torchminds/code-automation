# egress

A small proxy (Squid) that is the runner's only way to the internet.
It allows only the sites in `allowlist.txt`: the Anthropic API, GitHub, and later each client's development system.
Everything else is refused.

| File | Purpose |
|---|---|
| `Dockerfile` | Builds the proxy image |
| `squid.conf` | Proxy settings: allow only the listed sites, no caching, logs to the console |
| `allowlist.txt` | One allowed host per line |
