import math
import os
import random
import hmac
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_caching import Cache
from sqlalchemy import inspect, or_, text
from dotenv import load_dotenv

from models import db, Team, Match, TournamentSetting
from bracket_logic import random_pairs, build_bracket_slots, round_pairs_from_slots, next_pow2

# ---------- Environment & Configuration Setup ----------

BASEDIR = os.path.abspath(os.path.dirname(__file__))

load_dotenv(os.path.join(BASEDIR, '.env'))

SECRET_KEY = os.environ.get("SECRET_KEY")
APP_PASSWORD = os.environ.get("APP_PASSWORD")

if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY environment variable is missing! Make sure it is defined in your environment variables.")

if not APP_PASSWORD:
    raise RuntimeError("APP_PASSWORD environment variable is missing! Make sure it is defined in your environment variables.")

app = Flask(__name__, static_folder='Image Files')
LOGO_FILENAME = 'Horizontal Railside Rumble.png'

# Rate limiter setup to prevent login brute-forcing on Render
limiter = Limiter(
    get_remote_address,
    app=app,
    # Avoid applying broad global limits that can trigger Render health-check 429s.
    # Login is protected explicitly with a per-route limiter below.
    default_limits=[],
    storage_uri="memory://"
)

# Setup Flask-Caching (using SimpleCache optimized for fast local memory retrieval)
cache = Cache(app, config={
    'CACHE_TYPE': 'SimpleCache',
    'CACHE_DEFAULT_TIMEOUT': 5
})

database_url = os.environ.get("DATABASE_URL")
if database_url:
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql+psycopg2://", 1)
    elif database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+psycopg2://", 1)

app.config['SQLALCHEMY_DATABASE_URI'] = database_url or ('sqlite:///' + os.path.join(BASEDIR, 'bracket.db'))
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_pre_ping': True,
    'pool_recycle': 300,
}
app.config['SECRET_KEY'] = SECRET_KEY
# The admin login lives in the session cookie. SameSite=Lax stops other websites from
# submitting forms (e.g. Reset Tournament) with it; Secure keeps it HTTPS-only on Render
# (Render sets the RENDER env var) while still allowing plain-http local testing.
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = bool(os.environ.get('RENDER'))
db.init_app(app)


@app.route('/healthz')
def healthz():
    return 'ok', 200


@app.after_request
def cache_logo(response):
    if (request.endpoint == 'static' and request.view_args
            and request.view_args.get('filename') == LOGO_FILENAME):
        response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    return response


STAGE1_ROUNDS = ['s1_r1', 's1_r2']
STAGE_LABELS = {
    's1_r1': 'Stage 1 – Round 1',
    's1_r2': 'Stage 1 – Round 2',
    'decider': 'Decider Round (1-1 bots)',
    's2': 'Stage 2 – Single Elimination',
    's2_placement': 'Bronze Placement Match'
}
BOT_CLASSES = ['3lb', '1lb', '1lb_plant']
CLASS_LABELS = {
    '3lb': '3lb Beetleweights',
    '1lb': '1lb Antweights',
    '1lb_plant': '1lb PLANT',
}
# Rounds that are drawn from a given round's results. Once one of these exists, the
# earlier round is treated as locked.
NEXT_STAGES = {
    's1_r1': ('s1_r2',),
    's1_r2': ('decider', 's2'),
    'decider': ('s2',),
}
REST_PERIOD = timedelta(minutes=20)


def utcnow():
    """Naive UTC timestamp (what the DB columns store); avoids deprecated datetime.utcnow()."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_id(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def get_by_id(model, value):
    """Look up a row from a form/query value; None if the id is missing or not a number."""
    row_id = parse_id(value)
    return db.session.get(model, row_id) if row_id is not None else None


def form_value_changed(name):
    """True if a submitted form value differs from the value the page was rendered with.

    Result forms send every match on the page, plus an orig_<name> copy of each value as it
    was when the page loaded. Skipping untouched values stops a stale page (another device,
    another tab, or the back button) from wiping results entered since it was loaded.
    """
    orig_name = f'orig_{name}'
    if orig_name not in request.form:
        return True
    return request.form.get(name, '') != request.form.get(orig_name, '')

# ---------- Auth Helpers & Context ----------

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("authenticated"):
            flash("Please log in as Admin to access this page.", "error")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated_function


@app.context_processor
def inject_auth_status():
    return dict(is_authenticated=session.get("authenticated", False))


def skip_public_page_cache():
    return bool(session.get('authenticated') or session.get('_flashes'))


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute")  # Protect login from brute-force/timing attacks
def login():
    if request.method == "POST":
        password = request.form.get("password", "")
        # Use constant-time comparison to prevent timing attacks
        if hmac.compare_digest(password.encode('utf-8'), APP_PASSWORD.encode('utf-8')):
            session["authenticated"] = True
            flash("Successfully logged in as Admin!", "info")
            return redirect(url_for("index"))
        else:
            flash("Invalid password! Please try again.", "error")
            return redirect(url_for("login"))
            
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("authenticated", None)
    flash("You have been logged out.", "info")
    return redirect(url_for("index"))


with app.app_context():
    db.create_all()
    try:
        insp = inspect(db.engine)
        team_columns = [c['name'] for c in insp.get_columns('team')]
        if 'assigned_team_name' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN assigned_team_name VARCHAR(80) DEFAULT \'\''))
        if 'bot_class' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN bot_class VARCHAR(20) DEFAULT \'3lb\''))
        if 'checked_in' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN checked_in BOOLEAN DEFAULT FALSE'))
        if 'safety_waiver' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN safety_waiver BOOLEAN DEFAULT FALSE'))
        if 'registration_fee' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN registration_fee BOOLEAN DEFAULT FALSE'))
        if 'waiver_check_in' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN waiver_check_in BOOLEAN DEFAULT FALSE'))
            if 'checked_in' in team_columns and 'safety_waiver' in team_columns:
                db.session.execute(text(
                    'UPDATE team SET waiver_check_in = '
                    'CASE WHEN checked_in = TRUE OR safety_waiver = TRUE THEN TRUE ELSE FALSE END'
                ))
        if 'weigh_in' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN weigh_in BOOLEAN DEFAULT FALSE'))
        if 'safety' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN safety BOOLEAN DEFAULT FALSE'))
        if 'pit_table_number' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN pit_table_number VARCHAR(20)'))
        if 'notes' not in team_columns:
            db.session.execute(text("ALTER TABLE team ADD COLUMN notes VARCHAR(255) NOT NULL DEFAULT ''"))
        if 'last_match_end_time' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN last_match_end_time TIMESTAMP'))
        if 'extension_used' not in team_columns:
            db.session.execute(text('ALTER TABLE team ADD COLUMN extension_used BOOLEAN DEFAULT FALSE'))

        match_columns = [c['name'] for c in insp.get_columns('match')]
        if 'bot_class' not in match_columns:
            db.session.execute(text('ALTER TABLE match ADD COLUMN bot_class VARCHAR(20) DEFAULT \'3lb\''))
        if 'result_type' not in match_columns:
            db.session.execute(text('ALTER TABLE match ADD COLUMN result_type VARCHAR(10)'))
        if 'queue_status' not in match_columns:
            db.session.execute(text('ALTER TABLE match ADD COLUMN queue_status VARCHAR(20) DEFAULT \'queued\''))
        if 'queue_order' not in match_columns:
            db.session.execute(text('ALTER TABLE match ADD COLUMN queue_order INTEGER DEFAULT 0'))
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    existing_settings = {row.key for row in TournamentSetting.query.all()}
    for cls in BOT_CLASSES:
        if cls not in existing_settings:
            db.session.add(TournamentSetting(key=cls, enabled=True))
    db.session.commit()


# ---------- helpers with caching optimization ----------

@cache.memoize(timeout=5)
def get_class_settings():
    return {s.key: s.enabled for s in TournamentSetting.query.all()}


def enabled_classes():
    settings = get_class_settings()
    return [cls for cls in BOT_CLASSES if settings.get(cls, True)]


def active_teams(bot_class=None):
    query = Team.query.filter_by(dropped=False)
    if bot_class:
        query = query.filter_by(bot_class=bot_class)
    else:
        enabled = enabled_classes()
        query = query.filter(Team.bot_class.in_(enabled))
    return query.order_by(Team.name).all()


def matches_for(stage, round_num=None, bot_class=None):
    q = Match.query.filter_by(stage=stage)
    if round_num is not None:
        q = q.filter_by(round_num=round_num)
    if bot_class:
        q = q.filter_by(bot_class=bot_class)
    else:
        enabled = enabled_classes()
        q = q.filter(Match.bot_class.in_(enabled))
    return q.order_by(Match.slot_index).all()


def round_generated(stage, round_num=1, bot_class=None):
    return len(matches_for(stage, round_num, bot_class)) > 0


def round_locked(stage, round_num=1, bot_class=None):
    ms = matches_for(stage, round_num, bot_class)
    return len(ms) > 0 and all(m.locked for m in ms)


def round_complete(stage, round_num=1, bot_class=None):
    ms = matches_for(stage, round_num, bot_class)
    return len(ms) > 0 and all(m.winner_id is not None for m in ms)


def stage1_records(bot_class=None):
    records = {t.id: [0, 0] for t in active_teams(bot_class)}
    for stage in STAGE1_ROUNDS:
        for m in matches_for(stage, bot_class=bot_class):
            if m.winner_id is None:
                continue
            participants = [tid for tid in (m.team1_id, m.team2_id) if tid is not None]
            for tid in participants:
                if tid not in records:
                    continue
                if tid == m.winner_id:
                    records[tid][0] += 1
                else:
                    records[tid][1] += 1
    return records


def stage1_buckets(bot_class=None):
    records = stage1_records(bot_class)
    teams_by_id = {t.id: t for t in active_teams(bot_class)}
    two_oh, one_one, oh_two, incomplete = [], [], [], []
    for tid, (w, l) in records.items():
        team = teams_by_id.get(tid)
        if team is None:
            continue
        if w + l < 2:
            incomplete.append(team)
        elif w == 2:
            two_oh.append(team)
        elif w == 1:
            one_one.append(team)
        else:
            oh_two.append(team)
    return two_oh, one_one, oh_two, incomplete


def stage1_round1_groups(bot_class=None):
    winners, losers = [], []
    for m in matches_for('s1_r1', 1, bot_class=bot_class):
        if m.is_bye:
            if m.winner_id is not None:
                winners.append(m.winner_id)
            continue
        if m.winner_id is None:
            continue
        loser_id = m.team1_id if m.winner_id == m.team2_id else m.team2_id
        winners.append(m.winner_id)
        if loser_id is not None:
            losers.append(loser_id)
    return winners, losers


def stage1_team_groups(bot_class=None):
    winners, losers = stage1_round1_groups(bot_class)
    groups = {tid: 'winner' for tid in winners}
    groups.update({tid: 'loser' for tid in losers})
    return groups


def lock_stage1_round1(bot_class=None):
    for m in matches_for('s1_r1', 1, bot_class=bot_class):
        m.locked = True
    cache.clear()  # Invalidate cache on mutations
    db.session.commit()


def lock_stage2_prereqs(bot_class=None):
    for stage in ('s1_r1', 's1_r2', 'decider'):
        for m in matches_for(stage, 1, bot_class=bot_class):
            m.locked = True
    cache.clear()
    db.session.commit()


def later_round_generated(stage, bot_class):
    """True once a round drawn from this round's results exists (see NEXT_STAGES)."""
    return any(round_generated(nxt, 1, bot_class) for nxt in NEXT_STAGES.get(stage, ()))


