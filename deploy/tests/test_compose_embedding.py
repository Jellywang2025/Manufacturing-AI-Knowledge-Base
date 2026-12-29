"""验证 Compose 的四容器、资源设置和独立向量模型配置。"""

import json
import os
import subprocess
import unittest
from pathlib import Path
from secrets import token_urlsafe

DEPLOY = Path(__file__).resolve().parents[1]
ENV_FILE = DEPLOY / ".env.example"


class ComposeEmbeddingTest(unittest.TestCase):
    def test_harness_transport_and_timers_reach_both_processes(self) -> None:
        settings = {
            "HARNESS_EVENT_TRANSPORT": "pg",
            "HARNESS_MOCK_MQ_DIR": "/tmp/isolated-harness",
            "HARNESS_MQ_ENDPOINT": "https://broker.invalid/events",
            "HARNESS_COOLDOWN_MINUTES": "90",
            "HARNESS_REMINDER_HOURS": "12",
            "HARNESS_ESCALATION_HOURS": "36",
        }
        for key in settings:
            if key in os.environ:
                self.addCleanup(os.environ.__setitem__, key, os.environ[key])
            else:
                self.addCleanup(os.environ.pop, key, None)
        for transport in ("pg", "mock", "external"):
            with self.subTest(transport=transport):
                settings["HARNESS_EVENT_TRANSPORT"] = transport
                os.environ.update(settings)
                result = subprocess.run(
                    [
                        "docker", "compose", "-p", "makb-harness-config-test",
                        "--env-file", str(ENV_FILE), "-f", str(DEPLOY / "docker-compose.yml"),
                        "config", "--format", "json",
                    ],
                    capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
                )
                self.assertEqual(result.returncode, 0)
                services = json.loads(result.stdout)["services"]
                self.assertEqual(set(services), {"app", "worker", "postgres", "minio"})
                for name in ("app", "worker"):
                    for key, expected in settings.items():
                        self.assertEqual(services[name]["environment"].get(key), expected)

    def test_embedding_configuration(self) -> None:
        template = dict(
            line.split("=", 1)
            for line in ENV_FILE.read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in template and not key.startswith("COMPOSE_")
        }
        env.update(
            {"DEFAULT_LLM_MODEL": "fixture-chat", "OCR_APP_IMAGE": "fixture-offline"}
        )
        for overlay in (None, "ocr", "light"):
            command = [
                "docker",
                "compose",
                "-p",
                "makb-embedding-config-test",
                "--env-file",
                str(ENV_FILE),
                "-f",
                str(DEPLOY / "docker-compose.yml"),
            ]
            if overlay:
                command += ["-f", str(DEPLOY / f"docker-compose.{overlay}.yml")]
            for embedding in ("fixture-embed", ""):
                with self.subTest(overlay=overlay, embedding=embedding):
                    result = subprocess.run(
                        [*command, "config", "--format", "json"],
                        env=env | {"DEFAULT_EMBEDDING_MODEL": embedding},
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=30,
                        check=False,
                    )
                    # 配置输出可能包含敏感字段，只在内存中提取必要的模型名。
                    self.assertEqual(result.returncode, 0)
                    services = json.loads(result.stdout)["services"]
                    self.assertEqual(set(services), {"app", "worker", "postgres", "minio"})
                    for service in services.values():
                        self.assertTrue(service["healthcheck"])
                        self.assertGreater(float(service["cpus"]), 0)
                        self.assertGreater(int(service["mem_limit"]), 0)
                    for name in ("app", "worker"):
                        service_env = services[name]["environment"]
                        self.assertEqual(service_env.get("DEFAULT_LLM_MODEL"), "fixture-chat")
                        self.assertEqual(service_env.get("DEFAULT_EMBEDDING_MODEL"), embedding)
                        self.assertEqual(service_env.get("WORKER_OFFLINE_OCR"), str(overlay == "ocr").lower())
                    if overlay == "ocr":
                        self.assertEqual(services["worker"]["image"], "fixture-offline")
                        self.assertNotEqual(services["app"]["image"], "fixture-offline")
        self.assertEqual(template.get("DEFAULT_EMBEDDING_MODEL"), "")

    def test_offline_embedding_port_is_private_and_light_uses_external_models(self) -> None:
        env = {
            key: value for key, value in os.environ.items() if not key.startswith(("COMPOSE_", "WORKER_"))
        }
        env.update({
            "WORKER_EMBEDDING_TOKEN": token_urlsafe(32),
            "EMBEDDING_MODEL_HOST_DIR": str(DEPLOY),
        })
        for overlay in ("embedding", "light"):
            with self.subTest(overlay=overlay):
                result = subprocess.run(
                    [
                        "docker", "compose", "-p", "makb-embedding-config-test",
                        "--env-file", str(ENV_FILE), "-f", str(DEPLOY / "docker-compose.yml"),
                        "-f", str(DEPLOY / f"docker-compose.{overlay}.yml"), "config", "--format", "json",
                    ],
                    env=env, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
                )
                self.assertEqual(result.returncode, 0)
                services = json.loads(result.stdout)["services"]
                self.assertEqual(set(services), {"app", "worker", "postgres", "minio"})
                app, worker = services["app"], services["worker"]
                self.assertFalse(worker.get("ports"))
                self.assertIn("--no-proxy-headers", app["command"])
                self.assertNotIn("WORKER_EMBEDDING_ENABLED", app["environment"])
                if overlay == "embedding":
                    self.assertEqual(worker["environment"]["WORKER_EMBEDDING_ENABLED"], "true")
                    self.assertEqual(
                        app["environment"]["WORKER_EMBEDDING_URL"], "http://worker:8001/internal/embed"
                    )
                    model, = [
                        volume for volume in worker["volumes"] if volume["target"] == "/opt/embedding/model"
                    ]
                    self.assertTrue(model["read_only"])
                else:
                    self.assertEqual(worker["environment"]["WORKER_EMBEDDING_ENABLED"], "false")
                    self.assertEqual(app["environment"]["WORKER_EMBEDDING_URL"], "")


if __name__ == "__main__":
    unittest.main()
