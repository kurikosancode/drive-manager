"""Multi-account registry (Drive Manager Phase 0).

Maps an account name to its OAuth credential/token file pair:

    accounts:
      main:
        credentials_path: credentials.json
        token_path: token.json

One OAuth client can authorize many accounts (each account added as a
test user on the same consent screen); only the token files differ.
When accounts.yaml is missing or has no entry for an account, the
legacy config.yaml credentials/token paths serve as the "main" account,
so existing single-account setups keep working unchanged.
"""


class UnknownAccountError(KeyError):
    def __str__(self):
        return str(self.args[0]) if self.args else "Unknown account"


def _load_yaml(path):
    if not path:
        return {}
    import os

    if not os.path.exists(path):
        return {}
    import yaml

    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _main_fallback(config):
    return {
        "label": "Main",
        "credentials_path": config.get("credentials_path") or "credentials.json",
        "token_path": config.get("token_path") or "token.json",
    }


def load_registry(accounts_path="accounts.yaml", config_path="config.yaml"):
    """Return {account_name: {label, credentials_path, token_path}}.

    If accounts.yaml does not exist, the legacy config.yaml paths serve
    as a synthetic "main" account. Once the file exists it is the whole
    registry (even if empty), so deleting "main" really deletes it.
    """
    import os

    config = _load_yaml(config_path)
    data = _load_yaml(accounts_path)
    registry = {}
    for name, entry in (data.get("accounts") or {}).items():
        entry = entry or {}
        registry[str(name)] = {
            "label": entry.get("label") or str(name),
            "credentials_path": entry.get("credentials_path") or f"credentials_{name}.json",
            "token_path": entry.get("token_path") or f"token_{name}.json",
        }
    if not registry and not (accounts_path and os.path.exists(accounts_path)):
        registry = {"main": _main_fallback(config)}
    return registry


def list_accounts(registry):
    return list(registry)


def get_account(name, registry):
    """Look up an account (exact, then case-insensitive)."""
    if name in registry:
        return registry[name]
    lowered = {k.lower(): v for k, v in registry.items()}
    if name and name.lower() in lowered:
        return lowered[name.lower()]
    known = ", ".join(registry) or "(none)"
    raise UnknownAccountError(f"Unknown account '{name}'. Known accounts: {known}")


def resolve_paths(name, registry):
    """Return (credentials_path, token_path) for an account."""
    entry = get_account(name, registry)
    return entry["credentials_path"], entry["token_path"]


def _validate_name(name):
    name = str(name or "").strip()
    if not name or any(c in name for c in " \t/\\"):
        raise ValueError("Account name must be non-empty, with no spaces or slashes.")
    return name


def _raw_accounts(accounts_path):
    return dict(_load_yaml(accounts_path).get("accounts") or {})


def _write_accounts(accounts, accounts_path):
    import yaml

    with open(accounts_path, "w", encoding="utf-8") as f:
        yaml.safe_dump({"accounts": accounts}, f, sort_keys=False)


def _find_key(accounts, name):
    if name in accounts:
        return name
    for key in accounts:
        if str(key).lower() == str(name).lower():
            return key
    return None


def _materialize(accounts, name, config_path):
    """Ensure `name` exists in the raw dict, materializing the implicit
    "main" fallback (legacy config paths) when needed."""
    key = _find_key(accounts, name)
    if key:
        return key
    if str(name).lower() == "main":
        accounts["main"] = _main_fallback(_load_yaml(config_path))
        return "main"
    known = ", ".join(accounts) or "(none)"
    raise UnknownAccountError(f"Unknown account '{name}'. Known accounts: {known}")


def register_account(name, credentials_path, token_path, accounts_path="accounts.yaml",
                     label=None, config_path="config.yaml"):
    """Add (or update) an account in accounts.yaml and return its entry."""
    name = _validate_name(name)
    accounts = _raw_accounts(accounts_path)
    if not accounts and name.lower() != "main":
        # First explicit file: keep the legacy main account alongside.
        accounts["main"] = _main_fallback(_load_yaml(config_path))
    accounts[name] = {
        "label": label or name,
        "credentials_path": credentials_path,
        "token_path": token_path,
    }
    _write_accounts(accounts, accounts_path)
    return accounts[name]


def rename_account(old, new, accounts_path="accounts.yaml", config_path="config.yaml"):
    """Rename an account in the registry (credential/token files on disk
    keep their names and paths). Returns the entry under the new name."""
    new = _validate_name(new)
    accounts = _raw_accounts(accounts_path)
    existing = _find_key(accounts, new)
    old_key = _find_key(accounts, old)
    if existing is not None and existing != old_key:
        raise ValueError(f"Account '{new}' already exists.")
    old_key = _materialize(accounts, old, config_path)
    renamed = {}
    for key, entry in accounts.items():
        if key == old_key:
            entry = dict(entry or {})
            if entry.get("label") in (None, old_key):
                entry["label"] = new
            renamed[new] = entry
        else:
            renamed[key] = entry
    _write_accounts(renamed, accounts_path)
    return renamed[new]


def update_account(name, credentials_path=None, token_path=None, label=None,
                   accounts_path="accounts.yaml", config_path="config.yaml"):
    """Update label and/or credential/token paths for an account."""
    accounts = _raw_accounts(accounts_path)
    key = _materialize(accounts, name, config_path)
    entry = dict(accounts[key] or {})
    if credentials_path:
        entry["credentials_path"] = credentials_path
    if token_path:
        entry["token_path"] = token_path
    if label:
        entry["label"] = label
    accounts[key] = entry
    _write_accounts(accounts, accounts_path)
    return entry


def delete_account(name, accounts_path="accounts.yaml", config_path="config.yaml"):
    """Remove an account from the registry. Credential/token files and
    reports/<account>/ + logs/<account>/ are left untouched on disk."""
    accounts = _raw_accounts(accounts_path)
    key = _find_key(accounts, name)
    if key is None:
        if str(name).lower() == "main":
            _write_accounts({}, accounts_path)  # delete the implicit fallback too
            return
        known = ", ".join(accounts) or "(none)"
        raise UnknownAccountError(f"Unknown account '{name}'. Known accounts: {known}")
    del accounts[key]
    _write_accounts(accounts, accounts_path)