def stage1_bye_ids(bot_class):
    """Bots that already got a bye in Stage 1 (Round 1 or Round 2)."""
    return {m.team1_id for stage in STAGE1_ROUNDS
            for m in matches_for(stage, 1, bot_class=bot_class) if m.is_bye and m.team1_id}


def create_round_matches(stage, team_ids, round_num=1, bot_class='3lb', rng=None, excluded_bye_ids=None):
    Match.query.filter_by(stage=stage, round_num=round_num, bot_class=bot_class).delete()
    shuffled_ids = list(team_ids)
    random.shuffle(shuffled_ids)

    pairs, bye = random_pairs(shuffled_ids, rng=rng, excluded_bye_ids=excluded_bye_ids)
    for i, (a, b) in enumerate(pairs):
        db.session.add(Match(stage=stage, round_num=round_num, slot_index=i,
                              team1_id=a, team2_id=b, bot_class=bot_class, locked=False))
    if bye is not None:
        db.session.add(Match(stage=stage, round_num=round_num, slot_index=len(pairs),
                              team1_id=bye, team2_id=None, bot_class=bot_class, is_bye=True,
                              winner_id=bye, locked=True))
    cache.clear()
    db.session.commit()


def create_stage1_round2_matches(bot_class):
    Match.query.filter_by(stage='s1_r2', round_num=1, bot_class=bot_class).delete()
    
    round1_byes = {m.team1_id for m in matches_for('s1_r1', 1, bot_class=bot_class) if m.is_bye and m.team1_id}
    
    winners, losers = stage1_round1_groups(bot_class)
    # slot_index keeps counting across both groups so every Round 2 match gets its own number
    # (it used to restart at 0 for the losers group, interleaving the two groups).
    slot = 0
    for group in (winners, losers):
        pairs, bye = random_pairs(group, excluded_bye_ids=round1_byes)
        for a, b in pairs:
            db.session.add(Match(stage='s1_r2', round_num=1, slot_index=slot,
                                  team1_id=a, team2_id=b, bot_class=bot_class, locked=False))
            slot += 1
        if bye is not None:
            db.session.add(Match(stage='s1_r2', round_num=1, slot_index=slot,
                                  team1_id=bye, team2_id=None, bot_class=bot_class, is_bye=True,
                                  winner_id=bye, locked=True))
            slot += 1
    lock_stage1_round1(bot_class)
    cache.clear()
    db.session.commit()


def stage1_stats(bot_class=None):
    stats = {}
    for t in active_teams(bot_class):
        stats[t.id] = {
            'team': t,
            'wins': 0,
            'losses': 0,
            'to': 0,
            'ko': 0,
            'jd': 0,
            'loss_to': 0,
            'loss_ko': 0,
            'loss_jd': 0,
            'record': '0-0',
        }
    for stage in STAGE1_ROUNDS + ['decider']:
        for m in matches_for(stage, bot_class=bot_class):
            if m.winner_id is None:
                continue
            if m.is_bye:
                tid = m.winner_id
                if tid in stats:
                    stats[tid]['wins'] += 1
                continue
            for tid in (m.team1_id, m.team2_id):
                if tid not in stats:
                    continue
                if tid == m.winner_id:
                    stats[tid]['wins'] += 1
                    if m.result_type == 'TO':
                        stats[tid]['to'] += 1
                    elif m.result_type == 'KO':
                        stats[tid]['ko'] += 1
                    elif m.result_type == 'JD':
                        stats[tid]['jd'] += 1
                else:
                    stats[tid]['losses'] += 1
                    if m.result_type == 'TO':
                        stats[tid]['loss_to'] += 1
                    elif m.result_type == 'KO':
                        stats[tid]['loss_ko'] += 1
                    elif m.result_type == 'JD':
                        stats[tid]['loss_jd'] += 1
    for stat in stats.values():
        stat['record'] = f"{stat['wins']}-{stat['losses']}"
    return stats


def stage1_standings(bot_class=None):
    stats = list(stage1_stats(bot_class).values())
    two_oh = [s for s in stats if s['wins'] == 2 and s['losses'] == 0]
    others = [s for s in stats if not (s['wins'] == 2 and s['losses'] == 0)]
    
    two_oh.sort(key=lambda item: (
        -item['to'],
        -item['ko'],
        item['jd'],
        item['team'].name
    ))
    
    others.sort(key=lambda item: (
        -item['wins'],
        item['loss_to'],
        item['loss_ko'],
        -item['loss_jd'],
        -item['to'],
        -item['ko'],
        item['team'].name
    ))
    return two_oh + others


def class_decider_done(bot_class=None):
    decider_needed = round_complete('s1_r1', 1, bot_class) and round_complete('s1_r2', 1, bot_class) and len(stage1_buckets(bot_class)[1]) > 0
    if round_generated('decider', 1, bot_class):
        return round_complete('decider', 1, bot_class)
    return not decider_needed


def class_stage2_ready(bot_class=None):
    return round_complete('s1_r1', 1, bot_class) and round_complete('s1_r2', 1, bot_class) and class_decider_done(bot_class)


