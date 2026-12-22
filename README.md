# Flat.io Publish Predictor

A browser-managed project that collects Flat.io score statistics hourly and stores historical snapshots in Supabase.

## Current scope

- Automatically monitors the Flat account associated with `FLAT_API_TOKEN`.
- Can additionally monitor public creator usernames listed in `config.json`.
- Stores creator profiles, score metadata, hourly snapshots, and collection-run status.
- Runs hourly through GitHub Actions, plus manual runs.

**Coverage limitation:** Flat's documented API does not expose a universal endpoint for discovering every public score on the platform. This project monitors the authenticated account and explicitly configured public creators; it does not claim complete platform-wide coverage.

## Required GitHub Actions secrets

- `FLAT_API_TOKEN`
- `SUPABASE_URL`
- `SUPABASE_SECRET_KEY`

The collector also accepts `SUPABASE_SERVICE_ROLE_KEY` as a fallback environment variable.

## Setup

1. Upload these files to the root of your GitHub repository, preserving `.github/workflows/collector.yml`.
2. Add the three repository secrets under Settings → Secrets and variables → Actions.
3. Open the Actions tab and enable workflows if GitHub asks.
4. Open **Flat.io hourly collector** and click **Run workflow** to test.
5. Check Supabase Table Editor:
   - `collection_runs`
   - `creators`
   - `scores`
   - `score_snapshots`

## Add more creators

Edit `config.json` and add public Flat usernames:

```json
{
  "creator_usernames": ["public_username_one", "public_username_two"]
}
```

Commit the change. The next scheduled run will include them.

## Notes

- GitHub scheduled workflows are not guaranteed to start at the exact minute. The cron schedule is hourly at minute 17.
- The first runs create the baseline. Useful publishing-time forecasts require a meaningful history of hourly observations.
- API response fields can evolve. Review failed runs in GitHub Actions if Flat changes its API.
- Never put API tokens or Supabase secret keys in source files.
