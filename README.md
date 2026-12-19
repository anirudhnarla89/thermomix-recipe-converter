# Thermomix Recipe Converter

Paste recipe text, a link, or photos of a recipe. Claude rewrites it as a
Thermomix recipe in metric units, with machine settings such as `5 sec/speed 5`.
You check and edit it, then save it to your Cookidoo account under **Created
Recipes**. From there it syncs to your Thermomix.

## Set up (once)

Needs Python 3.11 or newer.

1. Copy the settings file and fill it in:

   ```bash
   cp .env.example .env
   ```

   - `ANTHROPIC_API_KEY`: a Claude API key from https://platform.claude.com.
     Or skip the key and run `ant auth login` on this computer.
   - `COOKIDOO_EMAIL` / `COOKIDOO_PASSWORD`: your Cookidoo login.
   - `COOKIDOO_COUNTRY` / `COOKIDOO_LANGUAGE`: your Cookidoo site, for example
     `gb`/`en-GB`, `us`/`en-US`, `au`/`en-AU`, `ca`/`en-CA`. Most other
     countries offer English as `xx`/`en` (for example `nl`/`en`, `se`/`en`,
     `ch`/`en`).
   - `THERMOMIX_MODEL`: `TM5`, `TM6` or `TM7`.

2. Start it:

   ```bash
   ./run.sh
   ```

   Then open http://localhost:8000.

## Using it on your phone

The app runs on your computer. To reach it from your phone on the same Wi-Fi:

1. Set `APP_PASSWORD` in `.env`, so other people on the network can't use your
   accounts.
2. Start it with `HOST=0.0.0.0 ./run.sh`.
3. On your phone, open `http://<your computer's IP address>:8000`.

To install it on your home screen and use **Share → TM Recipes** from your
browser (Android), the page has to be served over HTTPS. Tailscale or a small
host such as Render or Fly.io can give you that.

## Running on Google Cloud Run

The app is deployed as the Cloud Run service `tm-recipes` in the Google Cloud project
`YOUR_PROJECT_ID` (region `europe-west1`):

- **Settings page:** the API key and Cookidoo login are entered there, not in `.env`. They are
  stored in the Secret Manager secret `app-config`, and old copies are destroyed when you save.
- **App password:** kept in the secret `app-password`. To change it, add a new version of that
  secret, then deploy again.
- **Cookidoo login:** the app runs as its own service account, `tm-recipes-run`, which can only
  read and update those two secrets. The Cookidoo sign-in is kept in `/tmp`, so it may need to
  sign in again after the app restarts.

To deploy a new version after changing the code:

```bash
gcloud run deploy tm-recipes --project YOUR_PROJECT_ID --region europe-west1 --source .
```

## How it works

1. **Reading the recipe.** For a link, the app first looks for the recipe data
   that most recipe sites include in their pages. If there is none, it reads
   the page text. Photos and text go straight to Claude.
2. **Converting.** Claude (`claude-opus-5-5`) does the conversion. It always
   converts to metric, preferring grams because the Thermomix weighs in the
   bowl. It also scales recipes to fit the 2.2 litre bowl and writes the
   machine settings for each step. If Claude declines a request on safety
   grounds, the API retries it once on a fallback model
   (`fallbacks: "default"`).
3. **Checking.** You can edit everything. In the step text, `{settings}` marks
   where the settings go. Change the settings with the controls under each
   step, and the text updates.
4. **Saving.** The recipe is saved with the unofficial
   [cookidoo-api](https://pypi.org/project/cookidoo-api/) library. Each step's
   settings are saved as real Thermomix settings, so on the machine they show
   as tappable settings rather than plain text. Your Cookidoo login is kept in
   `.cookidoo_token.json`, so the app does not have to sign in every time.

## Good to know

- Cookidoo has **no official API**. The library this app uses can stop working
  when Vorwerk changes Cookidoo, and automated access may be against
  Cookidoo's terms of use. Use it for your own account only.
- Each conversion costs roughly 5–15 US cents in Claude API usage, depending
  on the recipe's length and how many photos it has.
- Instagram, TikTok and sites that need a login usually can't be read from a
  link. Paste the text or a screenshot instead.
- `.env` and `.cookidoo_token.json` hold your passwords and login. Never share
  or commit them.

## Files

| Path | What it does |
|---|---|
| `app/main.py` | The web server and its endpoints |
| `app/sources.py` | Fetching links and finding the recipe on the page |
| `app/converter.py` | The Claude request and the conversion instructions |
| `app/models.py` | The recipe format |
| `app/thermomix.py` | The settings text, such as `10 min/100°C/reverse/speed 1` |
| `app/cookidoo_service.py` | Saving to Cookidoo |
| `static/index.html` | The page |
| `tests/` | Offline tests (`.venv/bin/python -m pytest tests`) |