def stage2_placement_match(bot_class=None):
    matches = Match.query.filter_by(stage='s2_placement', bot_class=bot_class).order_by(Match.slot_index).all()
    return matches[0] if matches else None


def stage2_qualifiers(bot_class=None):
    standings = stage1_standings(bot_class)
    two_oh = [stat['team'].id for stat in standings if stat['wins'] == 2 and stat['losses'] == 0]
    decider_winners = {m.winner_id for m in matches_for('decider', 1, bot_class=bot_class) if m.winner_id}
    decider_order = [stat['team'].id for stat in standings if stat['team'].id in decider_winners]
    return two_oh + decider_order


def current_selected_class(default='3lb'):
    selected = request.values.get('class')
    enabled = enabled_classes()
    if selected in enabled:
        return selected
    for cls in enabled:
        if class_stage2_ready(cls):
            return cls
    return enabled[0] if enabled else default


def stage2_bracket_data(bot_class=None):
    round1 = matches_for('s2', 1, bot_class=bot_class)
    if not round1:
        # Preview size: the real qualifier count once Stage 1 is done, otherwise every bot.
        if class_stage2_ready(bot_class):
            count = len(stage2_qualifiers(bot_class))
        else:
            count = len(active_teams(bot_class))
        if count == 0:
            return None
        slot_count = next_pow2(count)
        if slot_count < 2:
            slot_count = 2
        total_rounds = int(math.log2(slot_count))
        rounds = []
        for r in range(1, total_rounds + 1):
            matches_in_round = slot_count // (2 ** r)
            placeholders = [{'team1': None, 'team2': None, 'winner': None, 'generated': False, 'is_bye': False} for _ in range(matches_in_round)]
            rounds.append({'round': r, 'matches': placeholders, 'generated': False})
        return rounds

    slot_count = len(round1) * 2
    total_rounds = int(math.log2(slot_count))
    rounds = []

    for r in range(1, total_rounds + 1):
        actual = matches_for('s2', r, bot_class=bot_class)
        if actual:
            rounds.append({'round': r, 'matches': actual, 'generated': True})
            continue

        prev = rounds[r - 2]['matches'] if r > 1 else []
        placeholders = []
        winners = []
        for m in prev:
            if isinstance(m, Match):
                if m.winner_id is not None:
                    winners.append(m.winner_id)
                elif m.is_bye and m.team1_id is not None:
                    winners.append(m.team1_id)
                else:
                    winners.append(None)
            else:
                if m.get('is_bye') and m.get('team1') is not None:
                    winners.append(m.get('team1').id if hasattr(m.get('team1'), 'id') else m.get('team1'))
                else:
                    winners.append(m.get('winner'))
        for i in range(0, len(winners), 2):
            a = winners[i]
            b = winners[i + 1] if i + 1 < len(winners) else None
            placeholders.append({
                'team1': db.session.get(Team, a) if a else None,
                'team2': db.session.get(Team, b) if b else None,
                'winner': a if (b is None and a is not None and r == 1) else None,
                'generated': False,
                'is_bye': False,
            })
        rounds.append({'round': r, 'matches': placeholders, 'generated': False})

    return rounds


def check_rest_status(team):
    """Returns (is_ready, remaining_seconds) for a 20-minute rest window."""
    if not team or not team.last_match_end_time:
        return True, 0
    elapsed = utcnow() - team.last_match_end_time
    if elapsed >= REST_PERIOD:
        return True, 0
    remaining = REST_PERIOD - elapsed
    return False, int(remaining.total_seconds())


def move_match_to_queue_bottom(match):
    """Put a match at the very end of its class's upcoming queue.

    Matches that were never dragged have queue_order -1 and sort after numbered ones, so a
    plain "max + 1" could land a re-queued match at the TOP. Numbering the whole queue in
    its current order first guarantees the match really ends up last.
    """
    others = Match.query.filter(
        Match.bot_class == match.bot_class,
        Match.is_bye == False,
        Match.queue_status == 'queued',
        Match.winner_id == None,
        Match.id != match.id
    ).all()
    for position, other in enumerate(sorted(others, key=queue_order_sort_key)):
        other.queue_order = position
    match.queue_status = 'queued'
    match.queue_order = len(others)


def current_in_progress(bot_class):
    return Match.query.filter_by(bot_class=bot_class, queue_status='in_progress', winner_id=None).first()


def update_match_winner(match, winner_id, unlock_on_reset=False):
    if winner_id == match.winner_id:
        return False

    if winner_id is not None:
        if winner_id not in (match.team1_id, match.team2_id):
            raise ValueError('Winner must be one of the bots in the match.')
        if match.winner_id is None:
            # First result for this match: start both bots' repair timers. Fixing a
            # mis-clicked winner later doesn't restart them.
            now = utcnow()
            for tid in (match.team1_id, match.team2_id):
                team = db.session.get(Team, tid) if tid else None
                if team:
                    team.last_match_end_time = now
        # A finished match leaves the queue, even if nobody pressed "Move to Results Queue".
        match.queue_status = 'completed'
    elif match.winner_id is not None:
        move_match_to_queue_bottom(match)
        match.result_type = None
        if unlock_on_reset:
            match.locked = False

    was_reset = match.winner_id is not None and winner_id is None
    match.winner_id = winner_id
    return was_reset


def order_matches_by_queue(matches):
    return sorted(matches, key=queue_order_sort_key)


def queue_order_sort_key(match):
    if match.queue_order is None or match.queue_order < 0:
        return (1, 0, match.stage, match.round_num, match.slot_index, match.id)
    return (0, match.queue_order, '', 0, 0, match.id)


def generate_stage2_round1(bot_class):
    """Seed the Stage 2 bracket for a class. Returns an error message, or None on success."""
    if not class_stage2_ready(bot_class):
        return 'Finish Stage 1 and the decider round before generating the Stage 2 bracket.'
    qualifiers = stage2_qualifiers(bot_class)
    if len(qualifiers) < 2:
        return (f'Stage 2 needs at least 2 qualified bots; {CLASS_LABELS[bot_class]} '
                f'has {len(qualifiers)}.')
    slots = build_bracket_slots(qualifiers)
    Match.query.filter_by(stage='s2', bot_class=bot_class).delete()
    Match.query.filter_by(stage='s2_placement', bot_class=bot_class).delete()
    for i, (a, b) in enumerate(round_pairs_from_slots(slots)):
        if a is None or b is None:
            real = a if a is not None else b
            db.session.add(Match(stage='s2', round_num=1, slot_index=i,
                                  team1_id=real, team2_id=None, bot_class=bot_class, is_bye=True,
                                  winner_id=real, locked=True))
        else:
            db.session.add(Match(stage='s2', round_num=1, slot_index=i,
                                  team1_id=a, team2_id=b, bot_class=bot_class, locked=False))
    cache.clear()
    db.session.commit()
    lock_stage2_prereqs(bot_class)
    return None


def stage2_round1_pairings_editable(bot_class):
    if stage2_bracket_finalized(bot_class):
        return False
    matches = matches_for('s2', 1, bot_class=bot_class)
    if not matches:
        return False
    if Match.query.filter(
            Match.stage == 's2',
            Match.bot_class == bot_class,
            Match.round_num > 1).first():
        return False
    return all(
        match.is_bye or (
            match.winner_id is None
            and not match.locked
            and match.queue_status == 'queued'
        )
        for match in matches
    )


def stage2_bracket_finalized(bot_class):
    setting = TournamentSetting.query.filter_by(
        key=f'stage2_finalized_{bot_class}',
        enabled=True
    ).first()
    return setting is not None


# ---------- dashboard & competitor routes ----------

@app.route('/')
def index():
    if not session.get("authenticated"):
        return redirect(url_for("competitor_dashboard"))

    enabled = enabled_classes()
    current_class = current_selected_class('3lb')
    class_counts = {cls: len(active_teams(cls)) for cls in enabled}
    total_active_count = sum(class_counts.values())

    teams = active_teams(current_class)
    two_oh, one_one, oh_two, incomplete = ([], [], [], [])
    s1_done = round_complete('s1_r1', bot_class=current_class) and round_complete('s1_r2', bot_class=current_class)
    if s1_done:
        two_oh, one_one, oh_two, incomplete = stage1_buckets(current_class)

    decider_needed = s1_done and len(one_one) > 0
    decider_done = round_complete('decider', bot_class=current_class) if round_generated('decider', 1, current_class) else (decider_needed is False and s1_done)

    stage2_started = round_generated('s2', 1, bot_class=current_class)
    stage2_ready_class = next((cls for cls in enabled if class_stage2_ready(cls)), None)

    return render_template('index.html', teams=teams, s1_done=s1_done,
                           two_oh=two_oh, one_one=one_one, oh_two=oh_two,
                           incomplete=incomplete, decider_needed=decider_needed,
                           decider_generated=round_generated('decider', 1, current_class),
                           decider_done=decider_done, stage2_started=stage2_started,
                           stage2_ready_class=stage2_ready_class,
                           current_class=current_class,
                           total_active_count=total_active_count,
                           class_counts=class_counts,
                           CLASS_LABELS=CLASS_LABELS)


