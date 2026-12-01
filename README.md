# How It Really Works – content inbox + autopilot

Home of the automated content inbox for Instagram **@howitreallyworks.daily**.
Same setup as 716 After Dark, kept fully separate (own Meta app "New Ideas Reels Poster", own business portfolio, own repo).

Review inbox (Keep / Skip / change notes): https://claude.ai/artifact/6gN3sQWpMtGQPsmA7vmhaw

## How it flows

1. **Topics** – `content/master-key.md` is the rulebook (B + C mix: 60% How-It-Works, 40% Hidden Secrets).
2. **Drafts** – Claude writes Reel scripts in `content/drafts/` (hook, beats with visuals, payoff, caption, sources).
3. **Fact check** – Hidden Secrets need 2 sources, How-It-Works need 1, before rendering.
4. **Render** – voiceover (ElevenLabs) + visuals + burned-in captions, 9:16.
5. **Queue** – `autopost/enqueue.py` adds the finished Reel to the `autopost` branch with a post time.
6. **Post** – `.github/workflows/autopost.yml` runs every 10 minutes and `autopost/publish.py` posts anything due. Anything Tommy skips is marked `cancelled` and never posts.

## Daily slots (Eastern) – 5 a day from Dec 1, 2026

- 8:00 – How-It-Works
- 11:00 – Hidden Secrets
- 13:00 – How-It-Works
- 17:00 – Hidden Secrets
- 20:00 – alternates

## Secrets this repo needs (Settings → Secrets and variables → Actions)

- `IG_TOKEN` – the never-expiring system user token from the Meta app (generated once, pasted by Tommy)
- `TOKEN_KEY` – any long random password; encrypts the stored token copy
- `META_APP_ID`, `META_APP_SECRET` – optional; only needed if the token type ever changes to an expiring one

Until `IG_TOKEN` is set, the workflow runs and does nothing.
