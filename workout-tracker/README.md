# Chalk training log

A self-hosted strength training log for one or more people. Two files do everything:

- `index.html` is the whole app.
- `server.py` serves it and keeps each person's log in the `data` folder beside it.

## Run it

    python3 server.py

Then open `http://okmtv:8787` from any device on your tailnet (use the machine's
Tailscale name or its 100.x address). On an iPhone, open it in Safari, tap Share,
then Add to Home Screen.

Options: `--port 9000` to change the port, `--host 100.x.y.z` to listen only on
the Tailscale address.

There is no login, so keep it on a network you trust.

## Keep it running

    systemctl --user edit --force --full chalk.service

    [Unit]
    Description=Chalk training log
    [Service]
    ExecStart=/usr/bin/python3 %h/Desktop/personal_projects/self_host/workout-tracker/server.py
    Restart=on-failure
    [Install]
    WantedBy=default.target

    systemctl --user enable --now chalk.service
    loginctl enable-linger $USER

## More than one person

The first time a phone opens the address it asks who is lifting. Add a name, or
pick one already on the list. Each person has a separate log, programs,
equipment and settings, and the phone remembers its choice. Change it under
More, Switch person.

Anyone who should use it needs to reach this machine. With Tailscale you can
share just this one machine with another person's account.

## Your data

Each person's log is `data/<name>.json`, and `data/profiles.json` is the list of
people. Copy the `data` folder to back everything up. Removing a person moves
their file to `data/removed` instead of deleting it. The app can also export a
full backup or a CSV of every set under More, Your data.

Opening `index.html` straight from disk also works; the log then stays in that
browser only, for one person.