@app.route('/competitor')
@cache.cached(timeout=5, query_string=True, unless=skip_public_page_cache)
def competitor_dashboard():
    current_class = current_selected_class('3lb')
    enabled = enabled_classes()

    in_progress = current_in_progress(current_class)
    # Same order as the admin queue and the overlay (un-dragged matches go last, not first).
    queued_matches = [item['match'] for item in upcoming_queue_items(current_class)]
    bracket = stage2_bracket_data(current_class)
    placement_match = stage2_placement_match(current_class)
    champion = None

    if bracket and len(bracket) > 0:
        last = bracket[-1]
        if last.get('matches'):
            final_match = last['matches'][0]
            if isinstance(final_match, Match) and final_match.winner_id:
                champion = final_match.winner
            elif isinstance(final_match, dict) and final_match.get('winner'):
                champion = db.session.get(Team, final_match.get('winner'))

    return render_template('competitor_dashboard.html',
                           in_progress=in_progress,
                           queued_matches=queued_matches,
                           bracket=bracket,
                           placement_match=placement_match,
                           champion=champion,
                           current_class=current_class,
                           BOT_CLASSES=enabled,
                           CLASS_LABELS=CLASS_LABELS)


@app.route('/standings')
@cache.cached(timeout=5, query_string=True, unless=skip_public_page_cache)
def standings():
    current_class = request.args.get('class', '3lb')
    enabled = enabled_classes()
    if current_class not in enabled:
        current_class = enabled[0] if enabled else '3lb'
    
    st = stage1_standings(current_class)
    return render_template('standings.html',
                           standings=st,
                           current_class=current_class,
                           BOT_CLASSES=enabled,
                           CLASS_LABELS=CLASS_LABELS)


@app.route('/standings/overlay')
@cache.cached(timeout=5, query_string=True)
def standings_overlay():
    current_class = request.args.get('class', '3lb')
    enabled = enabled_classes()
    if current_class not in enabled:
        current_class = enabled[0] if enabled else '3lb'

    return render_template('standings_overlay.html',
                           standings=stage1_standings(current_class))


@app.route('/competitor_results')
@cache.cached(timeout=5, query_string=True, unless=skip_public_page_cache)
def competitor_results():
    current_class = request.args.get('class', '3lb')
    enabled = enabled_classes()
    if current_class not in enabled:
        current_class = enabled[0] if enabled else '3lb'

    stages = STAGE1_ROUNDS + ['decider', 's2', 's2_placement']
    grouped_matches = {}
    for stg in stages:
        ms = Match.query.filter_by(stage=stg, bot_class=current_class).order_by(Match.round_num, Match.slot_index).all()
        if ms:
            grouped_matches[STAGE_LABELS.get(stg, stg)] = ms

    return render_template('competitor_results.html',
                           grouped_matches=grouped_matches,
                           current_class=current_class,
                           BOT_CLASSES=enabled,
                           CLASS_LABELS=CLASS_LABELS)


@app.route('/timers')
@cache.cached(timeout=5, query_string=True, unless=skip_public_page_cache)
def competitor_timers():
    current_class = request.args.get('class', '3lb')
    enabled = enabled_classes()
    if current_class not in enabled:
        current_class = enabled[0] if enabled else '3lb'
    
    teams = Team.query.filter_by(bot_class=current_class, dropped=False).order_by(Team.name).all()
    
    s1_done = round_complete('s1_r1', bot_class=current_class) and round_complete('s1_r2', bot_class=current_class)
    eliminated_stage1_ids = set()
    if s1_done:
        _, _, oh_two, _ = stage1_buckets(current_class)
        for t in oh_two:
            eliminated_stage1_ids.add(t.id)
            
    if round_generated('decider', 1, current_class):
        for m in matches_for('decider', 1, bot_class=current_class):
            if m.winner_id is not None:
                loser_id = m.team1_id if m.winner_id == m.team2_id else m.team2_id
                if loser_id:
                    eliminated_stage1_ids.add(loser_id)

    bracket = stage2_bracket_data(current_class)
    placement_match = stage2_placement_match(current_class)
    
    top_four_ids = set()
    if bracket and len(bracket) > 0:
        last = bracket[-1]
        if last.get('matches'):
            final_match = last['matches'][0]
            if isinstance(final_match, Match):
                if final_match.team1_id: top_four_ids.add(final_match.team1_id)
                if final_match.team2_id: top_four_ids.add(final_match.team2_id)
            elif isinstance(final_match, dict):
                if final_match.get('team1'): top_four_ids.add(final_match['team1'].id if hasattr(final_match['team1'], 'id') else final_match['team1'])
                if final_match.get('team2'): top_four_ids.add(final_match['team2'].id if hasattr(final_match['team2'], 'id') else final_match['team2'])
    if placement_match:
        if placement_match.team1_id: top_four_ids.add(placement_match.team1_id)
        if placement_match.team2_id: top_four_ids.add(placement_match.team2_id)

    bracket_eliminated_ids = set()
    r = 1
    while round_generated('s2', r, current_class):
        round_matches = matches_for('s2', r, bot_class=current_class)
        for m in round_matches:
            if m.winner_id is not None and not m.is_bye:
                loser_id = m.team1_id if m.winner_id == m.team2_id else m.team2_id
                if loser_id and loser_id not in top_four_ids:
                    bracket_eliminated_ids.add(loser_id)
        r += 1

    timer_data = []
    for t in teams:
        if t.id in eliminated_stage1_ids and t.id not in top_four_ids:
            continue
        if t.id in bracket_eliminated_ids and t.id not in top_four_ids:
            continue

        is_ready, rem_secs = check_rest_status(t)
        timer_data.append({
            'team': t,
            'is_ready': is_ready,
            'remaining_seconds': rem_secs
        })

    return render_template('competitor_timers.html',
                           timer_data=timer_data,
                           current_class=current_class,
                           BOT_CLASSES=enabled,
                           CLASS_LABELS=CLASS_LABELS)


@app.route('/admin/timers', methods=['GET', 'POST'])
@login_required
def admin_timers():
    current_class = request.args.get('class', '3lb')
    enabled = enabled_classes()
    if current_class not in enabled:
        current_class = enabled[0] if enabled else '3lb'

    if request.method == 'POST':
        action = request.form.get('action')
        t = get_by_id(Team, request.form.get('team_id'))

        if t:
            if action == 'grant_extension' and not t.extension_used:
                # Add 20 minutes to whatever repair time is left. A timer that already ran
                # out (or never started) counts as 0 left, so the extension is always a
                # full 20 minutes instead of being silently wasted.
                expired_start = utcnow() - REST_PERIOD
                rest_start = t.last_match_end_time
                if rest_start is None or rest_start < expired_start:
                    rest_start = expired_start
                t.last_match_end_time = rest_start + REST_PERIOD
                t.extension_used = True
                cache.clear()
                db.session.commit()
                flash(f'Granted 20-minute extension to {t.name}.', 'info')
            elif action == 'reset_extension':
                t.extension_used = False
                cache.clear()
                db.session.commit()
                flash(f'Reset extension status for {t.name}.', 'info')
            elif action == 'reset_timer':
                t.last_match_end_time = None
                cache.clear()
                db.session.commit()
                flash(f'Reset repair timer for {t.name}.', 'info')
        return redirect(url_for('admin_timers', **{'class': current_class}))

    teams = Team.query.filter_by(bot_class=current_class, dropped=False).order_by(Team.name).all()
    timer_data = []
    for t in teams:
        is_ready, rem_secs = check_rest_status(t)
        timer_data.append({
            'team': t,
            'is_ready': is_ready,
            'remaining_seconds': rem_secs
        })

    return render_template('admin_timers.html',
                           timer_data=timer_data,
                           current_class=current_class,
                           BOT_CLASSES=enabled,
                           CLASS_LABELS=CLASS_LABELS)


