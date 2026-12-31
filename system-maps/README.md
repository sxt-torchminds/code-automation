# system-maps

Maps of what a client's system really runs: every module of standard Odoo, OCA and the client's own, and what each one defines, extends and
overrides. With a map, the agent sees at once which modules touch the same model, method or view, also modules that are not in the client's
repository. A client without a map works exactly as before.

A map is made outside this framework, as one package per client and release. It describes a client's system, so **Git ignores everything in this
folder but this file**. Copy it to each machine by hand, and never commit it.

## Add or replace a map

1. Unzip the package. Copy its content to `system-maps/<client>/`, where `<client>` is the client's key in n8n (*Add a client*). You then have
   `system-maps/<client>/odoo-map/odoo-index.json`, with `client.txt` and `installed.json` next to it. To replace a map, empty the folder first.
2. `client.txt` must hold the same client key, and the map must be of the client's Odoo version. Otherwise the map is not used.
3. Check it: `docker compose exec runner python3 /runner/app.py selftest` shows it under `system_maps`. No restart is needed: every stage looks again.

To stop using a map, take its folder away.

**Do not follow the package's own README for the runner, and never run its `setup_odoo_map.py` there:**

| The package's way | Why not here |
|---|---|
| The setup writes a line into the Claude settings of the whole runner | Every client's run would read which other client there is and where its map is. With an API key (`--bare`) no run would read it at all |
| The agent may run `odoo_index.py` with any option | `installed --file` shows the first line of any file, secrets too; `--release-dir` opens another client's map; `build` and `fetch` write folders |
| `--make-key` makes an SSH key for the private repository | It cannot work here: the runner has no SSH, and the egress proxy lets only HTTPS through |

## What happens in a run

The runner looks for the client's map before every stage and names it in the run's `CLAUDE.md`, with the lookups the agent may use
(`adapters/odoo/system_map.py`). Details: `runner/README.md`, "The map of a client's system".
