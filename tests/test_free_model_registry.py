from pathlib import Path

import free_model_registry as registry


def sample_registry():
    return {
        "schema_version": 1,
        "updated_at": "2026-08-22",
        "providers": [
            {
                "id": "alpha",
                "name": "Alpha",
                "enabled": True,
                "chat_completions_url": "https://alpha.example/v1/chat/completions",
                "api_mode": "openai_chat_completions",
                "api_key_env": "ALPHA_KEY",
                "free_tier": {
                    "type": "ongoing",
                    "default_group_eligible": True,
                },
                "models": [
                    {
                        "id": "alpha-best",
                        "enabled": True,
                        "include_in_default_group": True,
                        "priority": 20,
                        "context_tokens": 131072,
                        "free_limits": {"tpm": 8000, "rpm": 30},
                        "capabilities": ["text", "tools"],
                    },
                    {
                        "id": "alpha-extra",
                        "enabled": True,
                        "include_in_default_group": False,
                        "priority": 5,
                    },
                ],
            },
            {
                "id": "beta",
                "name": "Beta",
                "enabled": True,
                "chat_completions_url": "https://beta.example/v1/chat/completions",
                "api_mode": "openai_chat_completions",
                "api_key_env": "BETA_KEY",
                "free_tier": {
                    "type": "ongoing",
                    "default_group_eligible": True,
                },
                "models": [
                    {
                        "id": "beta-best",
                        "enabled": True,
                        "include_in_default_group": True,
                        "priority": 10,
                    }
                ],
            },
            {
                "id": "cloud",
                "name": "Cloud",
                "enabled": True,
                "chat_completions_url": (
                    "https://api.example/accounts/{CLOUD_ACCOUNT_ID}/ai/v1/chat/completions"
                ),
                "api_mode": "openai_chat_completions",
                "api_key_env": "CLOUD_KEY",
                "account_id_env": "CLOUD_ACCOUNT_ID",
                "free_tier": {
                    "type": "ongoing",
                    "default_group_eligible": True,
                },
                "models": [
                    {
                        "id": "cloud-model",
                        "enabled": True,
                        "include_in_default_group": True,
                        "priority": 15,
                    }
                ],
            },
            {
                "id": "trial",
                "name": "Trial",
                "enabled": True,
                "chat_completions_url": "https://trial.example/v1/chat/completions",
                "api_mode": "openai_chat_completions",
                "api_key_env": "TRIAL_KEY",
                "free_tier": {
                    "type": "prototype_trial",
                    "default_group_eligible": False,
                },
                "models": [
                    {
                        "id": "trial-model",
                        "enabled": True,
                        "include_in_default_group": True,
                        "priority": 1,
                    }
                ],
            },
        ],
    }


def test_build_overlay_uses_env_and_multiple_stored_keys_in_priority_order():
    stored = [
        {
            "id": 11,
            "provider_id": "alpha",
            "name": "Luka",
            "api_key": "alpha-luka",
            "enabled": True,
            "extra_values": {},
        },
        {
            "id": 12,
            "provider_id": "alpha",
            "name": "Brother",
            "api_key": "alpha-brother",
            "enabled": True,
            "extra_values": {},
        },
    ]
    providers, group = registry.build_registry_overlay(
        sample_registry(),
        environ={
            "ALPHA_KEY": "alpha-env",
            "BETA_KEY": "beta-env",
            "TRIAL_KEY": "trial-secret",
        },
        stored_credentials=stored,
    )

    assert [provider["name"] for provider in providers] == [
        "free-registry-alpha-env",
        "free-registry-alpha-db-11",
        "free-registry-alpha-db-12",
        "free-registry-beta-env",
    ]
    assert providers[0]["models"] == ["alpha-best", "alpha-extra"]
    assert providers[0]["model_metadata"]["alpha-best"] == {
        "context_tokens": 131072,
        "free_limits": {"tpm": 8000, "rpm": 30},
        "capabilities": ["text", "tools"],
    }
    assert providers[1]["registry_key_name"] == "Luka"
    assert providers[2]["registry_key_name"] == "Brother"
    assert group["strategy"] == "fallback"
    assert group["members"] == [
        {"provider": "free-registry-beta-env", "model": "beta-best"},
        {"provider": "free-registry-alpha-env", "model": "alpha-best"},
        {"provider": "free-registry-alpha-db-11", "model": "alpha-best"},
        {"provider": "free-registry-alpha-db-12", "model": "alpha-best"},
    ]


def test_build_overlay_resolves_account_id_from_environment():
    providers, group = registry.build_registry_overlay(
        sample_registry(),
        environ={"CLOUD_KEY": "cloud-secret", "CLOUD_ACCOUNT_ID": "abc123"},
    )

    assert [provider["name"] for provider in providers] == ["free-registry-cloud-env"]
    assert providers[0]["url"] == (
        "https://api.example/accounts/abc123/ai/v1/chat/completions"
    )
    assert group["members"] == [
        {"provider": "free-registry-cloud-env", "model": "cloud-model"}
    ]


