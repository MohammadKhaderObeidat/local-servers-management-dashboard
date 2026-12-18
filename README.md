# Local Servers Management Dashboard

A small web dashboard for macOS that switches local LLM servers and their models on and off, and shows what they cost the machine while they run.

It manages two kinds of server:

- **Ollama**: start and stop the server, and load or unload each installed model.
- **vLLM**: start and stop one server per model, each on its own port.

It also shows live CPU, memory, GPU, swap, network and disk graphs, and a process list from which you can end your own apps and processes.

The dashboard is one Python file and one HTML file. It uses the Python standard library only, so there is nothing to install.

## Features

- An on/off switch for the Ollama server and for every Ollama model. A model that is on stays in memory until you switch it off.
- An on/off switch for every vLLM model. Models listed in `config.json` appear first, followed by models found in the Hugging Face cache.
- A free port is picked automatically when the configured vLLM port is taken.
- A start that fails shows the root error from the server log next to the switch.
- A model that is still starting can be switched off again.
- Six live graphs covering the last three minutes: CPU, memory, GPU, swap, network and disk.
- A process list, grouped by app or shown per process, sorted by CPU or memory, with an End button that asks for confirmation.
- Light and dark mode, following the system setting.

## Requirements

- macOS (the dashboard reads system figures with `top`, `iostat`, `vm_stat`, `ioreg`, `netstat` and `lsof`)
- Python 3
- [Ollama](https://ollama.com), vLLM, or both

## Setup

1. Clone the repository:

   ```sh
   git clone https://github.com/MohammadKhaderObeidat/local-servers-management-dashboard.git
   cd local-servers-management-dashboard
   ```

2. Create your own configuration file:

   ```sh
   cp config.example.json config.json
   ```

3. Edit `config.json` and set the paths to the `ollama` and `vllm` programs on your machine. `config.json` is ignored by git, so your local paths stay on your machine.

## Run

Use any one of these:

- Double-click **Local Servers.app**. It starts the dashboard in the background and opens it in the browser.
- Double-click **start.command**, which does the same.
- Run it in a terminal:

  ```sh
  python3 server.py
  ```

  Then open <http://127.0.0.1:8088>.

To stop the dashboard, choose **Close the dashboard** at the bottom of the page. Servers and models that are on keep running.

## Configuration

| Key | Meaning |
| --- | --- |
| `dashboard_port` | Port of the dashboard. The `DASHBOARD_PORT` environment variable overrides it. |
| `ollama.bin` | Path to the `ollama` program. |
| `ollama.host`, `ollama.port` | Address of the Ollama server. |
| `ollama.keep_alive` | How long a model stays in memory after it is switched on. `-1` keeps it until you switch it off. |
| `vllm.bin` | Path to the `vllm` program. |
| `vllm.host` | Address that vLLM servers listen on. |
| `vllm.base_port` | First port to try for a model that has no port of its own. |
| `vllm.default` | Model that starts when you switch on the vLLM server. |
| `vllm.discover_orgs` | Hugging Face organisations whose cached models are listed automatically. |
| `vllm.discover_exclude` | Regular expression for cached models to leave out of the list. |
| `vllm.models` | Models with their own served name, port and extra `vllm serve` arguments. |

## Security

- The dashboard listens on `127.0.0.1` only.
- Every request must carry a local `Host` header, and a local `Origin` header if it has one. Requests that change something must also carry an `X-Dashboard` header, which stops other websites from switching your servers.
- The dashboard ends only processes that belong to your user. It cannot end system processes or itself.

There is no login. Anyone who can use your user account on the Mac can use the dashboard.

## Files

| File | Purpose |
| --- | --- |
| `server.py` | The dashboard server and its API. |
| `index.html` | The dashboard page. |
| `config.example.json` | Template for `config.json`. |
| `Local Servers.app` | Launcher that starts the dashboard and opens it in the browser. |
| `start.command` | Same as the launcher, for the terminal or a double-click. |

At run time the dashboard writes `logs/` (server logs) and `seen-models.json` (the Ollama model list from the last run). Both are ignored by git.

## License

Licensed under the [Apache License 2.0](LICENSE).
