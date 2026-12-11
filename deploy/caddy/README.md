# Public site: polaris-ltc.online

The `caddy` service in `docker-compose.yml` serves the frontend publicly over
https, using `deploy/caddy/Caddyfile`. Caddy gets the Let's Encrypt certificate
the first time it starts and renews it on its own. It only runs on the VM: it
belongs to the `public` compose profile, so a plain `docker compose up` on the
laptop leaves it out.

The backend (3000) and Mongo (27017) stay bound to 127.0.0.1. The frontend
keeps its 127.0.0.1:3001 port for checks on the machine itself; Caddy reaches
it over the compose network.

## 1. DNS

At the domain registrar:

| Type | Name  | Value            |
|------|-------|------------------|
| A    | `@`   | `159.89.116.149` |
| A    | `www` | `159.89.116.149` |

`dig +short polaris-ltc.online www.polaris-ltc.online` should print the IP
twice before you go on: Caddy can't get a certificate until it does, and
repeated failures count against Let's Encrypt's rate limits.

## 2. Ports 80 and 443

Docker opens published ports itself, past ufw, so ufw needs no change. If the
droplet has a DigitalOcean Cloud Firewall, allow inbound TCP 80, TCP 443 and
UDP 443 (http/3) there.

Nothing else may listen on 80 or 443: `ss -ltnp | grep -E ':(80|443) '`
should print nothing. If nginx or apache is installed, stop it:
`systemctl disable --now nginx`.

## 3. Start it

In the VM's `.env` (`/root/repos/ltc-visualizer/.env`):

```sh
COMPOSE_PROFILES=public
SITE_DOMAIN=polaris-ltc.online
```

Then:

```sh
docker compose up -d
docker compose logs -f caddy   # wait for "certificate obtained successfully"
```

## 4. Check

```sh
curl -sI https://polaris-ltc.online/ | head -3       # 307 to /metrics
curl -sI http://polaris-ltc.online/ | head -3        # 308 to https
curl -sI https://www.polaris-ltc.online/ | head -3   # 301 to the bare domain
```

A 502 means the frontend container isn't running (`docker compose ps`).

## Changing the config

Edit the `Caddyfile`, then `docker compose restart caddy`. Certificates are
kept in the `caddy-data` volume: don't remove it (`docker compose down -v`
would), or Caddy requests new ones.