def test_build_overlay_skips_account_scoped_provider_when_account_id_missing():
    providers, group = registry.build_registry_overlay(
        sample_registry(), environ={"CLOUD_KEY": "cloud-secret"}
    )

    assert providers == []
    assert group["members"] == []


def test_build_overlay_resolves_per_key_account_id_from_ui_storage():
    providers, group = registry.build_registry_overlay(
        sample_registry(),
        environ={},
        stored_credentials=[
            {
                "id": 21,
                "provider_id": "cloud",
                "name": "Luka",
                "api_key": "cloud-luka",
                "enabled": True,
                "extra_values": {"account_id": "luka-account"},
            },
            {
                "id": 22,
                "provider_id": "cloud",
                "name": "Brother",
                "api_key": "cloud-brother",
                "enabled": True,
                "extra_values": {"account_id": "brother-account"},
            },
        ],
    )

    assert [provider["url"] for provider in providers] == [
        "https://api.example/accounts/luka-account/ai/v1/chat/completions",
        "https://api.example/accounts/brother-account/ai/v1/chat/completions",
    ]
    assert group["members"] == [
        {"provider": "free-registry-cloud-db-21", "model": "cloud-model"},
        {"provider": "free-registry-cloud-db-22", "model": "cloud-model"},
    ]


def test_build_overlay_uses_ui_key_when_environment_key_is_missing():
    providers, group = registry.build_registry_overlay(
        sample_registry(),
        environ={},
        stored_credentials=[
            {
                "id": 7,
                "provider_id": "alpha",
                "name": "Backup",
                "api_key": "alpha-backup",
                "enabled": True,
                "extra_values": {},
            }
        ],
    )

    assert [provider["name"] for provider in providers] == [
        "free-registry-alpha-db-7"
    ]
    assert group["members"] == [
        {"provider": "free-registry-alpha-db-7", "model": "alpha-best"}
    ]


def test_build_overlay_skips_disabled_and_duplicate_stored_keys():
    providers, group = registry.build_registry_overlay(
        sample_registry(),
        environ={"ALPHA_KEY": "same-secret"},
        stored_credentials=[
            {
                "id": 1,
                "provider_id": "alpha",
                "name": "Duplicate",
                "api_key": "same-secret",
                "enabled": True,
                "extra_values": {},
            },
            {
                "id": 2,
                "provider_id": "alpha",
                "name": "Disabled",
                "api_key": "disabled-secret",
                "enabled": False,
                "extra_values": {},
            },
        ],
    )

    assert [provider["name"] for provider in providers] == [
        "free-registry-alpha-env"
    ]
    assert group["members"] == [
        {"provider": "free-registry-alpha-env", "model": "alpha-best"}
    ]


def test_apply_registry_replaces_only_managed_providers_and_reserves_free_group():
    config = {
        "providers": [
            {"name": "user-provider", "models": ["user-model"]},
            {
                "name": "free-registry-old",
                "models": ["old"],
                "managed_by": registry.MANAGED_BY,
                "api_key": "old-secret",
            },
        ],
        "groups": {
            "user-group": {
                "strategy": "fallback",
                "members": [{"provider": "user-provider", "model": "user-model"}],
            },
            "free-models": {
                "strategy": "fallback",
                "members": [{"provider": "free-registry-old", "model": "old"}],
                "managed_by": registry.MANAGED_BY,
            },
        },
    }

    registry.apply_registry(config, sample_registry(), environ={"BETA_KEY": "beta-secret"})

    assert [provider["name"] for provider in config["providers"]] == [
        "user-provider",
        "free-registry-beta-env",
    ]
    assert "user-group" in config["groups"]
    assert config["groups"]["free-models"]["members"] == [
        {"provider": "free-registry-beta-env", "model": "beta-best"}
    ]


def test_strip_managed_overlay_removes_dynamic_secrets_before_yaml_persistence():
    config = {
        "providers": [
            {"name": "user", "api_key": "user-secret", "models": ["m"]},
            {
                "name": "free-registry-alpha-db-1",
                "api_key": "must-not-persist",
                "models": ["alpha-best"],
                "managed_by": registry.MANAGED_BY,
            },
        ],
        "groups": {
            "user": {"members": [{"provider": "user", "model": "m"}]},
            "free-models": {
                "members": [
                    {
                        "provider": "free-registry-alpha-db-1",
                        "model": "alpha-best",
                    }
                ],
                "managed_by": registry.MANAGED_BY,
            },
        },
    }

    clean = registry.strip_managed_overlay(config)

    assert clean["providers"] == [
        {"name": "user", "api_key": "user-secret", "models": ["m"]}
    ]
    assert set(clean["groups"]) == {"user"}
    assert "must-not-persist" not in str(clean)


def test_cache_round_trip(tmp_path: Path):
    path = tmp_path / "cache" / "registry.json"
    data = sample_registry()

    registry.save_cached_registry(path, data)

    assert registry.load_cached_registry(path) == data


def test_invalid_schema_is_rejected():
    try:
        registry.validate_registry({"schema_version": 2, "providers": []})
    except ValueError as exc:
        assert "schema_version" in str(exc)
    else:
        raise AssertionError("schema version 2 should be rejected")


