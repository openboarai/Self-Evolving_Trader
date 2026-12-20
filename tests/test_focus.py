from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from sim import llm
from web.server import app


client = TestClient(app)


def test_focus_page():
    page = client.get("/focus").text
    assert "lightweight-charts" not in page and "m15Chart" not in page
    assert 'id="tab-exchange"' not in client.get("/").text
    assert 'id="openOk"' not in page and 'id="accessCode"' not in page
    for tab in ("exchange", "decision", "position", "timeline", "settings"):
        assert f'id="tab-{tab}"' in page
    for element in ("strategyHead", "tradingDesk", "deskTabs", "paperBadge", "paperControls"):
        assert f'id="{element}"' in page
    assert page.index('id="paperControls"') < page.index('id="balances"')
    for name in ("本地 AI 跟单", "本地撮合"):
        assert f'aria-label="{name}" disabled' in page
    assert 'id="tradingDesk"' not in client.get("/").text


def test_model_list():
    base = "https://example.test/v1"
    response = httpx.Response(200, json={"data": [{"id": "z"}, {"id": "a"}, {"id": "z"}, {}]},
                              request=httpx.Request("GET", base + "/models"))
    with patch.object(llm, "OVERRIDE_BASE", base), patch.object(llm, "OVERRIDE_KEY", "saved"), \
            patch.object(httpx, "get", return_value=response) as get:
        for url, key, token in [(base + "/", "", "saved"), ("https://other.test", "", ""),
                                ("https://other.test", "fresh", "fresh")]:
            result = client.post("/api/models", json={"base": url, "key": key})
            assert result.json() == {"models": ["a", "z"]}
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            get.assert_called_with(url.rstrip("/") + "/models", headers=headers,
                                   timeout=10, follow_redirects=False)
        assert llm.OVERRIDE_KEY == "saved"


def test_model_error_hides_provider_response():
    response = httpx.Response(401, text="secret", request=httpx.Request("GET", "https://example.test"))
    with patch.object(httpx, "get", return_value=response):
        result = client.post("/api/models", json={"base": "https://example.test"})
        assert result.status_code == 400
        assert "secret" not in result.text
