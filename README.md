# tuda suda VPN

Independent Telegram VPN service. This initial PR is a bootstrap, not a production VPN service.

## Run locally

Requires Python 3.12+. Create a virtual environment and install:

```sh
python -m venv .venv
# Activate the virtual environment for your OS.
pip install -e '.[dev]'
cp .env.example .env
# Set BOT_TOKEN and ADMIN_IDS locally. Never commit .env.
python -m tudasudavpn.bot
```

/start reports that the service is not launched. /admin is available only in a private chat to IDs explicitly configured in ADMIN_IDS. This initial command has no business mutations. No payment or VPN provisioning is enabled.

```sh
pytest
ruff check .
```

See [roadmap](docs/ROADMAP.md). Existing LICENSE is preserved.
