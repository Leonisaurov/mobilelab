# Relay setup on the Oracle host (`mobilelab.dolci-vita.link`)

This is the concrete wiring for the relay that publishes MobileLab under a real
domain. It is what `tunnel=ssh` in the workflows uses.

```
GitHub runner                          Oracle host 163.192.151.24
─────────────                          ───────────────────────────
mobilelab daemon :8787
   │  ssh -R 127.0.0.1:18080 (user mlrelay, restricted key)
   └──────────────────────────────────▶ 127.0.0.1:18080
                                          │
                                     nginx :443 (TLS, Let's Encrypt)
                                      ├── mobilelab.dolci-vita.link → 127.0.0.1:18080
                                      └── wisp.dolci-vita.link      → 127.0.0.1:8443 (wispd)
```

No cloudflared, no rate limit, no inbound port opened for the runner: it dials
out over SSH. Only 80/443 (already open for wispd) are used.

## What exists on the host

| Piece | Detail |
| --- | --- |
| User `mlrelay` | no sudo; `authorized_keys` = `restrict,port-forwarding,permitlisten="127.0.0.1:*"` |
| Key | `~/.ssh/id_mobilelab_relay` (local), private half stored as repo secret `MOBILELAB_RELAY_KEY` |
| nginx | `/etc/nginx/sites-available/mobilelab` and `wisp`; ACME webroot `/var/www/mobilelab-acme` |
| Certs | `/etc/letsencrypt/live/mobilelab.dolci-vita.link/` (new) and `.../wisp.dolci-vita.link/` (reused) |
| wispd | moved from `:443` to `127.0.0.1:8443` via `/etc/systemd/system/wispd.service.d/30-mobilelab-loopback.conf` |
| Relay port | fixed `18080` (one session at a time per relay) |

## nginx bits that matter

`proxy_buffering off` and `proxy_request_buffering off` (live MJPEG and app
uploads), `proxy_read_timeout 3600s` (long polling sessions), and the
`$connection_upgrade` map so WebSocket upgrades pass through untouched.

## Rollback (one minute)

```bash
sudo rm -f /etc/systemd/system/wispd.service.d/30-mobilelab-loopback.conf
sudo systemctl daemon-reload && sudo systemctl restart wispd
sudo rm -f /etc/nginx/sites-enabled/mobilelab /etc/nginx/sites-enabled/wisp
sudo systemctl reload nginx      # or: sudo systemctl stop nginx
```

The original unit and its drop-ins were copied to
`/root/mobilelab-rollback-<timestamp>/` before any change.

## Rotating the relay key

```bash
# on the client
ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_mobilelab_relay_new
gh secret set MOBILELAB_RELAY_KEY < ~/.ssh/id_mobilelab_relay_new

# on the relay
sudo tee /home/mlrelay/.ssh/authorized_keys >/dev/null <<EOF
restrict,port-forwarding,permitlisten="127.0.0.1:*" $(cat ~/.ssh/id_mobilelab_relay_new.pub)
EOF
```

## Certificate renewal

`certbot.timer` is installed with the package and renews `mobilelab.dolci-vita.link`
through the nginx webroot on port 80. `certbot renew --dry-run` verifies it.

## Concurrency

The relay port is fixed, so one session at a time per relay. A second concurrent
session gets a bind refusal and the daemon reports `tunnel_failed` instead of
silently sharing a port. If you need parallel sessions, give each a dedicated
`MOBILELAB_RELAY_PORT` **and** an nginx `server_name`/upstream pair.