# ---------- teams ----------

@app.route('/teams', methods=['GET', 'POST'])
@login_required
def teams():
    current_class = current_selected_class('3lb')

    if request.method == 'POST':
        action = request.form.get('action')
        bot_class = request.form.get('bot_class', current_class)
        if bot_class not in BOT_CLASSES:
            bot_class = '3lb'

        if action == 'add':
            bot_name = request.form.get('bot_name', '').strip()
            assigned_team_name = request.form.get('assigned_team_name', '').strip()
            pit_table_number = request.form.get('pit_table_number', '').strip() or None
            if bot_name and assigned_team_name:
                if Team.query.filter_by(name=bot_name).first():
                    flash(f'Bot "{bot_name}" already exists.', 'error')
                else:
                    db.session.add(Team(name=bot_name, assigned_team_name=assigned_team_name,
                                        bot_class=bot_class, pit_table_number=pit_table_number))
                    cache.clear()
                    db.session.commit()
            else:
                flash('Please provide both a bot name and the assigned team name.', 'error')
        elif action == 'bulk_add':
            bulk = request.form.get('bulk_bots', '').strip()
            entries = [entry.strip() for entry in bulk.split(',') if entry.strip()]
            added = 0
            skipped = []
            for entry in entries:
                if '-' not in entry:
                    skipped.append(f'Invalid format: {entry}')
                    continue
                bot_name, assigned_team_name = [part.strip() for part in entry.split('-', 1)]
                if not bot_name or not assigned_team_name:
                    skipped.append(f'Invalid pair: {entry}')
                    continue
                if Team.query.filter_by(name=bot_name).first():
                    skipped.append(f'Bot "{bot_name}" already exists')
                    continue
                db.session.add(Team(name=bot_name, assigned_team_name=assigned_team_name,
                                    bot_class=bot_class))
                added += 1
            if added > 0:
                cache.clear()
                db.session.commit()
                flash(f'Added {added} bots.', 'info')
            if skipped:
                flash('Bulk add skipped: ' + '; '.join(skipped), 'error')
        elif action == 'edit':
            t = get_by_id(Team, request.form.get('team_id'))
            if t:
                bot_name = request.form.get(f'bot_name_{t.id}')
                assigned_team_name = request.form.get(f'assigned_team_name_{t.id}')
                pit_table_number = request.form.get(f'pit_table_number_{t.id}')
                notes = request.form.get(f'notes_{t.id}')
                registration_fee = bool(request.form.get(f'registration_fee_{t.id}'))
                waiver_check_in = bool(request.form.get(f'waiver_check_in_{t.id}'))
                weigh_in = bool(request.form.get(f'weigh_in_{t.id}'))
                safety = bool(request.form.get(f'safety_{t.id}'))
                bot_class_value = request.form.get(f'bot_class_{t.id}', t.bot_class)
                if bot_class_value not in BOT_CLASSES:
                    bot_class_value = t.bot_class
                if (bot_class_value != t.bot_class
                        and stage2_bracket_finalized(t.bot_class)
                        and Match.query.filter(
                            Match.stage == 's2',
                            Match.bot_class == t.bot_class,
                            or_(Match.team1_id == t.id, Match.team2_id == t.id)
                        ).first()):
                    flash('Reset the tournament before moving bots out of a finalized Stage 2 bracket.', 'error')
                    return redirect(url_for('teams', **{'class': current_class}))
                if bot_name is not None and assigned_team_name is not None:
                    bot_name = bot_name.strip()
                    assigned_team_name = assigned_team_name.strip()
                    if not bot_name or not assigned_team_name:
                        flash('Bot name and assigned team name are required.', 'error')
                        return redirect(url_for('teams', **{'class': bot_class}))
                    duplicate = Team.query.filter(Team.name == bot_name, Team.id != t.id).first()
                    if duplicate:
                        flash(f'Bot "{bot_name}" already exists.', 'error')
                        return redirect(url_for('teams', **{'class': bot_class}))
                    t.name = bot_name
                    t.assigned_team_name = assigned_team_name
                if pit_table_number is not None:
                    t.pit_table_number = pit_table_number.strip() or None
                if notes is not None:
                    t.notes = notes.strip()
                t.registration_fee = registration_fee
                t.waiver_check_in = waiver_check_in
                t.weigh_in = weigh_in
                t.safety = safety
                t.bot_class = bot_class_value
                cache.clear()
                db.session.commit()
        elif action == 'delete':
            t = get_by_id(Team, request.form.get('team_id'))
            if t:
                if stage2_bracket_finalized(t.bot_class):
                    flash('Reset the tournament before deleting bots from a class with a finalized Stage 2 bracket.', 'error')
                else:
                    Match.query.filter(or_(Match.team1_id == t.id,
                                            Match.team2_id == t.id,
                                            Match.winner_id == t.id)).delete(synchronize_session=False)
                    db.session.delete(t)
                    cache.clear()
                    db.session.commit()
        elif action == 'clear_all':
            if stage2_bracket_finalized(bot_class):
                flash('Reset the tournament before clearing a class with a finalized Stage 2 bracket.', 'error')
            else:
                Match.query.filter_by(bot_class=bot_class).delete(synchronize_session=False)
                Team.query.filter_by(bot_class=bot_class).delete(synchronize_session=False)
                cache.clear()
                db.session.commit()
                flash(f'All {CLASS_LABELS[bot_class]} bots cleared.', 'info')
        return redirect(url_for('teams', **{'class': bot_class}))

    all_teams = Team.query.filter_by(bot_class=current_class).order_by(Team.name).all()
    return render_template('teams.html', teams=all_teams, current_class=current_class,
                           BOT_CLASSES=enabled_classes(), CLASS_LABELS=CLASS_LABELS)


@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    if request.method == 'POST':
        for cls in BOT_CLASSES:
            enabled_value = bool(request.form.get(f'enabled_{cls}'))
            setting = TournamentSetting.query.filter_by(key=cls).first()
            if setting:
                setting.enabled = enabled_value
            else:
                db.session.add(TournamentSetting(key=cls, enabled=enabled_value))
        cache.clear()
        db.session.commit()
        flash('Global tournament settings updated.', 'info')
        return redirect(url_for('settings'))

    settings = TournamentSetting.query.filter(
        TournamentSetting.key.in_(BOT_CLASSES)
    ).order_by(TournamentSetting.key).all()
    return render_template('settings.html', settings=settings, CLASS_LABELS=CLASS_LABELS)


# ---------- stage 1 rounds & decider round (shared workflow) ----------

