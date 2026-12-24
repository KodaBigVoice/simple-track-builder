"""FastTrack export server: Track Pack in, Assetto Corsa track folder out.

The builder sends the Track Pack with the person's Supabase sign-in token. The server asks
Supabase (as that person) whether they may export this track, builds the folder with
tools/ac/build_ac.py, then uses up a free track or credit and sends the zip back.
"""
import asyncio, io, json, os, re, shutil, subprocess, sys, tempfile, time, zipfile, logging

import httpx
from pydantic import BaseModel

try:
    from . import similarity as sim
except ImportError:
    import similarity as sim
from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(ROOT, 'tools', 'ac', 'build_ac.py')

def env(k, d=''): return os.environ.get(k, d).strip()
SUPABASE_URL = env('SUPABASE_URL').rstrip('/')
SUPABASE_ANON_KEY = env('SUPABASE_ANON_KEY')
SUPABASE_SERVICE_KEY = env('SUPABASE_SERVICE_KEY')          # Stripe webhook only
PAYMENTS_ENABLED = env('PAYMENTS_ENABLED', 'false').lower() == 'true'
STRIPE_SECRET_KEY = env('STRIPE_SECRET_KEY')
STRIPE_WEBHOOK_SECRET = env('STRIPE_WEBHOOK_SECRET')
STRIPE_PRICES = env('STRIPE_PRICES')                         # "price_abc:1,price_def:5" = price id : tracks it buys
SITE_URL = env('SITE_URL', 'https://kodabigvoice.github.io/simple-track-builder/')
ORIGINS = [o for o in env('ALLOWED_ORIGINS', 'https://kodabigvoice.github.io').split(',') if o]
DEV_FAKE_AUTH = env('DEV_FAKE_AUTH') == '1' and not env('RENDER')   # local testing only: token "dev" skips Supabase; never on Render
MAX_PACK = 40 * 1024 * 1024
BUILD_TIMEOUT = int(env('BUILD_TIMEOUT', '300'))
builds = asyncio.Semaphore(int(env('MAX_PARALLEL_BUILDS', '1')))
log = logging.getLogger('fasttrack'); logging.basicConfig(level=logging.INFO)

app = FastAPI(title='FastTrack export', docs_url=None, redoc_url=None)
app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=['GET', 'POST'],
                   allow_headers=['Authorization', 'Content-Type'], expose_headers=['Content-Disposition', 'X-FastTrack-Status'])


def fail(code, reason, message, /, **extra):
    extra = {k: v for k, v in extra.items() if k not in ('reason', 'message')}
    raise HTTPException(code, detail={'reason': reason, 'message': message, **extra})


@app.exception_handler(HTTPException)
async def http_error(_, exc):
    body = exc.detail if isinstance(exc.detail, dict) else {'reason': 'error', 'message': str(exc.detail)}
    return JSONResponse(body, status_code=exc.status_code)


async def rpc(token, fn, args):
    """Call a Supabase function as the signed-in person (their token decides auth.uid())."""
    if DEV_FAKE_AUTH and token == 'dev':
        return dev_rpc(fn, args)
    if not (SUPABASE_URL and SUPABASE_ANON_KEY):
        fail(503, 'not_configured', 'Accounts aren’t set up on the server yet.')
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f'{SUPABASE_URL}/rest/v1/rpc/{fn}', json=args,
                         headers={'apikey': SUPABASE_ANON_KEY, 'Authorization': f'Bearer {token}'})
    if r.status_code == 404 and fn in ('track_ref', 'note_mismatch'):
        return None                                   # database not updated yet (02-same-track-check.sql): skip the check
    if r.status_code == 404 and fn == 'export_check' and 'p_line' in args:
        return await rpc(token, fn, {k: v for k, v in args.items() if k != 'p_line'})
    if r.status_code in (401, 403):
        fail(401, 'signed_out', 'Your sign-in has expired. Sign in again.')
    if r.status_code >= 400:
        log.warning('rpc %s failed %s %s', fn, r.status_code, r.text[:300])
        fail(502, 'accounts_error', 'Couldn’t check your account. Try again in a minute.')
    return r.json()


_dev = {'free_used': 0, 'unlocked': set(), 'credits': 0}
_dev_ref = {}
def dev_rpc(fn, a):
    if fn == 'track_ref': return _dev_ref.get(a['p_key'])
    if fn == 'note_mismatch': return None
    if fn == 'my_status':
        return {'free_left': 1 - _dev['free_used'], 'credits': _dev['credits'], 'unlocked': len(_dev['unlocked']), 'payments_enabled': PAYMENTS_ENABLED}
    k = a['p_key']
    if k in _dev['unlocked']: via = 'unlocked'
    elif _dev['free_used'] < 1: via = 'free'
    elif _dev['credits'] > 0: via = 'credit'
    else: return {'allowed': False, 'reason': 'no_tracks_left', 'free_left': 0, 'credits': 0, 'payments_enabled': PAYMENTS_ENABLED}
    if a['p_commit']:
        if via == 'free': _dev['free_used'] += 1
        if via == 'credit': _dev['credits'] -= 1
        _dev['unlocked'].add(k)
        if a.get('p_line') and k not in _dev_ref: _dev_ref[k] = a['p_line']
    return {'allowed': True, 'via': via, 'free_left': 1 - _dev['free_used'], 'credits': _dev['credits'], 'payments_enabled': PAYMENTS_ENABLED}


