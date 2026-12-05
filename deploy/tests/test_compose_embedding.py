"""验证两套 Compose 都从部署环境传递独立向量模型配置。"""

import json
import os
import subprocess
import unittest
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1]
ENV_FILE = DEPLOY / ".env.example"


class ComposeEmbeddingTest(unittest.TestCase):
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
        for overlay in (False, True):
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
                command += ["-f", str(DEPLOY / "docker-compose.ocr.yml")]
            for embedding in ("fixture-embed", ""):
                with self.subTest(offline=overlay, embedding=embedding):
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
                    self.assertEqual(set(services), {"app", "postgres", "minio"})
                    app_env = services["app"]["environment"]
                    self.assertEqual(app_env.get("DEFAULT_LLM_MODEL"), "fixture-chat")
                    self.assertEqual(app_env.get("DEFAULT_EMBEDDING_MODEL"), embedding)
        self.assertEqual(template.get("DEFAULT_EMBEDDING_MODEL"), "")


if __name__ == "__main__":
    unittest.main()