def round_view(stage, round_num, team_id_source, back_url, generate_func=None):
    bot_class = request.values.get('class')
    enabled = enabled_classes()
    if bot_class not in enabled:
        bot_class = enabled[0] if enabled else '3lb'
    label = f"{STAGE_LABELS[stage]} — {CLASS_LABELS[bot_class]}"

    if request.method == 'POST':
        action = request.form.get('action')
        here = url_for(request.endpoint, **{'class': bot_class})
        # Pairings can only change while the round is unlocked and nothing was drawn from it.
        # The buttons are already hidden then; this also stops a stale page or double-submit.
        pairings_frozen = (round_locked(stage, round_num, bot_class)
                           or later_round_generated(stage, bot_class))
        if action == 'generate':
            if pairings_frozen:
                flash("This round is locked, so its pairings can't be re-drawn.", 'error')
                return redirect(here)
            if any(m.queue_status in ('in_progress', 'awaiting_results')
                   for m in matches_for(stage, round_num, bot_class=bot_class)):
                flash('A match from this round is in progress or awaiting results. '
                      'Re-queue it before re-drawing the round.', 'error')
                return redirect(here)
            if stage == 's1_r2' and not round_complete('s1_r1', 1, bot_class):
                flash('Finish Round 1 results before opening Round 2.', 'error')
                return redirect(here)
            if stage == 'decider' and not (round_complete('s1_r1', 1, bot_class)
                                           and round_complete('s1_r2', 1, bot_class)):
                flash('Finish Round 1 and Round 2 results before opening the decider round.', 'error')
                return redirect(here)
            if generate_func:
                generate_func(bot_class)
            else:
                ids = team_id_source(bot_class)
                # A bot that already had a Stage 1 bye shouldn't get a free decider win too.
                excluded = stage1_bye_ids(bot_class) if stage == 'decider' else None
                create_round_matches(stage, ids, round_num, bot_class=bot_class,
                                     excluded_bye_ids=excluded)
            cache.clear()
            return redirect(here)
        elif action == 'save_edits':
            if pairings_frozen:
                flash("This round is locked, so its pairings can't be edited.", 'error')
                return redirect(here)
            ms = matches_for(stage, round_num, bot_class=bot_class)
            # Edits can only rearrange the bots already fighting in this round, so nobody gets
            # dropped, doubled up, or pulled in from another bucket (e.g. a 2-0 bot in the decider).
            pool = {tid for m in ms if not m.is_bye for tid in (m.team1_id, m.team2_id) if tid}
            assigned = set()
            groups = stage1_team_groups(bot_class) if stage == 's1_r2' else {}
            new_pairs = []
            for m in ms:
                if m.is_bye:
                    continue
                t1 = parse_id(request.form.get(f'team1_{m.id}'))
                t2 = parse_id(request.form.get(f'team2_{m.id}'))
                if (t1 is None or t2 is None or t1 == t2 or t1 in assigned or t2 in assigned
                        or t1 not in pool or t2 not in pool):
                    flash('Each bot in this round must appear exactly once. No changes saved.', 'error')
                    return redirect(here)
                if stage == 's1_r2' and groups.get(t1) != groups.get(t2):
                    flash('Round 2 pairings must match winners with winners and losers with losers.', 'error')
                    return redirect(here)
                assigned.update((t1, t2))
                new_pairs.append((m, t1, t2))
            for m, t1, t2 in new_pairs:
                m.team1_id, m.team2_id = t1, t2
            cache.clear()
            db.session.commit()
            return redirect(here)
        elif action == 'lock':
            for m in matches_for(stage, round_num, bot_class=bot_class):
                m.locked = True
            cache.clear()
            db.session.commit()
            return redirect(here + '#results')
        elif action == 'results':
            winner_changed_any = False
            for m in matches_for(stage, round_num, bot_class=bot_class):
                winner_field = f'winner_{m.id}'
                type_field = f'result_type_{m.id}'
                if m.is_bye or winner_field not in request.form:
                    continue
                winner_changed = form_value_changed(winner_field)
                type_changed = type_field in request.form and form_value_changed(type_field)
                if not winner_changed and not type_changed:
                    continue  # untouched on this page; leave whatever is saved now
                if winner_changed:
                    winner_value = request.form.get(winner_field, '')
                    try:
                        new_winner_id = int(winner_value) if winner_value else None
                    except ValueError:
                        db.session.rollback()
                        flash('Invalid winner selection. No results saved.', 'error')
                        return redirect(here + '#results')
                    if new_winner_id is not None and new_winner_id not in (m.team1_id, m.team2_id):
                        db.session.rollback()
                        flash('Winner must be one of the bots in the match. No results saved.', 'error')
                        return redirect(here + '#results')
                    if new_winner_id != m.winner_id:
                        winner_changed_any = True
                    if update_match_winner(m, new_winner_id):
                        m.result_type = None
                        continue
                m.result_type = request.form.get(type_field) or None
            if winner_changed_any and later_round_generated(stage, bot_class):
                flash('Heads up: the next round was already drawn from these results. '
                      'Check that its pairings still make sense.', 'info')
            cache.clear()
            db.session.commit()
            return redirect(here + '#results')
        return redirect(here)

    generated = round_generated(stage, round_num, bot_class)
    locked = round_locked(stage, round_num, bot_class) or later_round_generated(stage, bot_class)
    complete = round_complete(stage, round_num, bot_class)
    round1_ready = round_complete('s1_r1', 1, bot_class) if stage == 's1_r2' else True

    matches = matches_for(stage, round_num, bot_class=bot_class)
    if locked:
        matches = order_matches_by_queue(matches)
    # Pairing dropdowns only offer the bots already in this round (see save_edits).
    round_team_ids = {tid for m in matches if not m.is_bye for tid in (m.team1_id, m.team2_id) if tid}
    all_active = [t for t in active_teams(bot_class) if t.id in round_team_ids]
    extra_context = {}
    if stage == 's1_r2':
        extra_context['team_groups'] = stage1_team_groups(bot_class)
        extra_context['round1_ready'] = round1_ready
    return render_template('round.html', label=label, stage=stage, matches=matches,
                           generated=generated, locked=locked, complete=complete,
                           all_teams=all_active, back_url=back_url,
                           current_class=bot_class, BOT_CLASSES=enabled, CLASS_LABELS=CLASS_LABELS,
                           **extra_context)


@app.route('/round/s1_r1', methods=['GET', 'POST'])
@login_required
def s1_r1():
    return round_view('s1_r1', 1, lambda bot_class: [t.id for t in active_teams(bot_class)], url_for('index'))


@app.route('/round/s1_r2', methods=['GET', 'POST'])
@login_required
def s1_r2():
    return round_view('s1_r2', 1, lambda bot_class: [t.id for t in active_teams(bot_class)], url_for('index'), generate_func=create_stage1_round2_matches)


@app.route('/round/decider', methods=['GET', 'POST'])
@login_required
def decider():
    def decider_team_ids(bot_class):
        _, one_one, _, _ = stage1_buckets(bot_class)
        return [t.id for t in one_one]
    return round_view('decider', 1, decider_team_ids, url_for('index'))


# ---------- stage 2 bracket ----------

@app.route('/stage2/bracket', methods=['GET', 'POST'])
@login_required
def stage2_bracket():
    bot_class = request.values.get('class')
    enabled = enabled_classes()
    if bot_class not in enabled:
        bot_class = next((cls for cls in enabled if class_stage2_ready(cls)), None)
        bot_class = bot_class if bot_class else (enabled[0] if enabled else '3lb')

    last_key = f'stage2_last_round_{bot_class}'

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'generate_round1':
            if stage2_bracket_finalized(bot_class):
                flash('This Stage 2 bracket is finalized and cannot be regenerated.', 'error')
            else:
                error = generate_stage2_round1(bot_class)
                if error:
                    flash(error, 'error')
                else:
                    session[last_key] = 1
        elif action == 'reset_stage2':
            Match.query.filter(
                Match.bot_class == bot_class,
                Match.stage.in_(('s2', 's2_placement'))
            ).delete(synchronize_session=False)
            TournamentSetting.query.filter_by(
                key=f'stage2_finalized_{bot_class}'
            ).delete(synchronize_session=False)
            session.pop(last_key, None)
            cache.clear()
            db.session.commit()
            flash(
                f'{CLASS_LABELS[bot_class]} Stage 2 bracket reset. '
                'Teams and Stage 1 results were kept.',
                'info'
            )
        elif action == 'save_pairings':
            matches = matches_for('s2', 1, bot_class=bot_class)
            if stage2_bracket_finalized(bot_class):
                flash('This Stage 2 bracket is finalized; its pairings cannot be changed.', 'error')
                return redirect(url_for('stage2_bracket', **{'class': bot_class}))
            if not stage2_round1_pairings_editable(bot_class):
                flash('Stage 2 first-round pairings can only be changed before a match starts or results are entered.', 'error')
                return redirect(url_for('stage2_bracket', **{'class': bot_class}))

            seeded_team_ids = {
                team_id
                for match in matches
                for team_id in (match.team1_id, match.team2_id)
                if team_id is not None
            }
            assigned_team_ids = set()
            updated_pairings = []
            invalid_pairings = False

            for match in matches:
                team1_field = f'team1_{match.id}'
                team2_field = f'team2_{match.id}'
                if team1_field not in request.form or team2_field not in request.form:
                    invalid_pairings = True
                    break

                team1_id = parse_id(request.form.get(team1_field))
                team2_value = request.form.get(team2_field)
                team2_id = parse_id(team2_value) if team2_value else None
                if (team1_id is None or (team2_value and team2_id is None)
                        or team1_id == team2_id):
                    invalid_pairings = True
                    break

                for team_id in (team1_id, team2_id):
                    if team_id is not None:
                        if team_id not in seeded_team_ids or team_id in assigned_team_ids:
                            invalid_pairings = True
                            break
                        assigned_team_ids.add(team_id)
                if invalid_pairings:
                    break
                updated_pairings.append((match, team1_id, team2_id))

            if invalid_pairings or assigned_team_ids != seeded_team_ids:
                flash('Each Stage 2 qualifier must appear exactly once in the first-round pairings.', 'error')
                return redirect(url_for('stage2_bracket', **{'class': bot_class}))

            for match, team1_id, team2_id in updated_pairings:
                match.team1_id = team1_id
                match.team2_id = team2_id
                match.is_bye = team2_id is None
                match.winner_id = team1_id if match.is_bye else None
                match.result_type = None
                match.locked = match.is_bye
            cache.clear()
            db.session.commit()
            flash('Stage 2 first-round pairings updated.', 'info')
        elif action == 'finalize_bracket':
            if not class_stage2_ready(bot_class) or not round_generated('s2', 1, bot_class):
                flash('Generate a Stage 2 bracket before finalizing it.', 'error')
                return redirect(url_for('stage2_bracket', **{'class': bot_class}))
            setting_key = f'stage2_finalized_{bot_class}'
            status = TournamentSetting.query.filter_by(key=setting_key).first()
            if status is None:
                db.session.add(TournamentSetting(key=setting_key, enabled=True))
            else:
                status.enabled = True
            cache.clear()
            db.session.commit()
            flash('Stage 2 bracket finalized. Match view is now available and pairings are locked.', 'info')
        return redirect(url_for('stage2_bracket', **{'class': bot_class}))

    bracket = stage2_bracket_data(bot_class)
    bracket_finalized = stage2_bracket_finalized(bot_class)
    first_round_teams = []
    if bracket and bracket[0].get('generated'):
        seeded_team_ids = {
            team_id
            for match in bracket[0]['matches']
            for team_id in (match.team1_id, match.team2_id)
            if team_id is not None
        }
        first_round_teams = Team.query.filter(Team.id.in_(seeded_team_ids))\
                                      .order_by(Team.name).all()
    pairings_editable = stage2_round1_pairings_editable(bot_class)
    placement_match = stage2_placement_match(bot_class)
    qualifiers_ready = class_stage2_ready(bot_class)
    champion = None
    second_place = None
    third_place = None
    if bracket and len(bracket) > 0:
        last = bracket[-1]
        if last.get('matches'):
            final_match = last['matches'][0]
            if isinstance(final_match, Match) and final_match.winner_id:
                champion = final_match.winner
                if final_match.team1 and final_match.team2:
                    second_place = final_match.team2 if final_match.winner_id == final_match.team1_id else final_match.team1
            elif isinstance(final_match, dict) and final_match.get('winner'):
                champion = db.session.get(Team, final_match.get('winner'))
    if placement_match and placement_match.winner_id:
        third_place = placement_match.winner
    return render_template('stage2_bracket.html', bracket=bracket,
                           placement_match=placement_match,
                           qualifiers_ready=qualifiers_ready,
                           first_round_teams=first_round_teams,
                           pairings_editable=pairings_editable,
                           bracket_finalized=bracket_finalized,
                           champion=champion, second_place=second_place, third_place=third_place,
                           current_class=bot_class, BOT_CLASSES=enabled,
                           CLASS_LABELS=CLASS_LABELS)


