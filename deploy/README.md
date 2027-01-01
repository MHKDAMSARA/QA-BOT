# Put the hub on a VPS

This guide puts the web hub on a Linux server (a VPS). You log in and use
the AI QA engineer (projects, test runs, bugs) and the code checks; a visitor
without a login can give the address of a website and get a read-only audit
report. It was written for Ubuntu or Debian. It was not yet tried on a real VPS.

What you need:

- a VPS with Ubuntu 22.04 or newer (or Debian 12). Without a model, 1 CPU
  and 2 GB of free memory are enough (one test run uses one browser, about
  0.5 GB). With a 3B model, plan about 3 GB more. On a 12 GB server that also
  runs other services, a 3B model fits; a 7B model (about 5 GB) is tight,
- a domain name that points to the VPS (an A record), for example
  `qa.example.com`,
- ports 80 and 443 open. Port 8765 stays closed: only Caddy talks to the hub.

## 1. Programs

```sh
sudo apt update
sudo apt install -y git python3 python3-venv chromium caddy
```

On Ubuntu the browser package can be `chromium-browser`. The tool finds
`chromium`, `chromium-browser` and `google-chrome`.

For desktop apps the hub also needs Docker (`sudo apt install -y docker.io`), and the
user of the hub must be in the `docker` group. Membership of that group is close to root
on the server, so give it only to the user of the hub. Check it with
`sudo -u qa /opt/qa/.venv/bin/python -m qa lab check`. One test machine uses up to 2 CPUs
and 2 GB of memory; only one runs at a time. Add these two lines under `[Service]` in
`qa-hub.service`:

```text
SupplementaryGroups=docker
Environment=DOCKER_CONFIG=/var/lib/qa/.docker
```

## 2. The tool and its own user

```sh
sudo useradd --system --home /var/lib/qa --create-home --shell /usr/sbin/nologin qa
sudo git clone https://github.com/MHKDAMSARA/QA-BOT.git /opt/qa
sudo python3 -m venv /opt/qa/.venv
sudo /opt/qa/.venv/bin/python -m pip install /opt/qa
sudo -u qa QA_HOME=/var/lib/qa /opt/qa/.venv/bin/python -m qa hub token
```

The last command prints the login token for YOU (the owner). Keep it.
Visitors need no token: they can only use the website check.

## 3. The service and https

```sh
sudo cp /opt/qa/deploy/qa-hub.service /etc/systemd/system/
sudo cp /opt/qa/deploy/Caddyfile /etc/caddy/Caddyfile
# change qa.example.com to your domain in both files
sudo systemctl daemon-reload
sudo systemctl enable --now qa-hub
sudo systemctl reload caddy
```

Open `https://qa.example.com`. Caddy gets the certificate by itself.

## 4. A small local model (optional)

With about 3 GB of free memory:

```sh
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen2.5:3b
```

Then add `--model qwen2.5:3b` to the `ExecStart` line of the service,
and `sudo systemctl daemon-reload && sudo systemctl restart qa-hub`.
The model adds test cases from your description of an app, writes a short
summary on top of each audit report, and turns the description of a site
into words to look for. Without it the fixed QA rules still write and run a
full test plan. Ollama unloads a model 5 minutes after its last use, so the
memory is free again between runs.

## What a visitor can and cannot do

- Only public https sites. Never the VPS itself, a private network or a
  cloud metadata address. The name of a site is looked up once, and
  every address is checked.
- Only reading: GET requests, no form, no login, no attack. At most 5
  pages, slowly. The robots.txt of the site is obeyed.
- 3 checks per hour per visitor, one check at a time.
- A report is shown only by its random link, and removed after a day.
- Everything else (projects, test runs, bugs, code checks) needs your login.

## Updates

```sh
cd /opt/qa && sudo git pull && sudo /opt/qa/.venv/bin/python -m pip install /opt/qa
sudo systemctl restart qa-hub
```

## If the browser does not start

The headless browser runs as the user `qa`. If the report says that no
browser was found, check that `chromium --version` works for that user.
Some cloud images block the browser's own sandbox; then the log of the
service (`journalctl -u qa-hub`) shows an error about the sandbox.
