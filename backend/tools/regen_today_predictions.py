"""One-shot — regenerate Quantum predictions for every NS fixture whose
UTC date is today, then print the full Home/Away/Draw/confidence table.

Place no bets.  Invoked manually by the operator on demand.
"""
import asyncio
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from motor.motor_asyncio import AsyncIOMotorClient


async def main():
    mongo_url = os.environ["MONGO_URL"]
    db_name = os.environ["DB_NAME"]
    client = AsyncIOMotorClient(mongo_url)
    db = client[db_name]

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    print(f"[regen] UTC today = {today}")

    fixtures = await db.matches.find(
        {"date": {"$regex": f"^{today}"}, "status": "NS"},
        {"_id": 0},
    ).sort("date", 1).to_list(1000)
    print(f"[regen] NS fixtures for today: {len(fixtures)}")
    if not fixtures:
        return

    # Invalidate caches so predictions regenerate from scratch
    fids = [int(f["fixture_id"]) for f in fixtures if f.get("fixture_id")]
    r1 = await db.quantum_predictions.delete_many({"fixture_id": {"$in": fids}})
    r2 = await db.prediction_cache.delete_many({})
    print(f"[regen] cleared quantum_predictions={r1.deleted_count} "
          f"prediction_cache={r2.deleted_count}")

    from quantum_engine import predict_match

    results = []
    t0 = time.time()
    for i, m in enumerate(fixtures, 1):
        fid = int(m.get("fixture_id"))
        ht = (m.get("home_team") or {})
        at = (m.get("away_team") or {})
        lg = (m.get("league") or {})
        try:
            res = await predict_match(
                db,
                home_team_id=ht.get("id"),
                away_team_id=at.get("id"),
                home_team_name=ht.get("name") or "Home",
                away_team_name=at.get("name") or "Away",
                league_id=lg.get("id"),
                league_name=lg.get("name") or "",
                upcoming_kickoff_iso=m.get("date"),
            )
            await db.quantum_predictions.update_one(
                {"fixture_id": fid},
                {"$set": {
                    "fixture_id": fid,
                    "home_team": ht.get("name"),
                    "away_team": at.get("name"),
                    "league_id": lg.get("id"),
                    "league_name": lg.get("name"),
                    "markets": res["markets"],
                    "meta": res["meta"],
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                }},
                upsert=True,
            )
            # Extract raw 1X2 probabilities from the ensemble meta
            probs = (res.get("meta") or {}).get("probs_1x2") or {}
            p_home = float(probs.get("home") or 0)
            p_draw = float(probs.get("draw") or 0)
            p_away = float(probs.get("away") or 0)
            if p_home >= p_draw and p_home >= p_away:
                pick, conf = "HOME", p_home
            elif p_away >= p_draw and p_away >= p_home:
                pick, conf = "AWAY", p_away
            else:
                pick, conf = "DRAW", p_draw
            results.append({
                "fid": fid,
                "date": m.get("date"),
                "league": lg.get("name") or "",
                "home": ht.get("name"),
                "away": at.get("name"),
                "p_home": p_home,
                "p_draw": p_draw,
                "p_away": p_away,
                "pick": pick,
                "conf": conf,
            })
        except Exception as e:
            import traceback
            print(f"[regen] fid={fid} FAILED: {e}")
            traceback.print_exc()
    elapsed = time.time() - t0
    print(f"[regen] generated {len(results)}/{len(fixtures)} in {elapsed:.1f}s")

    # Sort by kickoff then print
    results.sort(key=lambda r: r["date"] or "")
    print()
    print("=" * 140)
    print(f"{'KICKOFF (UTC)':<17} {'HOME':<24} {'AWAY':<24} "
          f"{'H%':>5} {'D%':>5} {'A%':>5}  {'PICK':<5} {'CONF%':>5}  LEAGUE")
    print("-" * 140)
    for r in results:
        ko = (r["date"] or "")[11:16]
        print(f"{(r['date'] or '')[:10]} {ko:<5} "
              f"{(r['home'] or '')[:22]:<24} {(r['away'] or '')[:22]:<24} "
              f"{r['p_home']*100:5.1f} {r['p_draw']*100:5.1f} {r['p_away']*100:5.1f}  "
              f"{r['pick']:<5} {r['conf']*100:5.1f}  {(r['league'] or '')[:40]}")
    print("=" * 140)

    # Distribution summary
    from collections import Counter
    picks = Counter(r["pick"] for r in results)
    total = len(results) or 1
    avg_conf = sum(r["conf"] for r in results) / total
    print(f"\nPick distribution: HOME={picks.get('HOME',0)} "
          f"({picks.get('HOME',0)/total*100:.1f}%)  "
          f"DRAW={picks.get('DRAW',0)} ({picks.get('DRAW',0)/total*100:.1f}%)  "
          f"AWAY={picks.get('AWAY',0)} ({picks.get('AWAY',0)/total*100:.1f}%)")
    print(f"Average confidence: {avg_conf*100:.1f}%")
    # Confidence bands
    bands = Counter()
    for r in results:
        c = r["conf"]
        if c >= 0.70: bands["≥70%"] += 1
        elif c >= 0.60: bands["60-70%"] += 1
        elif c >= 0.50: bands["50-60%"] += 1
        elif c >= 0.40: bands["40-50%"] += 1
        else: bands["<40%"] += 1
    print(f"Confidence bands: {dict(bands)}")


if __name__ == "__main__":
    asyncio.run(main())