@app.route('/stage2/overlay')
@cache.cached(timeout=5, query_string=True)
def stage2_overlay():
    bot_class = current_selected_class('3lb')
    bracket = stage2_bracket_data(bot_class)
    return render_template('stage2_overlay.html', bracket=bracket)


@app.route('/stage2/<int:round_num>', methods=['GET', 'POST'])
@login_required
def stage2(round_num):
    bot_class = request.values.get('class')
    enabled = enabled_classes()
    if bot_class not in enabled:
        bot_class = next((cls for cls in enabled if class_stage2_ready(cls)), None)
        bot_class = bot_class if bot_class else (enabled[0] if enabled else '3lb')

    if not stage2_bracket_finalized(bot_class):
        flash('Finalize the Stage 2 bracket before opening match view.', 'error')
        return redirect(url_for('stage2_bracket', **{'class': bot_class}))

    last_key = f'stage2_last_round_{bot_class}'

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'generate_round1':
            error = generate_stage2_round1(bot_class)
            if error:
                flash(error, 'error')
            else:
                session[last_key] = 1
        elif action == 'results':
            save_matches = matches_for('s2', round_num, bot_class=bot_class)
            placement_matches = matches_for('s2_placement', bot_class=bot_class)

            # Determine if this is the final round (no next round generated and single match)
            next_exists = round_generated('s2', round_num + 1, bot_class)
            final_match = None
            regular_matches = []
            if not next_exists and len(save_matches) == 1:
                final_match = save_matches[0]
            elif not next_exists:
                regular_matches = save_matches
            elif any(f'winner_{m.id}' in request.form and form_value_changed(f'winner_{m.id}')
                     for m in save_matches):
                # These winners already advanced into the next round; changing one now would
                # leave the bracket inconsistent.
                flash(f'Round {round_num} results are locked because Round {round_num + 1} '
                      'has been generated.', 'error')

            results_matches = regular_matches + placement_matches
            if final_match:
                results_matches.append(final_match)
            for m in results_matches:
                if m.is_bye:
                    continue
                winner_field = f'winner_{m.id}'
                if winner_field not in request.form or not form_value_changed(winner_field):
                    continue  # not on this form, or untouched since the page loaded
                winner_value = request.form.get(winner_field, '')
                try:
                    new_winner_id = int(winner_value) if winner_value else None
                except ValueError:
                    db.session.rollback()
                    flash('Invalid winner selection. No results saved.', 'error')
                    return redirect(url_for('stage2', round_num=round_num,
                                            **{'class': bot_class}) + '#results')
                if new_winner_id is not None and new_winner_id not in (m.team1_id, m.team2_id):
                    db.session.rollback()
                    flash('Winner must be one of the bots in the match. No results saved.', 'error')
                    return redirect(url_for('stage2', round_num=round_num,
                                            **{'class': bot_class}) + '#results')

                update_match_winner(
                    m,
                    new_winner_id,
                    unlock_on_reset=(m is final_match or m in placement_matches)
                )
                m.result_type = None

            # Process final match separately to avoid mixing it with other rounds
            if final_match and final_match.winner_id:
                final_match.locked = True

            # Lock any placement matches with a winner
            for m in placement_matches:
                if m.winner_id:
                    m.locked = True

            cache.clear()
            db.session.commit()
            session[f'stage2_last_round_{bot_class}'] = round_num
        elif action == 'generate_next':
            prev = matches_for('s2', round_num, bot_class=bot_class)
            next_round = round_num + 1
            if round_generated('s2', next_round, bot_class):
                # Already advanced (double-click or back button): don't rebuild the next
                # round, which would wipe its results.
                return redirect(url_for('stage2', round_num=next_round, **{'class': bot_class}))
            if len(prev) < 2 or any(m.winner_id is None for m in prev):
                flash('Enter every result in this round before advancing.', 'error')
                return redirect(url_for('stage2', round_num=round_num, **{'class': bot_class}))
            for m in prev:
                m.locked = True
            db.session.commit()
            winners = [m.winner_id for m in prev]
            Match.query.filter_by(stage='s2', round_num=next_round, bot_class=bot_class).delete()
            for i in range(0, len(winners), 2):
                a, b = winners[i], winners[i + 1]
                if a is None or b is None:
                    real = a if a is not None else b
                    db.session.add(Match(stage='s2', round_num=next_round, slot_index=i // 2,
                                          team1_id=real, team2_id=None, bot_class=bot_class, is_bye=True,
                                          winner_id=real, locked=True))
                else:
                    db.session.add(Match(stage='s2', round_num=next_round, slot_index=i // 2,
                                          team1_id=a, team2_id=b, bot_class=bot_class, locked=False))
            if len(prev) == 2:
                losers = []
                for m in prev:
                    if m.winner_id == m.team1_id:
                        losers.append(m.team2_id)
                    elif m.winner_id == m.team2_id:
                        losers.append(m.team1_id)
                if len(losers) == 2 and all(losers):
                    Match.query.filter_by(stage='s2_placement', bot_class=bot_class).delete()
                    db.session.add(Match(stage='s2_placement', round_num=1, slot_index=0,
                                          team1_id=losers[0], team2_id=losers[1], bot_class=bot_class, locked=False))
            cache.clear()
            db.session.commit()
            session[last_key] = next_round
            return redirect(url_for('stage2', round_num=next_round, **{'class': bot_class}))
        elif action == 'end_tournament':
            for m in matches_for('s2', bot_class=bot_class) + matches_for('s2_placement', bot_class=bot_class):
                m.locked = True
            cache.clear()
            db.session.commit()
            flash('Tournament ended. All Stage 2 matches are now locked.', 'info')
            return redirect(url_for('stage2', round_num=round_num, **{'class': bot_class}))
        return redirect(url_for('stage2', round_num=round_num, **{'class': bot_class}))

    generated_rounds = [r for r in range(1, 20) if round_generated('s2', r, bot_class)]
    highest_round = generated_rounds[-1] if generated_rounds else None
    remembered = session.get(last_key)
    if not round_generated('s2', round_num, bot_class):
        if remembered and round_generated('s2', remembered, bot_class):
            return redirect(url_for('stage2', round_num=remembered, **{'class': bot_class}))
        if highest_round:
            return redirect(url_for('stage2', round_num=highest_round, **{'class': bot_class}))

    session[last_key] = round_num

    all_rounds = {}
    r = 1
    while round_generated('s2', r, bot_class):
        all_rounds[r] = matches_for('s2', r, bot_class)
        r += 1

    current = order_matches_by_queue(matches_for('s2', round_num, bot_class))
    current_generated = bool(current)
    current_locked = round_locked('s2', round_num, bot_class) if current else False
    next_generated = round_generated('s2', round_num + 1, bot_class)
    complete = round_complete('s2', round_num, bot_class) if current else False
    is_final = complete and len(current) == 1
    champion = current[0].winner if is_final else None
    second_place = None
    if is_final:
        final = current[0]
        if final.winner_id == final.team1_id:
            second_place = final.team2
        else:
            second_place = final.team1
    placement_match = stage2_placement_match(bot_class)
    placement_complete = placement_match and placement_match.winner_id is not None
    third_place = placement_match.winner if placement_complete else None

    decider_needed = round_complete('s1_r1', 1, bot_class) and round_complete('s1_r2', 1, bot_class) and len(stage1_buckets(bot_class)[1]) > 0
    decider_done = round_complete('decider', 1, bot_class) if round_generated('decider', 1, bot_class) else (not decider_needed)
    qualifiers_ready = round_complete('s1_r1', 1, bot_class) and round_complete('s1_r2', 1, bot_class) and decider_done

    return render_template('stage2_match.html', all_rounds=all_rounds, current_matches=current,
                           round_num=round_num, current_generated=current_generated,
                           current_locked=current_locked, next_generated=next_generated,
                           complete=complete, is_final=is_final, champion=champion,
                           second_place=second_place, third_place=third_place,
                           placement_match=placement_match, placement_complete=placement_complete,
                           qualifiers_ready=qualifiers_ready,
                           current_class=bot_class, BOT_CLASSES=enabled, CLASS_LABELS=CLASS_LABELS)


