from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"


@pytest.mark.parametrize(
    ("route", "active", "title"),
    [
        ("/admin/logs", "logs", "Logs"),
        ("/admin/playground", "playground", "Playground"),
        ("/admin/compute-nodes", "compute-nodes", "Compute Nodes"),
        ("/admin/compute-setup", "compute-nodes", "Worker setup"),
        ("/admin/providers", "providers", "Providers"),
        ("/admin/providers/codex-device/start", "providers", "Codex sign-in"),
        ("/admin/groups", "groups", "Groups"),
        ("/admin/adaptive-routing", "adaptive-routing", "Adaptive Routing"),
        ("/admin/usage", "usage", "Usage Analytics"),
        ("/admin/quotas", "quotas", "Quotas"),
        ("/admin/codex-usage", "codex-usage", "Codex Usage"),
        ("/admin/keys", "keys", "API Keys"),
        ("/admin/mcp", "mcp", "MCP"),
        ("/admin/config", "config", "Config Editor"),
    ],
)
def test_admin_layout_marks_the_current_page_or_parent(route, active, title):
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape())
    request = SimpleNamespace(url=SimpleNamespace(path=route))
    html = env.get_template("layout.html").render(request=request)
    expected = "page" if route == f"/admin/{active}" else "location"
    assert html.count('aria-current="') == 1
    assert f'href="/admin/{active}" class="proxy-nav-link" aria-current="{expected}"' in html
    assert f"<title>{title} · SimpleAI Proxy</title>" in html
    assert 'aria-controls="proxy-navigation"' in html
    assert 'href="#proxy-content"' in html


def test_log_list_uses_compact_time_and_keeps_full_id_in_details():
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape())
    row = {
        "id": 3,
        "type": "LLM",
        "api_key_name": "Laptop",
        "provider_name": "ollama",
        "provider_model": "local-model",
        "status_code": 200,
        "created_at": "2026-12-11T18:35:56.543210",
        "request_id": "request-id-that-should-not-fill-a-column",
        "prompt": "Synthetic prompt",
    }
    row["modal_payload"] = dict(row)
    request = SimpleNamespace(url=SimpleNamespace(path="/admin/logs"))
    html = env.get_template("logs.html").render(request=request, logs=[row])
    table, remainder = html.split('<script type="application/json" id="log-json-3">', 1)
    assert 'class="log-primary">18:35<' in table
    assert 'class="log-secondary">11.12.<' in table
    assert 'class="log-primary">Laptop<' in table
    assert row["request_id"] not in table
    assert row["request_id"] in remainder
    assert "Request ID" in remainder
