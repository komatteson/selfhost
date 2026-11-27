"""Send a push notification to your phone through the self-hosted ntfy server.

Standard library only, so any app (or its venv) can use it:

    sys.path.insert(0, "<self_host>/notify")
    import push
    push.send("budget", "Chase needs to be re-linked", title="Bank connection", priority="high")

Topics (subscribe to each in the ntfy iPhone app, then mute the ones you don't want):
    budget   you got paid
    tv       a download finished, or failed
    chalk    morning weigh-in reminder

A failed send never raises: alerts are best-effort and must not break the app sending them.
"""
import json
import os
import pathlib
import urllib.request

# Local address of the ntfy container. Phones use the tailnet HTTPS address instead.
NTFY_URL = os.environ.get("NTFY_URL", "http://127.0.0.1:2586")
PRIORITIES = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}


def send(topic, message, title=None, priority="default", tags=(), click=None):
    """Returns True if ntfy accepted the message."""
    body = {"topic": topic, "message": message, "priority": PRIORITIES.get(priority, priority)}
    if title:
        body["title"] = title
    if tags:
        body["tags"] = list(tags)  # emoji shortcodes such as "moneybag" show as icons
    if click:
        body["click"] = click  # opened when the notification is tapped
    req = urllib.request.Request(NTFY_URL, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10):
            return True
    except Exception as e:
        print(f"push: couldn't send to '{topic}': {e}")
        return False


class Seen:
    """Remembers which alerts were already sent, so each one fires once.

    The first run of a checker only records what is already there (`seeding`), so
    connecting it doesn't fire an alert for every old transaction or workout.
    """

    def __init__(self, path, seed=True):
        self.path = pathlib.Path(path)
        try:
            self.keys = set(json.loads(self.path.read_text()))
            self.seeding = False
        except (OSError, ValueError):
            self.keys, self.seeding = set(), seed
        self.current = set()

    def first(self, key):
        """True the first time `key` is seen (and not while seeding)."""
        self.current.add(key)
        new = key not in self.keys
        self.keys.add(key)
        return new and not self.seeding

    def save(self, forget_missing=False):
        """forget_missing: drop keys not seen this run, so a condition that clears and
        comes back later (an account error, a bill overdue again) alerts again."""
        keys = self.current if forget_missing else self.keys
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(keys)))
        os.replace(tmp, self.path)
