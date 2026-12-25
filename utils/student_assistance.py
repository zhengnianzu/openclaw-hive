"""Deliver a per-task private input using the Student image's public recipient certificate."""

import asyncio
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4


async def _run(argv, timeout):
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        if await asyncio.wait_for(proc.wait(), timeout):
            raise RuntimeError(f"Student input preparation failed: {Path(argv[0]).name}")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def _main_routes(task):
    config = task.config
    models = json.loads(Path(config.sandbox_config.user_proxy_model_local_file).read_bytes())
    main = models.get("main", {})
    route = {k: main[k] for k in ("model", "base_url", "api_key") if main.get(k)}
    api = main.get("api")
    if (not route.get("model") or not route.get("base_url")
            or api not in (None, "", "openai-completions", "anthropic-messages")):
        raise ValueError("Managed Student delivery needs an OpenAI-compatible or Anthropic main model")
    if api == "anthropic-messages":
        route["api"] = api
    if config.suffix_api_keys and route.get("api_key"):
        route["api_key"] += "_" + task.sandbox_suffix
    return {role: route for role in ("tracker", "editor", "critic")}


async def stage(task, config_file, data):
    """Return a ciphertext path. The transfer API and ordinary sandbox see only ciphertext."""
    spec = data["dsh_harness"]["student_assistance"]
    stem = Path(config_file).stem
    ref = spec["ref"]
    if (
        ref != f"{stem}/assistance.json"
        or stem in (".", "..")
        or "\\" in stem
        or not re.fullmatch("[a-f0-9]{64}", spec["sha256"])
    ):
        raise ValueError("Invalid per-task assistance reference")
    queries = data["queries"]
    if (
        # _upload_data_config overwrites system.platform from the active Hive template.
        data["system"]["platform"] != ["linux"]
        or data["harness_type"] != "dsh"
        or len(queries) != 1
        or queries[0].get("agent_name") != "main"
        or not queries[0].get("text")
    ):
        raise ValueError("Student assistance requires a Linux DSH main query")
    cert = os.environ.get("LEGO_STUDENT_RECIPIENT_CERT")
    managed = not cert or data["dsh_harness"].get("student_delivery") == "managed"
    if not managed and Path(getattr(task.config, "run_config_file", "") or ".").is_file():
        from . import student_inbox

        managed = (student_inbox.directory(task.config.run_config_file) / (spec["sha256"] + ".cms")).is_file()
    if not managed and not Path(cert).is_file():
        raise RuntimeError("Hive requires LEGO_STUDENT_RECIPIENT_CERT for assisted tasks")
    if managed:
        instance = Path(task.config.run_config_file).resolve(strict=True).parent.name
        object_url = f"instance:{instance}/{ref}"
    else:
        s3 = task.config.obs_config
        config_source = s3.user_config_source or s3.user_config_download_path
        batch, _, leaf = config_source.rstrip("/").rpartition("/")
        if not batch or not leaf:
            raise ValueError("Missing batch prefix for private assistance")
        if not batch.startswith("obs://"):
            batch = s3.traj_save_bucket.rstrip("/") + "/" + batch.lstrip("/")
        object_url = batch + "/private_assistance/" + ref
    with TemporaryDirectory(dir="/dev/shm", prefix="hive-assistance-") as tmp:
        if managed:
            from . import student_inbox

            content = await asyncio.to_thread(student_inbox.read, task.config.run_config_file, spec["sha256"])
            # Validate the instance main route before touching the assigned sandbox:
            # a non-OpenAI-compatible main model must fail closed without side effects.
            model_config = {"models": _main_routes(task)}
            recipient = Path(tmp) / "sandbox.pem"
            controller_cert, controller_key = student_inbox.recipient(student_inbox.directory(task.config.run_config_file))
            recipient.write_bytes(await task._student_recipient(controller_cert.read_bytes()))
            cert = str(recipient)
        else:
            raw = Path(tmp) / "assistance.json"
            await _run(
                [s3.s3_download_script or "obsutil", "cp", object_url, str(raw), "-f"],
                s3.download_timeout,
            )
            content = raw.read_bytes()
            model_config = {}
        if hashlib.sha256(content).hexdigest() != spec["sha256"]:
            raise ValueError(f"Changed private assistance for {stem!r}")
        # Pin the exact public query, session and original Decomposer bytes together.
        run_id = (
            task.resume_run_id
            if task.resume_traj
            else datetime.now().strftime("%Y%m%dT%H%M%S") + "_" + uuid4().hex
        )
        if not run_id:
            raise ValueError("Missing run ID for assisted resume")
        payload = Path(tmp) / "input.json"
        payload.write_text(
            json.dumps(
                dict(
                    ref=ref,
                    object=object_url,
                    query=queries[0]["text"],
                    sha256=spec["sha256"],
                    session_name=queries[0].get("session_name") or "main",
                    run_id=run_id,
                    resume=bool(task.resume_traj),
                    original=content.decode("utf-8"),
                    **model_config,
                ),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        if managed:
            signed = Path(tmp) / "signed.cms"
            await _run(["/usr/bin/openssl", "cms", "-sign", "-binary", "-nodetach", "-nosmimecap",
                        "-md", "sha256", "-outform", "DER", "-signer", str(controller_cert),
                        "-inkey", str(controller_key), "-in", str(payload), "-out", str(signed)], 30)
            payload = signed
        cipher = Path(tmp) / "input.cms"
        await _run(
            [
                "openssl",
                "cms",
                "-encrypt",
                "-binary",
                "-aes-256-gcm",
                "-outform",
                "DER",
                "-in",
                str(payload),
                "-out",
                str(cipher),
                "-recip",
                cert,
            ],
            30,
        )
        if managed:
            cipher.write_bytes(b"LSA1\0" + cipher.read_bytes())
        remote = f"/dev/shm/lego-student-{uuid4().hex}.cms"
        await task._upload_file("sealed Student input", str(cipher), remote)
        return remote, hashlib.sha256(cipher.read_bytes()).hexdigest()
