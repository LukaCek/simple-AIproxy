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
