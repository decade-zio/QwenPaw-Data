"""Run one profiling stage against a datasource and report the outcome."""

import json
import os
import sys
import time
import urllib.error
import urllib.request

AUTH = os.environ.get("PROBE_AUTH", "http://127.0.0.1:8088")
BASE = os.environ.get("PROBE_BASE", "http://127.0.0.1:8765")
DATASOURCE = os.environ.get("PROBE_DATASOURCE", "mysql-66c4f13d")
STAGE = os.environ.get("PROBE_STAGE", "biz-domain")


def login():
    import http.cookiejar

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    request = urllib.request.Request(
        f"{AUTH}/api/auth/login",
        data=json.dumps(
            {
                "username": os.environ.get("PROBE_USER", "root"),
                "password": os.environ["PROBE_PASSWORD"],
            }
        ).encode(),
        method="POST",
    )
    request.add_header("Content-Type", "application/json")
    with opener.open(request, timeout=30) as response:
        response.read()
    return opener, "; ".join(f"{c.name}={c.value}" for c in jar)


def call(opener, url, *, data=None):
    request = urllib.request.Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        method="POST" if data is not None else "GET",
    )
    request.add_header("Content-Type", "application/json")
    try:
        with opener.open(request, timeout=60) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def main():
    opener, cookie = login()
    status, body = call(
        opener,
        f"{BASE}/api/semantic-config/probe/{DATASOURCE}/{STAGE}/start",
        data={},
    )
    print(f"start {STAGE}: {status} {body[:200]}")
    if status != 200:
        return 1

    for _ in range(60):
        time.sleep(5)
        status, body = call(
            opener,
            f"{BASE}/api/semantic-config/probe/{DATASOURCE}/status",
        )
        if status != 200:
            continue
        payload = json.loads(body)
        for stage in payload.get("stages", []):
            if stage.get("stage", "").lower().replace("_", "-") != STAGE.lower():
                continue
            if stage.get("status") in {"SUCCESS", "FAILED", "STOPPED", "SKIPPED"}:
                print(f"  -> {stage.get('stage')}: {stage.get('status')}")
                task_id = stage.get("current_task_id")
                if task_id:
                    _, detail = call(
                        opener,
                        f"{BASE}/api/semantic-config/probe/{DATASOURCE}/{STAGE}/task",
                    )
                    print("  ", detail[:400])
                return 0
    print("  timed out waiting for the stage to settle")
    return 1


if __name__ == "__main__":
    sys.exit(main())