def bearer(h):
    if not h or not h.lower().startswith('bearer '): fail(401, 'signed_out', 'Sign in to download for Assetto Corsa.')
    return h.split(' ', 1)[1].strip()


def read_pack(data):
    """Check the upload is a Track Pack and pull out its key and name."""
    try: z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile: fail(400, 'bad_pack', 'That isn’t a Track Pack.')
    names = z.namelist()
    tj = [n for n in names if n.endswith('/track.json') or n == 'track.json']
    if not tj: fail(400, 'bad_pack', 'That isn’t a Track Pack (no track.json).')
    if sum(i.file_size for i in z.infolist()) > 200 * 1024 * 1024: fail(413, 'too_big', 'That Track Pack is too big.')
    for n in names:
        if n.startswith('/') or '..' in n.split('/'): fail(400, 'bad_pack', 'That Track Pack has odd file names.')
    spec = json.loads(z.read(sorted(tj, key=len)[0]))
    if spec.get('format') != 'circuit-track-pack': fail(400, 'bad_pack', 'That isn’t a Track Pack.')
    key = spec.get('key') or ''
    if not re.fullmatch(r'[A-Za-z0-9_-]{6,40}', key):
        fail(400, 'old_pack', 'This Track Pack is from an older version of the builder. Download it again.')
    name = str(spec.get('name') or 'Track')[:120]
    cols = spec.get('centrelineColumns') or ['distance', 'x', 'y']
    ix, iy = cols.index('x'), cols.index('y')
    try:
        line = sim.simplify((spec.get('frame') or {}).get('origin'), [[r[ix], r[iy]] for r in spec['centreline']])
    except Exception:
        fail(400, 'bad_pack', 'That Track Pack has no usable centreline.')
    return key, name, line


def folder_name(name, key):
    s = re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')[:40] or 'track'
    return f'ft_{s}'


@app.get('/health')
async def health():
    return {'ok': True, 'payments': PAYMENTS_ENABLED, 'accounts': bool(SUPABASE_URL and SUPABASE_ANON_KEY)}


@app.get('/status')
async def status(authorization: str = Header(None)):
    return await rpc(bearer(authorization), 'my_status', {})


async def same_track_or_fail(token, key, name, line, pre):
    """A re-download of an unlocked track must still be (mostly) the track that was unlocked."""
    if pre.get('via') != 'unlocked': return None
    ref = await rpc(token, 'track_ref', {'p_key': key})
    if not ref: return None                       # unlocked before this check existed: this export becomes the reference
    sc = sim.score(line, ref)
    if sc < sim.THRESHOLD:
        await rpc(token, 'note_mismatch', {'p_key': key, 'p_name': name, 'p_score': sc, 'p_line': line})
        fail(409, 'different_track', 'This looks like a different track from the one you unlocked.', score=sc, **pre)
    return sc


class CheckBody(BaseModel):
    key: str
    name: str = ''
    origin: dict | None = None
    pts: list[list[float]] | None = None


@app.post('/check')
async def check(body: CheckBody, authorization: str = Header(None)):
    """Would this download be allowed, and how (unlocked / free / credit / different track)? Uses nothing up."""
    token = bearer(authorization)
    if not re.fullmatch(r'[A-Za-z0-9_-]{6,40}', body.key or ''): fail(400, 'bad_key', 'Bad track key.')
    st = await rpc(token, 'export_check', {'p_key': body.key, 'p_name': body.name[:120], 'p_commit': False, 'p_line': None})
    if st.get('allowed') and st.get('via') == 'unlocked' and body.pts:
        ref = await rpc(token, 'track_ref', {'p_key': body.key})
        if ref:
            sc = sim.score(sim.simplify(body.origin, body.pts), ref)
            st['score'] = sc
            if sc < sim.THRESHOLD: st.update(allowed=False, reason='different_track')
    return st


