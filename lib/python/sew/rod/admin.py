"""Admin controls for the private research desk deployment."""

from dataclasses import asdict, replace
from hashlib import sha256

from .accounts import read_document, write_document
from .attestations import AttestationStore
from .credentials import ALIASES, HOSTS, RunKeys
from .jobs import owner_id
from .request import RodError


class AdminSettings:
    def __init__(self, store, config):
        self.store = store
        self.config = config
        self.path = store.root / "settings.json"
        self.attestations = AttestationStore(store.root / "host-attestations.sqlite3")
        base = config.deployment
        self.providers = (
            set(HOSTS)
            | {setup.provider for setup in base.setups.values()}
            | base.disabled_providers
        )

    def deployment(self):
        with self.store.lock:
            base = self.config.deployment
            policy = read_document(self.path)
            bindings = self.attestations.bindings()
            enabled = policy.get("providers", {})
            return replace(
                base,
                disabled_providers=frozenset(
                    provider
                    for provider in self.providers
                    if not enabled.get(
                        provider, provider not in base.disabled_providers
                    )
                ),
                host_accounts=base.host_accounts
                | {credential: account for credential, account, _ in bindings},
                host_account_keys=base.host_account_keys
                | {credential: digest for credential, _, digest in bindings},
                attestations=base.attestations + self.attestations.list(),
                model_defaults=policy.get("models", {}),
            )

    def settings(self, resource, patch=None):
        policy = read_document(self.path)
        if resource == "providers":
            values = {
                provider: provider not in self.config.deployment.disabled_providers
                for provider in sorted(self.providers)
            }
            values.update(policy.get(resource, {}))
            if patch is not None:
                if any(
                    provider not in values or type(enabled) is not bool
                    for provider, enabled in patch.items()
                ):
                    raise RodError("Map known provider IDs to availability booleans.")
                values.update(patch)
        else:
            values = policy.get(resource, {})
            if patch is not None:
                for role, defaults in patch.items():
                    classes = {
                        entry["class"]
                        for entry in self.config.worker_classes.get(role, ())
                    }
                    if (
                        not classes
                        or not isinstance(defaults, dict)
                        or any(
                            name not in classes
                            or not isinstance(model, str)
                            or not model.strip()
                            for name, model in defaults.items()
                        )
                    ):
                        raise RodError(
                            "Supply a non-empty model ID for a configured role and worker class."
                        )
                    values[role] = values.get(role, {}) | {
                        name: model.strip() for name, model in defaults.items()
                    }
        if patch is not None:
            write_document(self.path, policy | {resource: values})
        return values

    def model_defaults(self):
        with self.store.lock:
            return self.settings("models")

    def user_status(self, user):
        spent, reserved = self.store.budget_totals(owner_id(user.login))
        context = self.store.budget_context(owner_id(user.login), user=user)
        return {
            **asdict(user),
            "spent_usd": {
                "host_list_price": float(spent["host"]),
                "byok_metered": float(spent["byok"]),
            },
            "reserved_usd": float(reserved),
            "remaining_monthly_usd": context.remaining_monthly_usd,
        }

    def _attestation_target(self, body, revoke):
        provider, account = body.get("provider"), body.get("account")
        if (
            provider not in HOSTS
            or not isinstance(account, str)
            or not account.strip()
            or self.config.deployment.profile == "public"
            or body.keys()
            - (
                {"provider", "account"}
                if revoke
                else {"provider", "account", "note", "credential"}
            )
        ):
            raise RodError("Name a host provider and account.")
        return provider, account

    def attestation_binding(self, body):
        """Fingerprint the host key for a new statement without the desk lock."""
        provider, _ = self._attestation_target(body, False)
        default_credential = "parallel-web" if provider == "parallel" else provider
        credential = body.get("credential", default_credential)
        if (
            not isinstance(credential, str)
            or ALIASES.get(credential, credential) != provider
        ):
            raise RodError("Name a host credential for the selected provider.")
        with RunKeys("host").scope() as keys:
            key, _ = keys.resolve(credential)
            return credential, sha256(key.encode()).hexdigest()

    def change_attestation(self, body, *, actor, revoke=False, binding=None):
        provider, account = self._attestation_target(body, revoke)
        if revoke:
            self.attestations.revoke(provider, account)
        else:
            self.attestations.attest(
                provider,
                account,
                admin=actor.login,
                note=body.get("note"),
                binding=binding or self.attestation_binding(body),
            )
        return self.attestation_status()

    def attestation_status(self):
        return {
            "attestations": [asdict(row) for row in self.attestations.list()],
            "byok_self_attestation": self.config.deployment.byok_self_attestation,
        }
