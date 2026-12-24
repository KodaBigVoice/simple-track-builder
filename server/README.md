# FastTrack export server and accounts

The builder (index.html) stays a static page on GitHub Pages. Two things sit behind it:

- **Supabase**: sign-in by email link, and who has which tracks unlocked (`supabase/schema.sql`).
- **The export server** on Render (`app.py`): takes a Track Pack, checks the person may export it,
  runs `tools/ac/build_ac.py`, and sends back the Assetto Corsa folder as a zip.

Until both exist and the builder is given their addresses, the builder's "Assetto Corsa track"
download says it's coming soon and everything else works as before.

## 1. Supabase (about 10 minutes)

1. supabase.com → New project. Name it `fasttrack`, region London or Frankfurt, save the database password somewhere.
2. SQL Editor → New query → paste all of `supabase/schema.sql` → Run. It should say "Success. No rows returned".
3. Authentication → Sign In / Providers → Email: leave **Enable email provider** on. Turn **Confirm email** on.
4. Authentication → URL Configuration:
   - Site URL: `https://kodabigvoice.github.io/simple-track-builder/`
   - Redirect URLs: add `https://kodabigvoice.github.io/simple-track-builder/**`
5. Project Settings → API Keys: copy the **Project URL**, the **publishable** key (`sb_publishable_…`) and a **secret** key (`sb_secret_…`).
   The publishable key is safe to put in the page and goes in `SUPABASE_ANON_KEY`. The secret key only goes into Render, as `SUPABASE_SERVICE_KEY`.
6. Before the beta: Supabase's built-in email only sends a handful of sign-in emails an hour.
   Authentication → Emails → SMTP Settings: connect a sender such as Resend (free for 3,000 emails a month).

Change the allowance any time in Table Editor → `app_settings` (`free_tracks`).
Give a beta tester extra tracks: Table Editor → `profiles` → their row → `credits`.

## 2. Render (about 10 minutes)

1. render.com → sign in with GitHub → New → Blueprint → pick `simple-track-builder`. Render reads `render.yaml`.
2. Fill in the secrets it asks for: `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_KEY`.
   Leave the Stripe ones empty while `PAYMENTS_ENABLED` is `false`.
3. Plan: `starter` (about $7 a month) builds a track in roughly 20–30 seconds. The free plan works too,
   but it sleeps when idle (first request takes about a minute) and builds take a couple of minutes.
4. When it's live, open `https://<your-service>.onrender.com/health`. It should show `"accounts": true`.

## 3. Switch it on in the builder

Send the Project URL, the anon key and the Render address, and they go into `FT_CONFIG` near the
"accounts and the Assetto Corsa download" section of index.html.

To try it before that, in the browser console on the builder:

```js
localStorage.setItem('ft.config', JSON.stringify({supabaseUrl:'https://xxxx.supabase.co', supabaseAnonKey:'eyJ…', server:'https://fasttrack-export.onrender.com'}))
```

## 4. Payments (later)

1. Stripe: create products/prices, e.g. 1 track and a 5-track bundle.
2. Render env: `STRIPE_SECRET_KEY`, `STRIPE_PRICES` as `price_id:tracks,price_id:tracks`, `PAYMENTS_ENABLED=true`.
3. Stripe → Developers → Webhooks → add `https://<your-service>.onrender.com/stripe/webhook`
   for `checkout.session.completed`, and put its signing secret in `STRIPE_WEBHOOK_SECRET`.
4. Supabase `app_settings.payments_enabled` → true.
The builder's buy button is the remaining piece to add when this is switched on.

## Running it locally

```sh
pip install -r server/requirements.txt
DEV_FAKE_AUTH=1 ALLOWED_ORIGINS=http://localhost:8123 uvicorn server.app:app --port 8765
curl -X POST localhost:8765/build -H "Authorization: Bearer dev" -F pack=@track-trackpack.zip -o track.zip
```

`DEV_FAKE_AUTH=1` accepts the token `dev` instead of a real sign-in. Never set it on Render.