@app.post('/build')
async def build(pack: UploadFile = File(...), authorization: str = Header(None)):
    token = bearer(authorization)
    data = await pack.read(MAX_PACK + 1)
    if len(data) > MAX_PACK: fail(413, 'too_big', 'That Track Pack is too big (40 MB limit).')
    key, name, line = read_pack(data)
    pre = await rpc(token, 'export_check', {'p_key': key, 'p_name': name, 'p_commit': False, 'p_line': None})
    if not pre.get('allowed'):
        fail(402, pre.get('reason', 'no_tracks_left'), 'You’ve used your free track.', **pre)
    await same_track_or_fail(token, key, name, line, pre)
    folder = folder_name(name, key)
    t0 = time.time()
    async with builds:
        out_zip, report = await asyncio.to_thread(run_build, data, folder)
    log.info('built %s (%s) in %.1fs', folder, key, time.time() - t0)
    done = await rpc(token, 'export_check', {'p_key': key, 'p_name': name, 'p_commit': True, 'p_line': line})
    if not done.get('allowed'):
        fail(402, done.get('reason', 'no_tracks_left'), 'You’ve used your free track.', **done)
    st = json.dumps({k: done.get(k) for k in ('via', 'free_left', 'credits')})
    return Response(out_zip, media_type='application/zip', headers={
        'Content-Disposition': f'attachment; filename="{folder}.zip"', 'X-FastTrack-Status': st})


def run_build(data, folder):
    tmp = tempfile.mkdtemp(prefix='ft_')
    try:
        pack = os.path.join(tmp, 'pack.zip'); open(pack, 'wb').write(data)
        out = os.path.join(tmp, 'out')
        p = subprocess.run([sys.executable, BUILD, pack, out, '--folder', folder],
                           capture_output=True, text=True, timeout=BUILD_TIMEOUT)
        if p.returncode != 0:
            log.error('build failed: %s', p.stderr[-2000:])
            fail(500, 'build_failed', 'The game track couldn’t be built from this Track Pack. Nothing was charged.')
        report = json.loads(p.stdout.strip().splitlines()[-1])
        src = os.path.join(out, 'content', 'tracks', folder)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            for d, _, fs in os.walk(src):
                for f in fs:
                    full = os.path.join(d, f)
                    z.write(full, os.path.join(folder, os.path.relpath(full, src)))
        return buf.getvalue(), report
    except subprocess.TimeoutExpired:
        fail(504, 'build_timeout', 'Building took too long. Nothing was charged.')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- payments (off until PAYMENTS_ENABLED=true)
def prices():
    out = {}
    for part in STRIPE_PRICES.split(','):
        if ':' in part:
            pid, n = part.split(':', 1); out[pid.strip()] = int(n)
    return out


@app.post('/checkout')
async def checkout(request: Request, authorization: str = Header(None)):
    token = bearer(authorization)
    if not (PAYMENTS_ENABLED and STRIPE_SECRET_KEY):
        fail(503, 'payments_off', 'Buying tracks isn’t switched on yet.')
    body = await request.json()
    price = body.get('price'); table = prices()
    if price not in table: fail(400, 'bad_price', 'Unknown bundle.')
    async with httpx.AsyncClient(timeout=15) as c:     # who is this? (their token, checked by Supabase)
        u = await c.get(f'{SUPABASE_URL}/auth/v1/user', headers={'apikey': SUPABASE_ANON_KEY, 'Authorization': f'Bearer {token}'})
    if u.status_code != 200: fail(401, 'signed_out', 'Sign in again.')
    user = u.json()
    import stripe
    stripe.api_key = STRIPE_SECRET_KEY
    s = stripe.checkout.Session.create(
        mode='payment', line_items=[{'price': price, 'quantity': 1}],
        client_reference_id=user['id'], customer_email=user.get('email'),
        metadata={'credits': str(table[price])},
        success_url=SITE_URL + '?paid=1', cancel_url=SITE_URL + '?paid=0')
    return {'url': s.url}


@app.post('/stripe/webhook')
async def stripe_webhook(request: Request):
    if not (STRIPE_SECRET_KEY and STRIPE_WEBHOOK_SECRET and SUPABASE_SERVICE_KEY): fail(503, 'payments_off', 'off')
    import stripe
    payload = await request.body()
    try:
        ev = stripe.Webhook.construct_event(payload, request.headers.get('stripe-signature', ''), STRIPE_WEBHOOK_SECRET)
    except Exception:
        fail(400, 'bad_signature', 'bad signature')
    if ev['type'] == 'checkout.session.completed':
        s = ev['data']['object']
        if s.get('payment_status') == 'paid':
            args = {'p_user': s['client_reference_id'], 'p_credits': int(s['metadata']['credits']),
                    'p_session': s['id'], 'p_amount': s.get('amount_total')}
            async with httpx.AsyncClient(timeout=15) as c:
                h = {'apikey': SUPABASE_SERVICE_KEY}
                if SUPABASE_SERVICE_KEY.startswith('eyJ'): h['Authorization'] = f'Bearer {SUPABASE_SERVICE_KEY}'   # older JWT-style keys
                r = await c.post(f'{SUPABASE_URL}/rest/v1/rpc/add_credits', json=args, headers=h)
            if r.status_code >= 400:
                log.error('add_credits failed %s %s', r.status_code, r.text[:300]); fail(500, 'credit_failed', 'retry')
    return {'ok': True}
