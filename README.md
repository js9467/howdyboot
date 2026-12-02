# howdyboot

Static site for [howdyboot.com](https://howdyboot.com), served from the Vultr box at `/opt/howdyboot`.

## Content

- Most page copy is loaded from the published Google Sheet "Howdy Boot Content". The sheet is the source of truth; the site does not hard-code section text except if the sheet fetch fails outright.
- The Past Performances heading and intro come from the `past_title` and `past_intro` rows on the Main Content tab. Edit `past_intro` as plain text: blank lines between paragraphs, `**bold**` for bold.
- Photos can be added on the Past Photos tab (one URL per row, optional caption). Google Drive share links and `lh3` / direct photo links both work. The site also lists images from the Google Drive folder "Howdy Boot – Past Performances photos" via `/api/past-photos` when that API has credentials. If there are no photos, the gallery is hidden.

## Deploy

From this repo:

```bash
git archive --format=tar.gz HEAD | ssh root@64.177.42.68 "/opt/howdyboot/deploy.sh deploy $(git rev-parse --short=12 HEAD)"
```

Rollback:

```bash
ssh root@64.177.42.68 "/opt/howdyboot/deploy.sh switch <sha12>"
```

The photo API and Caddyfile are server-side files under `/opt/howdyboot` (see `deploy/compose.yml`, `deploy/Caddyfile`, and `api/`). They are not swapped by `deploy.sh`; copy them into place and `docker compose up -d` in `/opt/howdyboot` when they change.

## Photo API credentials

Store secrets only on the server under `/opt/howdyboot/secrets/` (not in git):

- `drive_api_key` — a Google Drive API key, preferably HTTP-referrer restricted to howdyboot.com, used when the folder is viewable by anyone with the link; or
- `service-account.json` — a Drive-readonly service account, with the folder shared to that account.

The API proxies image bytes so visitors never need a key.
