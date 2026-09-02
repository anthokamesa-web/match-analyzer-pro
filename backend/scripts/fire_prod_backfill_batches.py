"""One-shot script: fire remaining prod backfill batches (2..13)."""
import json
import subprocess
import time

PROD_URL = "https://ndakubet.com"

# Grab a fresh admin token
login = subprocess.run(
    ["curl", "-s", "-X", "POST", f"{PROD_URL}/api/auth/login",
     "-H", "Content-Type: application/json",
     "-d", '{"email":"nzomatankama@yahoo.com","password":"Precious1$"}'],
    capture_output=True, text=True,
)
token = json.loads(login.stdout)["access_token"]

chunks = json.load(open("/app/chunks.json"))
for idx in range(1, len(chunks)):
    chunk = chunks[idx]
    body = json.dumps({"league_ids": chunk, "seasons": [2023, 2024, 2025]})
    r = subprocess.run(
        ["curl", "-s", "-X", "POST", f"{PROD_URL}/api/admin/historical/backfill",
         "-H", f"Authorization: Bearer {token}",
         "-H", "Content-Type: application/json",
         "-d", body],
        capture_output=True, text=True,
    )
    stamp = time.strftime("%H:%M:%S")
    print(f"[{stamp}] batch {idx+1}/{len(chunks)} lg={chunk[0]}..{chunk[-1]}: {r.stdout[:200]}", flush=True)
    time.sleep(50)
print("all batches fired", flush=True)
