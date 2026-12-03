import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.main import app
from backend.services.openai_compatible_service import (
    _extract_json_object,
    normalize_chat_completions_url,
    normalize_models_url,
)


class TestSecurityHardening(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_cors_blocks_arbitrary_external_origin(self):
        res = self.client.get(
            "/api/health",
            headers={"Origin": "https://evil-attacker.example"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.headers.get("access-control-allow-origin"))

    def test_cors_allows_local_dev_origin(self):
        res = self.client.get(
            "/api/health",
            headers={"Origin": "http://localhost:5173"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("access-control-allow-origin"), "http://localhost:5173")

    def test_spa_blocks_path_traversal_and_unknown_api_route(self):
        res_env = self.client.get("/..%2f.env")
        self.assertNotIn("GEMINI_API_KEY", res_env.text)

        res_api = self.client.get("/api/does-not-exist-xyz")
        self.assertEqual(res_api.status_code, 404)

    def test_ssrf_guard_in_server_mode_vs_local_desktop(self):
        # Local desktop allows localhost
        with patch("backend.services.openai_compatible_service.is_server_environment", return_value=False):
            self.assertEqual(
                normalize_chat_completions_url("http://localhost:5000/v1"),
                "http://localhost:5000/v1/chat/completions",
            )

        # Server mode blocks loopback and cloud metadata IPs
        with patch("backend.services.openai_compatible_service.is_server_environment", return_value=True):
            with self.assertRaises(ValueError):
                normalize_chat_completions_url("http://127.0.0.1:5000/v1")
            with self.assertRaises(ValueError):
                normalize_models_url("http://169.254.169.254/latest/meta-data")
            # Public HTTPS endpoint remains allowed
            self.assertEqual(
                normalize_models_url("https://api.example.com/v1"),
                "https://api.example.com/v1/models",
            )

    def test_openai_compatible_recovers_truncated_json(self):
        truncated = '{"summary": "Ok", "clips": [{"title": "A", "start_time": 1.0, "end_time": 25.0},'
        parsed = _extract_json_object(truncated)
        self.assertEqual(len(parsed["clips"]), 1)

    def test_cleanup_endpoints_blocked_in_server_mode(self):
        with patch("backend.routers.system.is_update_allowed", return_value=False):
            r1 = self.client.post("/api/cleanup-expired-temp")
            r2 = self.client.post("/api/auto-cleanup")
            self.assertEqual(r1.status_code, 403)
            self.assertEqual(r2.status_code, 403)


if __name__ == "__main__":
    unittest.main()