# ---------- queue system ----------

def upcoming_queue_items(bot_class):
    queued_raw = Match.query.filter_by(bot_class=bot_class, queue_status='queued', winner_id=None)\
                            .all()
    queued_raw = sorted(queued_raw, key=queue_order_sort_key)
    return [{
        'match': match,
        'both_rested': (
            (check_rest_status(match.team1)[0] if match.team1 else True)
            and (check_rest_status(match.team2)[0] if match.team2 else True)
        )
    } for match in queued_raw]


@app.route('/queue', methods=['GET', 'POST'])
@login_required
def queue():
    current_class = current_selected_class('3lb')
    enabled = enabled_classes()

    if request.method == 'POST':
        action = request.form.get('action')
        m = get_by_id(Match, request.form.get('match_id'))

        if m and m.stage in ('s2', 's2_placement') and not stage2_bracket_finalized(m.bot_class):
            flash('Finalize the Stage 2 bracket before managing its matches.', 'error')
            return redirect(url_for('queue', **{'class': current_class}))

        if action == 'start_match' and m:
            if m.is_bye or m.winner_id is not None or m.queue_status != 'queued':
                flash('That match is no longer waiting in the queue.', 'error')
            elif current_in_progress(m.bot_class):
                flash('A match is already in progress. Finish or re-queue it first.', 'error')
            else:
                m.queue_status = 'in_progress'
                cache.clear()
                db.session.commit()

        elif action == 'requeue_bottom' and m:
            if m.is_bye:
                flash("Byes are automatic wins and can't be re-queued.", 'error')
            elif (m.winner_id is not None and m.stage == 's2'
                  and round_generated('s2', m.round_num + 1, m.bot_class)):
                flash("This result already sent a bot into the next Stage 2 round, "
                      "so the match can't be re-queued.", 'error')
            else:
                if m.winner_id is not None:
                    # Same path as clearing a result on the round page: clears the winner and
                    # result type and moves the match to the bottom. Stage 1 rounds stay locked
                    # (unlocking flipped the round page back to pairing-edit mode); Stage 2
                    # final/bronze matches unlock so a new result can be entered.
                    update_match_winner(m, None, unlock_on_reset=m.stage in ('s2', 's2_placement'))
                else:
                    move_match_to_queue_bottom(m)
                cache.clear()
                db.session.commit()
                flash('Match sent back to the bottom of the upcoming queue.', 'info')

        elif action == 'finish_match' and m and m.winner_id is None:
            m.queue_status = 'awaiting_results'
            cache.clear()
            db.session.commit()

        elif action == 'auto_fill_queue':
            queued = Match.query.filter(
                Match.bot_class == current_class,
                Match.is_bye == False,
                Match.winner_id == None,
                Match.queue_status == 'queued'
            ).all()
            queued = sorted(queued, key=queue_order_sort_key)

            for idx, match in enumerate(queued):
                match.queue_order = idx
            cache.clear()
            db.session.commit()
            flash('Queue refreshed with upcoming matches.', 'info')

        return redirect(url_for('queue', **{'class': current_class}))

    in_progress = current_in_progress(current_class)
    queued_matches = upcoming_queue_items(current_class)

    awaiting_results = Match.query.filter_by(bot_class=current_class, queue_status='awaiting_results', winner_id=None)\
                                   .order_by(Match.id.desc()).all()

    completed_matches = Match.query.filter(Match.bot_class == current_class, Match.winner_id != None,
                                           Match.is_bye == False)\
                                   .order_by(Match.id.desc()).all()

    return render_template('queue.html',
                           in_progress=in_progress,
                           queued_matches=queued_matches,
                           awaiting_results=awaiting_results,
                           completed_matches=completed_matches,
                           current_class=current_class,
                           BOT_CLASSES=enabled,
                           CLASS_LABELS=CLASS_LABELS)


@app.route('/queue/overlay')
@cache.cached(timeout=5, query_string=True)
def queue_overlay():
    current_class = current_selected_class('3lb')
    return render_template('queue_overlay.html',
                           queued_matches=upcoming_queue_items(current_class))


@app.route('/api/reorder_queue', methods=['POST'])
@login_required
def reorder_queue():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get('order'), list):
        return jsonify({'status': 'error', 'message': 'A queue order is required.'}), 400

    current_class = current_selected_class('3lb')
    queued_matches = Match.query.filter_by(
        bot_class=current_class, queue_status='queued', winner_id=None
    ).all()
    queued_by_id = {
        match.id: match
        for match in sorted(queued_matches, key=queue_order_sort_key)
    }
    order_data = payload['order']
    ordered_matches = []
    seen_ids = set()
    for match_id in order_data:
        try:
            match_id = int(match_id)
        except (TypeError, ValueError):
            continue
        match = queued_by_id.get(match_id)
        if match and match_id not in seen_ids:
            ordered_matches.append(match)
            seen_ids.add(match_id)

    for match in queued_by_id.values():
        if match.id not in seen_ids:
            ordered_matches.append(match)
    for position, match in enumerate(ordered_matches):
        match.queue_order = position
    cache.clear()
    db.session.commit()
    return jsonify({'status': 'success'})


@app.route('/reset', methods=['POST'])
@login_required
def reset_tournament():
    Match.query.delete()
    TournamentSetting.query.filter(
        TournamentSetting.key.in_([f'stage2_finalized_{cls}' for cls in BOT_CLASSES])
    ).delete(synchronize_session=False)
    Team.query.update({
        Team.last_match_end_time: None,
        Team.extension_used: False
    })
    cache.clear()
    db.session.commit()
    flash('Tournament has been reset. All match pairings, results, and repair timers have been cleared.', 'info')
    return redirect(url_for('index'))


if __name__ == '__main__':
    app.run(debug=False, port=5000)