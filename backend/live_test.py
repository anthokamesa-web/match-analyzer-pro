import asyncio, os, sys, uuid
from dotenv import load_dotenv
load_dotenv('/app/backend/.env')
sys.path.insert(0, '/app/backend')
from motor.motor_asyncio import AsyncIOMotorClient
from datetime import datetime, timezone
from auto_bet_engine import (
    AutoBetConfig, AutoBetState, SingleBetRequest,
    build_canonical_envelope, dedup_key, evaluate_risk_gates, new_bet_id,
)

USER_ID = '256a8034-4f3c-4b3f-a9fe-e0e646d81456'  # owner nzomatankama@yahoo.com

def _iso_now():
    return datetime.now(timezone.utc).isoformat()

async def main():
    client = AsyncIOMotorClient(os.environ['MONGO_URL'])
    db = client[os.environ['DB_NAME']]

    # 1. Force dry_run_first_n=0 so bet uses real `place` action
    await db.auto_bet_config.update_one(
        {'user_id': USER_ID},
        {'$set': {'dry_run_first_n': 0, 'max_stake_per_bet': 2.0, 'updated_at': _iso_now()}},
    )
    cfg_doc = await db.auto_bet_config.find_one({'user_id': USER_ID}, {'_id':0})
    cfg = AutoBetConfig.from_dict(cfg_doc)
    print(f'[1] auto_bet_config: dry_run_first_n={cfg.dry_run_first_n}, max_stake={cfg.max_stake_per_bet}')

    # 2. Also force autopilot min_stake=max_stake=1.0 (so scheduler picks pick $1)
    await db.autopilot_config.update_one(
        {'user_id': USER_ID},
        {'$set': {'min_stake': 1.0, 'max_stake': 1.0, 'updated_at': _iso_now()}},
    )

    # 3. Build direct bet ticket for Juventus vs Rennes (UEL — on Betway)
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    schedule_match = await db.quantum_matches.find_one(
        {'home_team': 'Juventus', 'away_team': 'Rennes',
         'kickoff_utc': {'$gte': today}},
        {'_id':0}
    )
    if not schedule_match:
        # Try fixtures
        schedule_match = await db.fixtures.find_one(
            {'home_team': 'Juventus', 'away_team': 'Rennes'},
            {'_id':0}
        )
    print('[2] Found schedule_match:', bool(schedule_match))
    match_id = schedule_match.get('match_id') or schedule_match.get('fixture_id') or schedule_match.get('id') if schedule_match else str(uuid.uuid4())

    req = SingleBetRequest(
        match_id=str(match_id),
        home_team='Juventus',
        away_team='Rennes',
        league='UEFA Europa League',
        market_label='Over/Under 1.5',
        pick='Over',
        odds=1.9,
        stake=1.0,
        quantum_confidence=80.3,
        event_match_confidence=0.95,
        kickoff_utc=datetime(2026, 10, 22, 16, 45, 0, tzinfo=timezone.utc),
        is_live=False,
        note='LIVE $1 CAD DRY-RUN iter251 validation',
    )

    open_pos = await db.auto_bet_tickets.count_documents({
        'user_id': USER_ID,
        'state': {'$in': ['validated','queued','placing','placed']},
    })
    placed_n = await db.auto_bet_tickets.count_documents({
        'user_id': USER_ID,
        'state': {'$in': ['placed','settled']},
    })
    print(f'[3] open_pos={open_pos} placed_n={placed_n}')

    verdict = evaluate_risk_gates(
        req, cfg,
        open_positions=open_pos,
        daily_realised_loss=0.0,
        placed_bets_count=placed_n,
        duplicate_exists=False,
    )
    print(f'[4] verdict: ok={verdict.ok} reasons={verdict.reasons} dry_run={verdict.dry_run} market={verdict.canonical_market_key} side={verdict.canonical_side}')
    if not verdict.ok:
        print('ABORT: risk gates failed')
        return

    bet_id = new_bet_id()
    now = _iso_now()
    dkey = dedup_key(req.match_id, verdict.canonical_market_key, verdict.canonical_side)
    doc = {
        'id': bet_id,
        'user_id': USER_ID,
        'source': 'manual_live_test',
        'state': AutoBetState.QUEUED.value,
        'timeline': [
            {'state': 'draft', 'at': now, 'note': 'manual live validation'},
            {'state': 'validated', 'at': now, 'note': 'risk gates passed'},
            {'state': 'queued', 'at': now, 'note': 'queued'},
        ],
        'request': {
            'match_id': req.match_id, 'home_team': req.home_team, 'away_team': req.away_team,
            'league': req.league, 'market_label': req.market_label, 'pick': req.pick,
            'odds': req.odds, 'stake': req.stake,
            'quantum_confidence': req.quantum_confidence,
            'event_match_confidence': req.event_match_confidence,
            'kickoff_utc': '2026-10-22T16:45:00+00:00',
            'is_live': False, 'accepted_disclaimer': True, 'note': req.note,
        },
        'canonical': build_canonical_envelope(req, verdict),
        'dedup_key': dkey, 'stake': 1.0, 'odds': 1.9,
        'dry_run': verdict.dry_run, 'guard_reasons': verdict.reasons,
        'betway_bet_id': None, 'settlement': None,
        'created_at': now, 'updated_at': now, 'placed_at': None,
    }
    await db.auto_bet_tickets.insert_one(doc)
    print(f'[5] bet_id={bet_id} dry_run={verdict.dry_run} stake=$1.00 CAD')

    # Fire worker inline
    from routes.auto_bet_routes import _place_worker
    print('[6] Launching _place_worker (timeout 180s)...')
    try:
        await asyncio.wait_for(_place_worker(db, bet_id, USER_ID, cfg.dry_run_first_n), timeout=200)
    except asyncio.TimeoutError:
        print('[6] worker TIMEOUT')

    # Final state
    final = await db.auto_bet_tickets.find_one({'id': bet_id}, {'_id':0, 'screenshot_b64':0})
    import json
    print('[7] FINAL STATE:')
    print(json.dumps({k:v for k,v in final.items() if k not in ['canonical','timeline']}, default=str, indent=2))
    print('TIMELINE:')
    for t in final.get('timeline',[]):
        print(f"   {t.get('state')} @ {t.get('at')} note={t.get('note')}")

    # Balance
    bal = await db.betway_balance.find_one({'user_id': USER_ID}, {'_id':0})
    print('BALANCE DOC:', bal)

asyncio.run(main())