def test_config_route_shows_catalog_without_enabling_keys_or_routing(monkeypatch, tmp_path):
    from threading import Lock
    from types import SimpleNamespace

    import yaml
    from fastapi import FastAPI
    from fastapi.templating import Jinja2Templates
    from fastapi.testclient import TestClient

    data = sample_registry()
    restricted = data["providers"][-1]
    restricted.update(
        name="Restricted Provider",
        signup_url="https://trial.example/register",
    )
    restricted["free_tier"]["summary"] = "Registration required; catalog only."
    restricted["models"].extend(
        [
            {"id": "trial-catalog-model", "enabled": True, "include_in_default_group": False},
            {"id": "trial-disabled-model", "enabled": False, "include_in_default_group": False},
        ]
    )
    second = {
        "id": "other",
        "name": "Other Restricted",
        "enabled": True,
        "signup_url": "javascript:alert(1)",
        "free_tier": {"default_group_eligible": False},
        "models": [{"id": "other-catalog-model", "enabled": True}],
    }
    data["providers"].append(second)
    monkeypatch.setattr(registry, "_active_registry", data)
    monkeypatch.setattr(registry, "list_stored_key_records", lambda *args, **kwargs: [])
    monkeypatch.setenv("ALPHA_KEY", "synthetic-allowed-key")
    monkeypatch.setenv("BETA_KEY", "synthetic-allowed-key")
    monkeypatch.setenv("CLOUD_KEY", "synthetic-allowed-key")
    monkeypatch.setenv("CLOUD_ACCOUNT_ID", "synthetic-account")
    monkeypatch.setenv("TRIAL_KEY", "synthetic-restricted-key")
    config = {"providers": [], "groups": {}}
    impl = SimpleNamespace(
        app=FastAPI(),
        verify_admin=lambda: None,
        reload_config=lambda: None,
        save_config=lambda _: None,
        config_data=config,
        config_lock=Lock(),
        yaml=yaml,
        BASE_DIR=tmp_path,
        templates=Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates")),
    )
    registry.install(impl)
    # No lifespan/startup or external calls: the active registry is a synthetic fixture.
    client = TestClient(impl.app)
    response = client.get("/admin/config")
    assert response.status_code == 200
    html = response.text
    assert "3/3 free providers ready" in html
    assert "2 catalog-only providers" in html
    assert "Catalog-only providers (2)" in html
    active, catalog = html.split('id="free-provider-catalog"', 1)
    catalog, credentials = catalog.split("Add or replace a named credential", 1)
    assert "Restricted Provider" not in active
    assert 'data-catalog-provider="trial"' in catalog
    assert 'data-catalog-provider="other"' in catalog
    assert "trial-model" in catalog and "trial-catalog-model" in catalog
    assert "other-catalog-model" in catalog
    assert "trial-disabled-model" not in html
    assert "Registration required; catalog only." in catalog
    assert 'href="https://trial.example/register"' in catalog
    assert "javascript:alert(1)" not in html
    assert '<option value="trial"' not in credentials
    assert '<option value="other"' not in credentials
    assert '<option value="alpha"' in credentials
    assert "synthetic-restricted-key" not in html
    blocked = client.post(
        "/admin/config/free-provider-keys",
        data={"provider_id": "trial", "key_name": "Test", "api_key": "synthetic-key"},
        follow_redirects=False,
    )
    assert blocked.status_code == 400
    assert config == {"providers": [], "groups": {}}
    providers, group = registry.build_registry_overlay(
        data,
        environ={"ALPHA_KEY": "synthetic-key", "TRIAL_KEY": "synthetic-key"},
    )
    assert [provider["registry_provider_id"] for provider in providers] == ["alpha"]
    assert group["members"] == [
        {"provider": "free-registry-alpha-env", "model": "alpha-best"},
    ]


def test_catalog_model_list_and_default_model_list_are_distinct(monkeypatch):
    monkeypatch.setattr(registry, "list_stored_key_records", lambda *args, **kwargs: [])
    statuses = registry.provider_statuses(None, sample_registry())
    alpha = next(provider for provider in statuses if provider["id"] == "alpha")
    assert alpha["models"] == ["alpha-best"]
    assert alpha["catalog_models"] == ["alpha-best", "alpha-extra"]


def test_config_template_omits_catalog_section_for_eligible_only_registry(monkeypatch):
    from types import SimpleNamespace

    from jinja2 import Environment, FileSystemLoader, select_autoescape

    monkeypatch.setattr(registry, "list_stored_key_records", lambda *args, **kwargs: [])
    data = sample_registry()
    data["providers"] = data["providers"][:-1]
    statuses = registry.provider_statuses(None, data)
    env = Environment(
        loader=FileSystemLoader(Path(__file__).resolve().parents[1] / "templates"),
        autoescape=select_autoescape(),
    )
    html = env.get_template("config.html").render(
        request=SimpleNamespace(url=SimpleNamespace(path="/admin/config")),
        free_registry_available=True,
        free_provider_statuses=statuses,
    )
    assert 'id="free-provider-catalog"' not in html
    assert "catalog-only providers" not in html
