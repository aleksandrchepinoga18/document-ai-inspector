"""Measure synthetic DOCX checks separately from standalone serving throughput."""

import argparse
import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError, model_validator

from backend.documents.security import DOCX_MIME
from samples.generate import build_document


class Options(BaseModel):
    endpoint: str | None = None
    provider: Literal["none", "vllm"] = "none"
    requests: int = Field(default=3, ge=1, le=20)
    output: Path

    @model_validator(mode="after")
    def local_only(self):
        if not self.endpoint:
            if self.provider != "none":
                raise ValueError("vllm needs a configured local API")
            return self
        url = urlsplit(self.endpoint)
        if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1", "localhost"}
                or url.username is not None or url.password is not None or url.query or url.fragment
                or url.path not in {"", "/"}):
            raise ValueError("endpoint must be a loopback API")
        return self


async def measure(options: Options, target: Path) -> list[dict]:
    transport = None
    if options.endpoint is None:
        from backend.core.config import Settings
        from backend.main import create_app
        transport = httpx.ASGITransport(app=create_app(Settings(_env_file=None, data_dir=target)))
    data = build_document("format_errors")
    rows = []
    async with httpx.AsyncClient(base_url=options.endpoint or "http://localhost", transport=transport,
                                 timeout=180, trust_env=False) as client:
        for index in range(options.requests):
            started = time.perf_counter()
            row = {"index": index, "http_status": None, "error": None}
            try:
                response = await client.post("/documents/check", files={"file": ("synthetic.docx", data, DOCX_MIME)},
                                             data={"provider": options.provider, "auto_fix": "true",
                                                   "use_llm": str(options.provider != "none").lower()})
                row["http_status"] = response.status_code
                response.raise_for_status()
                report = response.json()
                llm = report["llm"]
                row.update(check_pipeline_seconds=report["metrics"]["duration_seconds"],
                           llm_worker_seconds=llm["duration_seconds"] if llm["status"] != "not_requested" else None,
                           llm_status=llm["status"], llm_error=llm["error_code"],
                           correction=report["correction"]["status"])
            except httpx.TimeoutException:
                row["error"] = "timeout"
            except httpx.HTTPError:
                row["error"] = "request_failed"
            except (ValueError, KeyError, TypeError):
                row["error"] = "invalid_report"
            row["client_e2e_seconds"] = time.perf_counter() - started
            rows.append(row)
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", help="Loopback FastAPI address. Omit for offline in-process FastAPI.")
    parser.add_argument("--provider", choices=["none", "vllm"], default="none")
    parser.add_argument("--requests", type=int, default=3)
    parser.add_argument("--output", required=True, type=Path)
    try:
        options = Options.model_validate(vars(parser.parse_args(argv)))
        with TemporaryDirectory(prefix="inspector-a2-docx-") as directory:
            rows = asyncio.run(measure(options, Path(directory)))
        options.output.parent.mkdir(parents=True, exist_ok=True)
        with options.output.open("x", encoding="utf-8") as stream:
            json.dump({"transport": "http" if options.endpoint else "in_process_asgi",
                       "provider": options.provider, "requests": rows}, stream, indent=2)
    except (OSError, ValidationError, ValueError):
        print(json.dumps({"status": "failed", "error": "invalid_configuration_or_artifact"}))
        return 2
    okay = all(not row["error"] for row in rows)
    print(json.dumps({"status": "ok" if okay else "failed", "requests": len(rows)}))
    return 0 if okay else 1


if __name__ == "__main__":
    sys.exit(main())
